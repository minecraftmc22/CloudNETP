# 参与贡献

感谢你愿意改进 CloudNETP。这个项目是自托管的个人网盘，代码以「能长期维护、能安全部署」
为先，提交前请先读一遍本指南。

参与本项目即表示你同意遵守 [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md)。
安全漏洞请走私密渠道，见 [SECURITY.md](SECURITY.md)，不要先开公开 Issue。

## 先讨论，再动手

- 小修复（错别字、文档、明确的 bug）可以直接提 PR；
- 新功能、涉及数据库结构 / 权限 / 部署方式的改动，建议先开一个 Issue 说明场景和方案，
  避免做完才发现方向不对；
- 一次 PR 只做一件事，便于审查和回滚。

## 本地开发

要求 Python 3.12+（Docker 镜像使用 3.12；本地 3.13 / 3.14 也可以）。
SQLite 开箱即用；需要 MySQL 时按 `.env.example` 配置。

```bash
git clone https://github.com/minecraftmc22/CloudNETP.git
cd CloudNETP

python -m venv .venv
# Windows: .venv\Scripts\activate
# macOS / Linux:
source .venv/bin/activate

python -m pip install -r requirements.txt

cp .env.example .env
# 至少把 SECRET_KEY 改成随机值：
python -c "import secrets;print(secrets.token_hex(32))"

python run.py
```

默认地址是 `http://127.0.0.1:8000`（以 `.env` 的 `HOST` / `PORT` 为准）。
第一个注册的账号会自动成为超级管理员。

## 测试

提交前至少跑与改动相关的脚本：

```bash
python -m compileall -q app
python scripts/i18n_check.py
python scripts/changelog_check.py
```

接口 / UI 回归都在 `scripts/` 下，命名一般是 `*_smoke.py` 或 `*_ui.py`：

- 自带临时库和实例的（如 `empty_file_smoke.py`、`share_download_smoke.py`）直接运行即可；
- 需要「先有一个运行中的实例」的（如 `chat_smoke.py`、`profile_smoke.py`、`update_check_smoke.py`），
  必须先把库和存储指到临时目录，再启动 `run.py`，最后把端口传给脚本。

**不要把会 seed 数据的脚本直接跑在 `.env` 指向的库上**——本机 `.env` 可能连着真实的 MySQL，
脚本会写入测试账号、通知或文件。推荐的隔离方式：

```bash
# 1) 复制一份库到临时目录
cp dev.db /tmp/cloudnetp-test.db

# 2) 用同一套环境变量起一个隔离实例（SECRET_KEY 随便填一个测试值）
DATABASE_URL="sqlite:////tmp/cloudnetp-test.db" \
STORAGE_DIR=/tmp/cloudnetp-storage \
SECRET_KEY=test-only-secret \
DB_FALLBACK_ENABLED=0 PORT=8131 RELOAD=false \
python run.py

# 3) 另开一个终端，把端口传给脚本
python scripts/chat_smoke.py 8131
```

Windows 下把 `/tmp/...` 换成临时目录的绝对路径（SQLite URL 用正斜杠）。
UI 脚本需要本机 Chrome 和 `playwright`（`python -m pip install playwright`）。

## 代码约定

### 后端（`app/`）

- FastAPI + SQLAlchemy 2.x；路由保持薄，业务逻辑放 `app/*_service.py`；
- 写操作要 `check_origin(request)`；后台接口用 `require_admin` / `require_super`；
  需要留痕的操作调用 `log_action(...)`；
- 用户可见的错误用 `HTTPException` + 中文说明，不要把内部异常直接抛给前端；
- 不要在请求处理里做无上限的内存累积（流式上传 / 下载 / AI SSE 都要有上限）；
- 文件与节点操作优先复用 `node_service`、`storage`、`share_service` 等现有封装，
  不要绕开引用计数与配额记账。

### 数据库

- 表结构变更必须同时兼容 SQLite 与 MySQL；
- 只加列 / 加索引的变更写进 `app/db.py` 的 `_COLUMN_PATCHES`（必要时加
  `_COLUMN_BACKFILLS`），启动时由 `ensure_schema` 自动补齐；
- 不要写会丢数据的破坏性迁移；需要回填时先保证老数据有可判定的默认值。

### 前端（`static/js/`）

- 零构建原生 ES Module，不引入打包器或框架；
- 模板统一用 `H` 标签模板 + `t()` i18n；用户内容必须 `escapeHtml`；
- 不使用原生 `alert` / `confirm` / `prompt`，用 `Dialog` / `Toast` / `Menu`；
- 新文案同时补 `static/js/i18n/en-US.js`，并保证 `i18n_check.py` 为 0 缺译；
- 改 PWA 缓存相关文件时同步 `static/sw.js` 的版本号。

### 安全

- 不提交 `.env`、数据库文件、`storage/`、密钥、Cookie、真实用户数据；
- 涉及认证、分享 / 取件码、WebDAV、上传配额、SSRF、XSS、权限的改动，
  请附带对应的回归脚本或测试用例；
- 不要把「只在注释里写了防护」当成已实现，权限与边界检查必须在代码里真正执行。

## 版本与更新日志

正式改动需要同步五个地方：

1. `app/config.py` 的 `VERSION`；
2. `static/sw.js` 的 `VERSION`；
3. `static/index.html` 的 `<meta name="version">`；
4. `static/js/views/about.js` 的 `CHANGELOG` 顶部条目；
5. `CHANGELOG.md` 的对应版本条目（与 4 保持同一份内容）。

然后运行：

```bash
python scripts/changelog_check.py
```

确认最新版本号一致、条目没有重复。

## 提交 PR

1. Fork 仓库，从 `main` 切一个描述性的分支；
2. 提交信息用一句中文概括改动（例如 `0.6.64 修复分享下载计次`），必要时在正文补充原因；
3. 在 PR 描述里写清楚：改了什么、为什么、怎么测的、有没有数据库 / 配置 / 兼容性影响；
4. UI 改动附截图或录屏；安全修复附复现步骤与回归脚本；
5. 等 CI（Docker 构建 / Wiki 构建）通过，维护者会尽快 review。

提交 PR 即表示你同意以本项目的
[PolyForm Noncommercial License 1.0.0](LICENSE) 授权你的贡献。