#!/usr/bin/env python3
# 学习目标管理台 - 轻量同步后端 (Python 标准库 + SQLite, WAL)
# 提供:
#   GET  /                  -> 返回 index.html (静态首页)
#   GET  /api/state         -> {data, updated_at}  (需 token)
#   POST /api/state         -> 覆盖写入整个 state JSON (需 token)
#   POST /api/upload        -> 上传单个附件 (原始二进制 body + X-File-Name 头)
#   GET  /api/files/:id     -> 下载附件 (图片 inline 预览, 其余强制 attachment)
#   DELETE /api/files/:id   -> 删除附件
#   GET  /api/export-full   -> zip 打包当前 token 的 state + 附件
#   静态: /manifest.json /sw.js /icon-192.png /icon-512.png (PWA)
#
# 多 token 隔离:
#   - 每份数据按 token 的 sha256 十六进制 (token_hash) 隔离, 数据库不存明文 token
#   - 有效 token 来自 STUDY_TOKENS (逗号分隔, 可选) 或 STUDY_TOKEN (单数, 兼容旧部署)
#   - 启动时自动迁移旧"单行 state"表 -> 新 token_hash 表, 已有数据不丢
#
# 加固点:
#   - SQLite WAL + busy_timeout(8s) + synchronous=NORMAL: 消除并发写 database is locked
#   - updated_at 严格单调递增(now 或 prev+1): 消除同毫秒并发写入的 LWW 歧义
#   - GET 时库内 JSON 损坏兜底返回 None, 不抛 500
#   - body 上限检查 (state: MAX_BODY, upload: STUDY_UPLOAD_MAX), 超限先丢弃 body 再回 413
#   - 附件用 uuid 做磁盘文件名(不信任原始文件名), 防路径穿越; 非图片一律 Content-Disposition: attachment
#   - 错误响应语义化(400/401/404/413/500), 失败不静默
import hashlib, io, json, os, re, sqlite3, sys, time, uuid, zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, urlparse


def _env_str(name, default):
    v = os.environ.get(name)
    return (v or '').strip() or default


# ---- 环境变量 (真实 token/路径一律只从环境变量读取, 绝不写死) ----
DB_PATH     = _env_str('STUDY_DB', 'study.db')
HOST        = _env_str('STUDY_HOST', '0.0.0.0')
PORT        = int(_env_str('STUDY_PORT', '8765'))
HTML_PATH   = _env_str('STUDY_HTML', 'index.html')
MAX_BODY    = int(_env_str('STUDY_MAX_BODY', str(2 * 1024 * 1024)))
UPLOAD_DIR  = _env_str('STUDY_UPLOAD_DIR', 'uploads')
UPLOAD_MAX  = int(_env_str('STUDY_UPLOAD_MAX', str(20 * 1024 * 1024)))


def _load_tokens():
    """有效 token 集合: 优先 STUDY_TOKENS(逗号分隔多 token), 否则回退 STUDY_TOKEN(单数)."""
    multi = os.environ.get('STUDY_TOKENS')
    if multi and multi.strip():
        toks = [t.strip() for t in multi.split(',') if t.strip()]
        if toks:
            return toks
    single = os.environ.get('STUDY_TOKEN')
    if single and single.strip():
        return [single.strip()]
    return ['CHANGE_ME']


TOKENS = _load_tokens()


def token_hash(token):
    return hashlib.sha256(token.encode('utf-8')).hexdigest()


def _connect():
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.execute('PRAGMA journal_mode=WAL')
    conn.execute('PRAGMA busy_timeout=8000')
    conn.execute('PRAGMA synchronous=NORMAL')
    return conn


