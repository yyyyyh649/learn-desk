# learn-desk · 学习目标管理台

一个轻量的个人学习目标管理台：今日视图 / 看板 / 周报 / 我的 四个板块，支持多端同步。

## 技术栈

- **前端**：纯静态 HTML + 原生 JavaScript（单文件 `index.html`，无框架、无构建步骤）
- **后端**：Python 标准库（`http.server` + `sqlite3`），零第三方依赖
- **存储**：SQLite 单文件数据库（单行存整个 state JSON）

## 功能

- 目标管理：增删改目标、每日打卡记录（投入量/分钟数）、补记、编辑
- 看板：目标进度、今日待办
- 周报：自动生成周报，一键复制
- 我的：数据导出/导入、多端同步 token 配置
- **多端同步**：固定 token 鉴权，打开页面拉取云端（仅云端更新时覆盖本地，防旧数据清空），改动防抖推送，离线改动自动补推

## API

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/` | 返回静态首页 |
| GET | `/api/state` | 读取整个 state（需 token，返回 `{data, updated_at}`） |
| POST | `/api/state` | 覆盖写入整个 state（需 token） |

鉴权：请求头 `X-Api-Token`。所有响应带 `Cache-Control: no-store` 防缓存。

## 本地运行

```bash
# 后端默认以当前目录的 index.html 和 study.db 运行
STUDY_TOKEN=你的token python3 server.py
# 监听 0.0.0.0:8765
```

## 环境变量

| 变量 | 默认值 | 说明 |
|---|---|---|
| `STUDY_TOKEN` | `CHANGE_ME` | 同步鉴权 token（必填，自定义） |
| `STUDY_DB` | `study.db` | SQLite 数据库路径 |
| `STUDY_HTML` | `index.html` | 静态首页路径 |
| `STUDY_HOST` | `0.0.0.0` | 监听地址 |
| `STUDY_PORT` | `8765` | 监听端口 |
| `STUDY_MAX_BODY` | `2097152` | 请求体上限（字节），超限返回 413 |

## 部署建议

- 后端直接 `python3 server.py` 常驻，或用 systemd / Docker 守护
- 前端由后端作为静态文件返回，替换 `index.html` 后重启生效
- 反向代理任意一层（如 Caddy / Nginx）把 `/` 与 `/api/` 转发到后端端口即可
