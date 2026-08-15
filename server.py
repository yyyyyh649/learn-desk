#!/usr/bin/env python3
# 学习目标管理台 - 轻量同步后端 (Python 标准库 + SQLite, WAL)
# 提供: GET /            -> 返回 index.html (静态首页)
#       GET /api/state   -> {data, updated_at}  (需 token)
#       POST /api/state  -> 覆盖写入整个 state JSON (需 token)
# 加固点:
#   - SQLite WAL + busy_timeout(8s) + synchronous=NORMAL: 消除并发写 database is locked
#   - updated_at 严格单调递增(now 或 prev+1): 消除同毫秒并发写入的 LWW 歧义
#   - GET 时库内 JSON 损坏兜底返回 None, 不抛 500
#   - body 上限 MAX_BODY(默认 2MB), 超限 413
#   - 错误响应语义化(400/401/413/500), 失败不静默
import json, os, sqlite3, sys, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

TOKEN = os.environ.get('STUDY_TOKEN', 'CHANGE_ME')
DB_PATH = os.environ.get('STUDY_DB', 'study.db')
HOST = os.environ.get('STUDY_HOST', '0.0.0.0')
PORT = int(os.environ.get('STUDY_PORT', '8765'))
HTML_PATH = os.environ.get('STUDY_HTML', 'index.html')
MAX_BODY = int(os.environ.get('STUDY_MAX_BODY', str(2 * 1024 * 1024)))

TABLES = ('state',)


def _connect():
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.execute('PRAGMA journal_mode=WAL')
    conn.execute('PRAGMA busy_timeout=8000')
    conn.execute('PRAGMA synchronous=NORMAL')
    return conn


def init_db():
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    conn = _connect()
    try:
        c = conn.cursor()
        c.execute('CREATE TABLE IF NOT EXISTS state (id INTEGER PRIMARY KEY CHECK(id=1), data TEXT, updated_at INTEGER)')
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


def _read(table):
    try:
        conn = _connect()
        try:
            c = conn.cursor()
            c.execute('SELECT data, updated_at FROM %s WHERE id=1' % table)
            row = c.fetchone()
        finally:
            conn.close()
        if row is None:
            return None, None
        return row[0], row[1]
    except Exception:
        return None, None


def _write(table, data_json):
    """单行 upsert; updated_at 严格单调递增(并发安全); 返回新 updated_at.

    用 BEGIN IMMEDIATE 先拿写锁再读再写: 串行化读-改-写,
    避免 WAL 快照隔离下"先建快照后拿锁"导致两个并发写者读到同一旧值.
    """
    now = int(time.time() * 1000)
    conn = _connect()
    try:
        c = conn.cursor()
        c.execute('BEGIN IMMEDIATE')   # 阻塞其他 writer, busy_timeout 内等待
        c.execute('SELECT updated_at FROM %s WHERE id=1' % table)
        row = c.fetchone()
        prev = row[0] if row else 0
        updated = now if now > prev else prev + 1
        c.execute(
            'INSERT INTO %s (id, data, updated_at) VALUES (1, ?, ?) '
            'ON CONFLICT(id) DO UPDATE SET data=excluded.data, updated_at=excluded.updated_at'
            % table, (data_json, updated))
        conn.commit()
        return updated
    finally:
        conn.close()


class Handler(BaseHTTPRequestHandler):
    server_version = 'study-sync/1.1'

    def _cors(self):
        self.send_header('Access-Control-Allow-Origin', '*')
        self.send_header('Access-Control-Allow-Methods', 'GET, POST, OPTIONS')
        self.send_header('Access-Control-Allow-Headers', 'Content-Type, X-Api-Token')

    def _no_cache(self):
        # 动态页面/接口一律不缓存, 避免浏览器或 Cloudflare 命中旧版 index.html
        self.send_header('Cache-Control', 'no-store, no-cache, must-revalidate')
        self.send_header('Pragma', 'no-cache')
        self.send_header('Expires', '0')

    def _auth(self):
        h = (self.headers.get('X-Api-Token') or '').strip()
        return h == TOKEN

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

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self._no_cache()
        self.end_headers()

    def _read_body(self):
        try:
            length = int(self.headers.get('Content-Length', 0) or 0)
        except ValueError:
            return None, 400
        if length < 0:
            return None, 400
        if length > MAX_BODY:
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

    def _handle_get_api(self, table):
        data, updated = _read(table)
        self._send(200, {'data': _load_json(data), 'updated_at': updated})
        return

    def _handle_post_api(self, table):
        body, err = self._read_body()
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
            updated = _write(table, data_json)
        except Exception as e:
            self._send(500, {'error': 'db write failed: ' + str(e)})
            return
        self._send(200, {'ok': True, 'updated_at': updated})

    def do_GET(self):
        p = urlparse(self.path)
        if p.path == '/api/state':
            if not self._auth():
                self._send(401, {'error': 'unauthorized'})
                return
            self._handle_get_api('state')
            return
        if p.path in ('/', '/index.html'):
            try:
                with open(HTML_PATH, 'rb') as f:
                    b = f.read()
            except Exception:
                self._send(500, {'error': 'index.html missing'})
                return
            try:
                self.send_response(200)
                self._cors()
                self._no_cache()
                self.send_header('Content-Type', 'text/html; charset=utf-8')
                self.send_header('Content-Length', str(len(b)))
                self.end_headers()
                self.wfile.write(b)
            except (BrokenPipeError, ConnectionResetError):
                pass
            return
        self._send(404, {'error': 'not found'})

    def do_POST(self):
        p = urlparse(self.path)
        if p.path == '/api/state':
            if not self._auth():
                self._send(401, {'error': 'unauthorized'})
                return
            self._handle_post_api('state')
            return
        self._send(404, {'error': 'not found'})

    def log_message(self, fmt, *args):
        sys.stderr.write('%s - %s\n' % (self.log_date_time_string(), fmt % args))


if __name__ == '__main__':
    init_db()
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    print('study-sync listening on %s:%d' % (HOST, PORT), flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        srv.shutdown()