def init_db():
    os.makedirs(os.path.dirname(DB_PATH) or '.', exist_ok=True)
    os.makedirs(UPLOAD_DIR, exist_ok=True)
    conn = _connect()
    try:
        c = conn.cursor()
        has_state = c.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='state'"
        ).fetchone() is not None
        if has_state:
            cols = [r[1] for r in c.execute('PRAGMA table_info(state)').fetchall()]
            if 'token_hash' not in cols:
                # 旧单行结构 (id INTEGER PRIMARY KEY CHECK(id=1)) -> 一次性迁移
                c.execute('ALTER TABLE state RENAME TO state_legacy')
                c.execute('CREATE TABLE state (token_hash TEXT PRIMARY KEY, data TEXT, updated_at INTEGER)')
                row = c.execute('SELECT data, updated_at FROM state_legacy WHERE id=1').fetchone()
                if row and row[0] is not None:
                    # 迁移到当前配置的第一个有效 token 名下 (旧部署即单 token 场景)
                    c.execute('INSERT OR REPLACE INTO state (token_hash, data, updated_at) VALUES (?,?,?)',
                              (token_hash(TOKENS[0]), row[0], row[1] if row[1] is not None else 0))
                    print('legacy single-row state migrated to token-hash schema', flush=True)
                conn.commit()
        else:
            c.execute('CREATE TABLE state (token_hash TEXT PRIMARY KEY, data TEXT, updated_at INTEGER)')
        c.execute('CREATE TABLE IF NOT EXISTS state (token_hash TEXT PRIMARY KEY, data TEXT, updated_at INTEGER)')
        c.execute('CREATE TABLE IF NOT EXISTS files (id TEXT PRIMARY KEY, token_hash TEXT, name TEXT, mime TEXT, size INTEGER, uploaded_at INTEGER)')
        conn.commit()
    finally:
        conn.close()


def _load_json(data):
    if not data:
        return None
    try:
        return json.loads(data)
    except Exception:
        return None


def _read(tok_hash):
    try:
        conn = _connect()
        try:
            c = conn.cursor()
            c.execute('SELECT data, updated_at FROM state WHERE token_hash=?', (tok_hash,))
            row = c.fetchone()
        finally:
            conn.close()
        if row is None:
            return None, None
        return row[0], row[1]
    except Exception:
        return None, None


def _write(tok_hash, data_json):
    """按 token_hash 单行 upsert; updated_at 严格单调递增(并发安全); 返回新 updated_at.

    用 BEGIN IMMEDIATE 先拿写锁再读再写: 串行化读-改-写,
    避免 WAL 快照隔离下"先建快照后拿锁"导致两个并发写者读到同一旧值.
    """
    now = int(time.time() * 1000)
    conn = _connect()
    try:
        c = conn.cursor()
        c.execute('BEGIN IMMEDIATE')   # 阻塞其他 writer, busy_timeout 内等待
        c.execute('SELECT updated_at FROM state WHERE token_hash=?', (tok_hash,))
        row = c.fetchone()
        prev = row[0] if row else 0
        updated = now if now > prev else prev + 1
        c.execute(
            'INSERT INTO state (token_hash, data, updated_at) VALUES (?, ?, ?) '
            'ON CONFLICT(token_hash) DO UPDATE SET data=excluded.data, updated_at=excluded.updated_at',
            (tok_hash, data_json, updated))
        conn.commit()
        return updated
    finally:
        conn.close()


def _file_row(fid, tok_hash):
    try:
        conn = _connect()
        try:
            c = conn.cursor()
            c.execute('SELECT id, token_hash, name, mime, size, uploaded_at FROM files WHERE id=? AND token_hash=?',
                      (fid, tok_hash))
            row = c.fetchone()
        finally:
            conn.close()
        if not row:
            return None
        return {'id': row[0], 'name': row[2], 'mime': row[3], 'size': row[4], 'uploadedAt': row[5]}
    except Exception:
        return None


def _cd(disposition, name):
    """Content-Disposition 值: 中文文件名不能直接进 filename=\"...\"(latin-1 限制),
    回退 ASCII 名 + RFC5987 filename*=UTF-8'' 编码, 保证中文名也能正常下载."""
    safe = name.replace('"', '')
    try:
        safe.encode('latin-1')
    except UnicodeEncodeError:
        return '%s; filename="download"; filename*=UTF-8\'\'%s' % (disposition, quote(name))
    return '%s; filename="%s"' % (disposition, safe)


class Handler(BaseHTTPRequestHandler):
    server_version = 'study-sync/2.0'

    def _cors(self):
        self.send_header('Access-Control-Allow-Origin', '*')
        self.send_header('Access-Control-Allow-Methods', 'GET, POST, DELETE, OPTIONS')
        self.send_header('Access-Control-Allow-Headers', 'Content-Type, X-Api-Token, X-File-Name')

    def _no_cache(self):
        # 动态页面/接口/附件一律不缓存, 避免浏览器或 Cloudflare 命中旧版
        self.send_header('Cache-Control', 'no-store, no-cache, must-revalidate')
        self.send_header('Pragma', 'no-cache')
        self.send_header('Expires', '0')

    def _auth(self):
        """返回请求头 X-Api-Token 对应的 token_hash; 无效返回 None."""
        h = (self.headers.get('X-Api-Token') or '').strip()
        if h and h in TOKENS:
            return token_hash(h)
        return None

    def _token_from_query(self, query):
        # 图片预览 (<img> 带不了自定义 header) 走 ?token=xxx
        q = parse_qs(query)
        t = (q.get('token') or [''])[0].strip()
        if t and t in TOKENS:
            return token_hash(t)
        return None

    def _send(self, code, obj, ctype='application/json; charset=utf-8'):
        if isinstance(obj, (dict, list)):
            b = json.dumps(obj, ensure_ascii=False).encode('utf-8')
        elif isinstance(obj, str):
            b = obj.encode('utf-8')
        else:
            b = b''
        try:
            self.send_response(code)
            self._cors()
            self._no_cache()
            self.send_header('Content-Type', ctype)
            self.send_header('Content-Length', str(len(b)))
            self.end_headers()
            self.wfile.write(b)
        except (BrokenPipeError, ConnectionResetError):
            pass  # 客户端断开, 静默忽略

    def _serve_static(self, fpath, ctype):
        try:
            with open(fpath, 'rb') as f:
                b = f.read()
        except Exception:
            self._send(404, {'error': 'not found'})
            return
        try:
            self.send_response(200)
            self._cors()
            self._no_cache()
            self.send_header('Content-Type', ctype)
            self.send_header('Content-Length', str(len(b)))
            self.end_headers()
            self.wfile.write(b)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self._no_cache()
        self.end_headers()

    def _read_body(self, limit):
        try:
            length = int(self.headers.get('Content-Length', 0) or 0)
        except ValueError:
            return None, 400
        if length < 0:
            return None, 400
        if length > limit:
            # 先丢弃请求体再回 413, 避免未消费的 body 导致客户端读到 RST/半关闭
            remaining = length
            try:
                while remaining > 0:
                    chunk = self.rfile.read(min(65536, remaining))
                    if not chunk:
                        break
                    remaining -= len(chunk)
            except Exception:
                pass
            return None, 413
        try:
            body = self.rfile.read(length) if length else b''
        except Exception:
            return None, 400
        return body, None

    def _handle_get_api(self, tok_hash):
        data, updated = _read(tok_hash)
        self._send(200, {'data': _load_json(data), 'updated_at': updated})

    def _handle_post_api(self, tok_hash):
        body, err = self._read_body(MAX_BODY)
        if err:
            msg = 'payload too large' if err == 413 else 'bad request'
            self._send(err, {'error': msg})
            return
        try:
            obj = json.loads(body.decode('utf-8')) if body else None
        except Exception:
            self._send(400, {'error': 'bad json'})
            return
        if not isinstance(obj, dict):
            self._send(400, {'error': 'payload must be a json object'})
            return
        data_json = json.dumps(obj, ensure_ascii=False)
        try:
            updated = _write(tok_hash, data_json)
        except Exception as e:
            self._send(500, {'error': 'db write failed: ' + str(e)})
            return
        self._send(200, {'ok': True, 'updated_at': updated})

    def _handle_upload(self, tok_hash):
        body, err = self._read_body(UPLOAD_MAX)
        if err:
            msg = 'payload too large' if err == 413 else 'bad request'
            self._send(err, {'error': msg})
            return
        if not body:
            self._send(400, {'error': 'empty body'})
            return
        raw_name = self.headers.get('X-File-Name') or ''
        try:
            name = raw_name if not raw_name else __import__('urllib.parse', fromlist=['unquote']).unquote(raw_name)
        except Exception:
            name = raw_name
        name = os.path.basename(name) or 'file'   # 双保险: 磁盘名用 uuid, 展示名也剥掉路径
        mime = (self.headers.get('Content-Type') or 'application/octet-stream').split(';')[0].strip() or 'application/octet-stream'
        fid = uuid.uuid4().hex
        disk = os.path.join(UPLOAD_DIR, fid)
        try:
            with open(disk, 'wb') as f:
                f.write(body)
        except Exception as e:
            self._send(500, {'error': 'file write failed: ' + str(e)})
            return
        now = int(time.time() * 1000)
        try:
            conn = _connect()
            try:
                c = conn.cursor()
                c.execute('INSERT INTO files (id, token_hash, name, mime, size, uploaded_at) VALUES (?,?,?,?,?,?)',
                          (fid, tok_hash, name, mime, len(body), now))
                conn.commit()
            finally:
                conn.close()
        except Exception as e:
            try:
                os.remove(disk)
            except Exception:
                pass
            self._send(500, {'error': 'db write failed: ' + str(e)})
            return
        self._send(200, {'id': fid, 'name': name, 'mime': mime, 'size': len(body), 'uploadedAt': now})

    def _handle_get_file(self, fid, tok_hash):
        row = _file_row(fid, tok_hash)
        if not row:
            self._send(404, {'error': 'not found'})
            return
        disk = os.path.join(UPLOAD_DIR, fid)
        try:
            with open(disk, 'rb') as f:
                b = f.read()
        except Exception:
            self._send(404, {'error': 'not found'})
            return
        # 安全底线: 仅 image/* 允许 inline, 其余(html/svg/...)一律强制 attachment, 防浏览器直接执行
        is_img = row['mime'].lower().startswith('image/')
        disp = 'inline' if is_img else 'attachment'
        cd = _cd(disp, row['name'])
        try:
            self.send_response(200)
            self._cors()
            self.send_header('Content-Type', row['mime'])
            self.send_header('Content-Length', str(len(b)))
            self.send_header('Content-Disposition', cd)
            self._no_cache()
            self.end_headers()
            self.wfile.write(b)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _handle_delete_file(self, fid, tok_hash):
        row = _file_row(fid, tok_hash)
        if not row:
            self._send(404, {'error': 'not found'})
            return
        try:
            conn = _connect()
            try:
                c = conn.cursor()
                c.execute('DELETE FROM files WHERE id=? AND token_hash=?', (fid, tok_hash))
                conn.commit()
            finally:
                conn.close()
        except Exception as e:
            self._send(500, {'error': 'db error: ' + str(e)})
            return
        disk = os.path.join(UPLOAD_DIR, fid)
        try:
            if os.path.exists(disk):
                os.remove(disk)
        except Exception:
            pass
        self._send(200, {'ok': True})

    def _handle_export_full(self, tok_hash):
        data, _ = _read(tok_hash)
        buf = io.BytesIO()
        try:
            with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as zf:
                zf.writestr('state.json', data if data is not None else '{}')
                conn = _connect()
                try:
                    c = conn.cursor()
                    c.execute('SELECT id, name FROM files WHERE token_hash=?', (tok_hash,))
                    rows = c.fetchall()
                finally:
                    conn.close()
                used = set()
                for fid, name in rows:
                    name = os.path.basename(name) or fid
                    base, ext = os.path.splitext(name)
                    n, i = name, 1
                    while n in used:
                        n = '%s-%d%s' % (base, i, ext)
                        i += 1
                    used.add(n)
                    disk = os.path.join(UPLOAD_DIR, fid)
                    try:
                        with open(disk, 'rb') as f:
                            zf.writestr('files/' + n, f.read())
                    except Exception:
                        pass  # 磁盘文件缺失则跳过, 不阻断整体打包
        except Exception as e:
            self._send(500, {'error': 'export failed: ' + str(e)})
            return
        blob = buf.getvalue()
        fname = 'learn-desk-完整备份-%s.zip' % time.strftime('%Y-%m-%d')
        cd = _cd('attachment', fname)
        try:
            self.send_response(200)
            self._cors()
            self.send_header('Content-Type', 'application/zip')
            self.send_header('Content-Length', str(len(blob)))
            self.send_header('Content-Disposition', cd)
            self._no_cache()
            self.end_headers()
            self.wfile.write(blob)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):
        p = urlparse(self.path)
        path = p.path
        if path == '/api/state':
            tok_hash = self._auth()
            if not tok_hash:
                self._send(401, {'error': 'unauthorized'})
                return
            self._handle_get_api(tok_hash)
            return
        if path == '/api/export-full':
            tok_hash = self._auth()
            if not tok_hash:
                self._send(401, {'error': 'unauthorized'})
                return
            self._handle_export_full(tok_hash)
            return
        m = re.match(r'^/api/files/([0-9a-f]{32})$', path)
        if m:
            tok_hash = self._auth() or self._token_from_query(p.query)
            if not tok_hash:
                self._send(401, {'error': 'unauthorized'})
                return
            self._handle_get_file(m.group(1), tok_hash)
            return
        if path in ('/', '/index.html'):
            self._serve_static(HTML_PATH, 'text/html; charset=utf-8')
            return
        if path in ('/manifest.json', '/sw.js', '/icon-192.png', '/icon-512.png'):
            base = os.path.dirname(os.path.abspath(HTML_PATH))
            self._serve_static(os.path.join(base, path.lstrip('/')), {
                '/manifest.json': 'application/manifest+json; charset=utf-8',
                '/sw.js': 'application/javascript; charset=utf-8',
                '/icon-192.png': 'image/png',
                '/icon-512.png': 'image/png',
            }[path])
            return
        self._send(404, {'error': 'not found'})

    def do_POST(self):
        p = urlparse(self.path)
        if p.path == '/api/state':
            tok_hash = self._auth()
            if not tok_hash:
                self._send(401, {'error': 'unauthorized'})
                return
            self._handle_post_api(tok_hash)
            return
        if p.path == '/api/upload':
            tok_hash = self._auth()
            if not tok_hash:
                self._send(401, {'error': 'unauthorized'})
                return
            self._handle_upload(tok_hash)
            return
        self._send(404, {'error': 'not found'})

    def do_DELETE(self):
        p = urlparse(self.path)
        m = re.match(r'^/api/files/([0-9a-f]{32})$', p.path)
        if m:
            tok_hash = self._auth()
            if not tok_hash:
                self._send(401, {'error': 'unauthorized'})
                return
            self._handle_delete_file(m.group(1), tok_hash)
            return
        self._send(404, {'error': 'not found'})

    def log_message(self, fmt, *args):
        sys.stderr.write('%s - %s\n' % (self.log_date_time_string(), fmt % args))


if __name__ == '__main__':
    init_db()
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    print('study-sync v2.0 listening on %s:%d (%d token(s), upload_dir=%s)' %
          (HOST, PORT, len(TOKENS), UPLOAD_DIR), flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        srv.shutdown()
