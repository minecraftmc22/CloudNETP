"""集中配置：读取项目根目录 .env，零第三方依赖。"""

from __future__ import annotations

import os
import secrets
import socket
import sys
from pathlib import Path
from urllib.parse import quote, urlsplit

BASE_DIR = Path(__file__).resolve().parent.parent
ENV_FILE = BASE_DIR / ".env"

# .env 里出现过的键 → 当时读到的值。刷新配置时靠它判断「当前生效值是不是文件带进来的」，
# 免得把运维通过 systemd / 命令行显式设置的进程环境变量覆盖掉。
_ENV_FILE_VALUES: dict[str, str] = {}


def _parse_env_file(path: Path) -> dict[str, str]:
    if not path.is_file():
        return {}
    found: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        found[key.strip()] = value.strip().strip('"').strip("'")
    return found


def _load_env_file(path: Path, refresh: bool = False) -> dict[str, str]:
    """读 .env。首次加载用 setdefault（真实环境变量优先）；refresh=True 时重读并覆盖。

    刷新只覆盖「当前值确实是上次从 .env 读进来」的键：文件里删掉的键会从 os.environ 收回，
    但如果是运维自己 export 的同名变量，则原样保留。
    """
    found = _parse_env_file(path)

    if not refresh:
        for key, value in found.items():
            os.environ.setdefault(key, value)
        _ENV_FILE_VALUES.update(found)
        return found

    for key, value in found.items():
        previous = _ENV_FILE_VALUES.get(key)
        if key not in os.environ or (previous is not None and os.environ.get(key) == previous):
            os.environ[key] = value
    for key in list(_ENV_FILE_VALUES):
        previous = _ENV_FILE_VALUES[key]
        if key not in found and os.environ.get(key) == previous:
            os.environ.pop(key, None)
    _ENV_FILE_VALUES.clear()
    _ENV_FILE_VALUES.update(found)
    return found


_load_env_file(ENV_FILE)


def _get(key: str, default: str = "") -> str:
    return os.environ.get(key, default)


def _get_int(key: str, default: int) -> int:
    try:
        return int(os.environ.get(key, "").strip())
    except (TypeError, ValueError):
        return default


def _get_float(key: str, default: float) -> float:
    try:
        return float(os.environ.get(key, "").strip())
    except (TypeError, ValueError):
        return default


def _get_bool(key: str, default: bool) -> bool:
    raw = os.environ.get(key)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _mysql_url_from_env() -> str:
    """从 DB_HOST / DB_USER / ... 拼 MySQL 连接串；没配账号库名时返回空串。

    和 `_compose_database_url` 的区别：这里**不兜底 SQLite**，
    好让上层判断「到底有没有可用的 MySQL」。
    """
    user = _get("DB_USER").strip()
    name = _get("DB_NAME").strip()
    if not user or not name:
        return ""

    host = _get("DB_HOST", "127.0.0.1").strip() or "127.0.0.1"
    port = _get("DB_PORT", "3306").strip() or "3306"
    password = quote(_get("DB_PASSWORD"), safe="")
    driver = _get("DB_DRIVER", "mysql+pymysql").strip() or "mysql+pymysql"
    charset = _get("DB_CHARSET", "utf8mb4").strip() or "utf8mb4"
    return f"{driver}://{quote(user, safe='')}:{password}@{host}:{port}/{name}?charset={charset}"


def _compose_database_url() -> str:
    """拼数据库连接串。

    优先级：DATABASE_URL > DB_USER/DB_PASSWORD 组合 > 本地 dev.db。
    密码里的 @ : / ? # 等字符会自动 URL 编码，不用手动转义。
    """
    explicit = _get("DATABASE_URL").strip()
    if explicit:
        return explicit
    return _mysql_url_from_env() or f"sqlite:///{(BASE_DIR / 'dev.db').as_posix()}"


class Settings:
    # ---- 应用 ----
    APP_NAME: str = _get("APP_NAME", "CloudNETP")
    VERSION: str = "0.8.13"
    DEBUG: bool = _get_bool("DEBUG", True)

    # ---- 监听与对外地址 ----
    # 监听地址：0.0.0.0 = 允许局域网/公网访问，127.0.0.1 = 只允许本机
    HOST: str = _get("HOST", "0.0.0.0")
    PORT: int = _get_int("PORT", 8123)
    # 管理后台独立端口：
    # - 显式配 ADMIN_PORT（与 PORT 不同）→ 分离，两个端口一起起；
    # - 启动时带 `--split`（start.bat / start.sh / Docker 默认带）→ 用 PORT+1；
    # - 都没有 = 不分离，后台仍挂在主站上。这样老部署升级不会突然多开端口，
    #   回归脚本也不会因为「前台没有 #/admin」而集体失效。
    ADMIN_PORT: int = _get_int("ADMIN_PORT", PORT + (1 if "--split" in sys.argv else 0))
    # 后台自定义入口路径（分离部署时生效）。.env 里填了就是硬覆盖，用于忘记路径时恢复。
    ADMIN_ENTRY_PATH: str = _get("ADMIN_ENTRY_PATH", "")
    # 后台对外域名（分离部署时生效）：如 https://admin.example.com；.env 硬覆盖。
    ADMIN_PUBLIC_URL: str = _get("ADMIN_PUBLIC_URL", "")
    # 首次启用管理后台（尚无任何管理员账号）创建首位站长的初始化令牌。
    # 留空 = 首次启动自动生成并写到 STORAGE_DIR/.admin_bootstrap_token，同时打印在启动日志。
    ADMIN_BOOTSTRAP_TOKEN: str = _get("ADMIN_BOOTSTRAP_TOKEN", "").strip()
    # 开发热重载（生产建议 false）
    RELOAD: bool = _get_bool("RELOAD", False)
    # 对外站点地址：给分享链接、WebDAV 地址、Cookie 域名用；反代/域名/HTTPS 时填，例如 https://pan.example.com
    SITE_URL: str = _get("SITE_URL").strip().rstrip("/")
    # 直接由 uvicorn 提供 HTTPS 时填证书；留空则走 HTTP（交给反向代理做 TLS）
    SSL_CERTFILE: str = _get("SSL_CERTFILE")
    SSL_KEYFILE: str = _get("SSL_KEYFILE")
    SSL_KEYFILE_PASSWORD: str = _get("SSL_KEYFILE_PASSWORD")
    # 信任反向代理的 X-Forwarded-* 头（Nginx/Caddy 转发时打开）
    TRUST_PROXY: bool = _get_bool("TRUST_PROXY", True)
    # 只有这些代理地址发来的 X-Forwarded-* 才可信：默认本机反代；
    # 反代在别的机器/容器里时填它的 IP 或网段（逗号分隔）
    TRUSTED_PROXIES: str = _get("TRUSTED_PROXIES", "127.0.0.1,::1")

    # ---- 预览/播放器插件 ----
    # 投屏需要 Chrome + Google Cast SDK（国内通常不可达），默认关闭
    PREVIEW_CHROMECAST: bool = _get_bool("PREVIEW_CHROMECAST", False)
    # VAST 贴片广告地址，留空即不挂广告插件
    PREVIEW_VAST_TAG: str = _get("PREVIEW_VAST_TAG")

    # ---- 更新检查 ----
    # 只读 GitHub main 分支的版本号，不会改代码；仓库格式 owner/repo
    UPDATE_REPO: str = _get("UPDATE_REPO", "minecraftmc22/CloudNETP")
    # 国内直连 GitHub 常被重置，可填本地代理，例如 http://127.0.0.1:7897
    UPDATE_PROXY: str = _get("UPDATE_PROXY").strip()
    # 私有仓库需要只读令牌（fine-grained PAT 勾选 Contents: Read 即可）
    UPDATE_TOKEN: str = _get("UPDATE_TOKEN").strip()

    # ---- 安全 ----
    SECRET_KEY: str = _get("SECRET_KEY") or secrets.token_hex(32)
    SECRET_KEY_IS_EPHEMERAL: bool = not bool(_get("SECRET_KEY"))
    COOKIE_NAME: str = _get("COOKIE_NAME", "cloudnetp_session")
    COOKIE_SECURE: bool = _get_bool("COOKIE_SECURE", False)
    SESSION_TTL_SECONDS: int = _get_int("SESSION_TTL_SECONDS", 60 * 60 * 24 * 14)

    # ---- 通行密钥（WebAuthn）----
    # 留空则按 SITE_URL（没有就用请求 Host）自动推：rpId = 域名，origin = 协议+域名
    # 前端域名与 SITE_URL 不一致、或用了多个域名时才需要显式配
    WEBAUTHN_RP_ID: str = _get("WEBAUTHN_RP_ID").strip()
    WEBAUTHN_ORIGIN: str = _get("WEBAUTHN_ORIGIN").strip().rstrip("/")

    # ---- 数据库 ----
    # 两种写法任选其一：
    # 1) 直接给完整连接串（最高优先级）
    #    DATABASE_URL=mysql+pymysql://user:pass@host:3306/db?charset=utf8mb4
    # 2) 分开写账号密码（DATABASE_URL 留空时才会用）
    #    DB_HOST / DB_PORT / DB_USER / DB_PASSWORD / DB_NAME
    DATABASE_URL: str = _compose_database_url()
    DB_ECHO: bool = _get_bool("DB_ECHO", False)
    # 跨网络访问 MySQL 时，显式超时避免请求永久阻塞
    DB_CONNECT_TIMEOUT: int = _get_int("DB_CONNECT_TIMEOUT", 10)
    DB_TIMEOUT: int = _get_int("DB_TIMEOUT", 60)
    # 跨进程共享短时运行态（验证码 / WebAuthn challenge / 限流 / 锁 / 租约等）：
    # auto = 配了 REDIS_URL 优先 Redis，其次 MySQL 自动落库，SQLite 默认进程内存；
    # redis = 强制 Redis；db = 强制走 runtime_state 表；memory = 强制内存（单实例）。
    SHARED_STATE_BACKEND: str = _get("SHARED_STATE_BACKEND", "auto").strip().lower()
    # ---- Redis（可选，用于多实例共享运行态）----
    # 例如：redis://:password@127.0.0.1:6379/0 或 rediss://...（TLS）
    REDIS_URL: str = _get("REDIS_URL", "").strip()
    REDIS_KEY_PREFIX: str = _get("REDIS_KEY_PREFIX", "cloudnetp:").strip() or "cloudnetp:"
    REDIS_CONNECT_TIMEOUT: float = _get_float("REDIS_CONNECT_TIMEOUT", 3.0)
    REDIS_SOCKET_TIMEOUT: float = _get_float("REDIS_SOCKET_TIMEOUT", 3.0)
    # 账号节点/分享/消息总量超过这个规模时，自助注销改为写后台任务异步清理，
    # 避免在一个 HTTP 事务里删几万行把接口和数据库连接拖死；小于阈值同步删除。
    ACCOUNT_DELETE_ASYNC_THRESHOLD: int = _get_int("ACCOUNT_DELETE_ASYNC_THRESHOLD", 2000)
    # 启动时是否执行建表（远程库延迟高时可在 .env 里关掉）
    DB_AUTO_CREATE: bool = _get_bool("DB_AUTO_CREATE", True)
    # ---- 数据库容灾 ----
    # 主库（DATABASE_URL，通常远程 MySQL）连不上时自动降级本地 SQLite 继续服务；
    # 平时定期把主库镜像进 SQLite，恢复后先把 SQLite 期间的变更回迁主库再切回。
    # 注意：按「单实例部署」设计，多实例同时写主库时不要开启。
    DB_FALLBACK_ENABLED: bool = _get_bool("DB_FALLBACK_ENABLED", True)
    # 主库 / 次库的数据库类型：mysql 或 sqlite；次库还可以 none（不设置，等于关掉容灾）。
    # 留空 = 自动推断（主库按 DATABASE_URL 判断，次库按 DB_FALLBACK_ENABLED 判断），
    # 也就是老 .env 不用改；管理后台里选过的值优先于这里（存 storage/db/roles.json）。
    DB_PRIMARY: str = _get("DB_PRIMARY", "").strip().lower()
    DB_SECONDARY: str = _get("DB_SECONDARY", "").strip().lower()
    # 看门狗探测主库间隔（秒）。0 = 只在启动时选库，运行中不切换
    DB_PROBE_INTERVAL: int = _get_int("DB_PROBE_INTERVAL", 30)
    # 主库 → SQLite 镜像间隔（秒）。0 = 不做周期镜像（启动时仍会镜像一次）
    DB_MIRROR_INTERVAL: int = _get_int("DB_MIRROR_INTERVAL", 300)
    # 容灾 SQLite 的落盘位置。SQLite 是单文件库，没有账号/密码概念，
    # 所以这里只开放「路径」与「锁等待」。要访问控制就把文件放在只有服务账号能读的目录。
    SQLITE_PATH: str = _get("SQLITE_PATH").strip()
    SQLITE_TIMEOUT: int = _get_int("SQLITE_TIMEOUT", 30)

    # ---- 歌词（音频预览的逐行/逐字歌词）----
    # 可以同时启用多个来源，前端搜索框旁边会出现「分类」切换：
    #   netease  直连网易云，免密钥；NETEASE_COOKIE 仅用于解锁逐字歌词（yrc）与翻译
    #   lyriclib 走 MC22 自建歌词库，读 LYRICS_API_BASE + LYRICS_API_KEY（+ 可选 Cookie）
    # 两套来源的凭据互相独立、可同时保留：
    #   LYRICS_PROVIDERS 列出启用哪些（逗号分隔，顺序即默认优先级）
    #   LYRICS_PROVIDER  仍保留为「默认来源」的单值写法，向后兼容
    # 两者都不写时：配了歌词库密钥就两个都启用，否则只有网易云。
    # 管理后台「歌词来源」里改的值优先于这里（存 system_settings，热生效）。
    # 凭据只放服务端，前端通过 /api/lyrics 代理访问，避免泄露。
    LYRICS_PROVIDER: str = _get("LYRICS_PROVIDER", "").strip().lower()
    LYRICS_PROVIDERS: str = _get("LYRICS_PROVIDERS", "").strip().lower()
    # 来源 A：网易云（Cookie 留空 → 逐行歌词）
    NETEASE_COOKIE: str = _get("NETEASE_COOKIE")
    # 来源 B：MC22 歌词库
    LYRICS_API_BASE: str = _get("LYRICS_API_BASE", "https://minecraftmc22.top/lyric/api/v1").rstrip("/")
    LYRICS_API_KEY: str = _get("LYRICS_API_KEY")
    # 歌词库站点自身的 Cookie（部分接口在登录态下才返回逐字/翻译；留空即不带）
    LYRICS_API_COOKIE: str = _get("LYRICS_API_COOKIE")

    # ---- Live2D 看板娘 ----
    # 模型根目录（默认项目根下的 live2d/），对外挂载为 /live2d；模型放 live2d/model/<模型名>/
    LIVE2D_DIR: Path = Path(_get("LIVE2D_DIR") or str(BASE_DIR / "live2d")).resolve()

    # ---- WebDAV ----
    # 总开关：false 时 /dav 所有方法直接 404。管理后台「站点」里的开关优先于这里。
    WEBDAV_ENABLED: bool = _get_bool("WEBDAV_ENABLED", True)

    # ---- 看板娘 AI 对话 ----
    # 总开关：false 时整块 AI 功能不可用（对话入口隐藏，接口 403）。改完要重启。
    AI_ENABLED: bool = _get_bool("AI_ENABLED", True)
    # 默认接口：开启后用户不用自己填 API（后台「看板娘 AI」卡片里也能改，优先级高于这里）。
    # 默认接口的地址与密钥只对管理员可见，普通用户只拿到「已由管理员提供」这个状态。
    AI_DEFAULT_ENABLED: bool = _get_bool("AI_DEFAULT_ENABLED", False)
    AI_DEFAULT_BASE_URL: str = _get("AI_DEFAULT_BASE_URL").strip()
    AI_DEFAULT_API_KEY: str = _get("AI_DEFAULT_API_KEY")
    AI_DEFAULT_MODEL: str = _get("AI_DEFAULT_MODEL").strip()
    # 高级配置：自定义协议 / 图片输入 / 思考模式 / 工具调用 / 输入输出上限
    AI_DEFAULT_PROTOCOL: str = _get("AI_DEFAULT_PROTOCOL", "auto").strip().lower()
    AI_DEFAULT_VISION: bool = _get_bool("AI_DEFAULT_VISION", False)
    AI_DEFAULT_THINKING: bool = _get_bool("AI_DEFAULT_THINKING", False)
    AI_DEFAULT_TOOLS: bool = _get_bool("AI_DEFAULT_TOOLS", True)
    AI_DEFAULT_MAX_INPUT: int = _get_int("AI_DEFAULT_MAX_INPUT", 0)
    AI_DEFAULT_MAX_OUTPUT: int = _get_int("AI_DEFAULT_MAX_OUTPUT", 0)

    # ---- 邮件服务（验证码发信）----
    # 实际配置以「管理后台 → 邮箱服务」为准（存 system_settings，热生效）；
    # 这里只是 .env 兜底，两者都没配时发码接口返回「未配置」。
    # 总开关：true/false；留空 = 自动（SMTP 账号密码配全就算开启，老 .env 不用改）
    MAIL_ENABLED: str = _get("MAIL_ENABLED", "").strip().lower()
    # 发件通道：smtp / billionmail；留空 = 自动（SMTP 配了账号就 smtp，否则 billionmail）
    MAIL_PROVIDER: str = _get("MAIL_PROVIDER", "").strip().lower()
    # 发件人（MAIL_FROM 留空则用 MAIL_USER）
    MAIL_FROM: str = _get("MAIL_FROM") or _get("MAIL_USER")
    MAIL_FROM_NAME: str = _get("MAIL_FROM_NAME", "CloudNETP")
    # ---- SMTP ----
    MAIL_HOST: str = _get("MAIL_HOST")
    MAIL_PORT: int = _get_int("MAIL_PORT", 465)
    MAIL_USER: str = _get("MAIL_USER")
    MAIL_PASSWORD: str = _get("MAIL_PASSWORD")
    # ssl / starttls / none；留空则由老开关 MAIL_SSL 推断（true=ssl，false=starttls）
    MAIL_SMTP_SECURITY: str = _get("MAIL_SMTP_SECURITY", "").strip().lower()
    MAIL_SSL: bool = _get_bool("MAIL_SSL", True)
    # ---- BillionMail（自建发件网关）----
    MAIL_BM_BASE: str = _get("MAIL_BM_BASE", "").strip().rstrip("/")
    MAIL_BM_TEMPLATE_PATH: str = _get("MAIL_BM_TEMPLATE_PATH", "/api/batch_mail/api/send").strip()
    MAIL_BM_DIRECT_PATH: str = _get("MAIL_BM_DIRECT_PATH", "/api/send").strip()
    # template = 主题/正文/发件人由 BillionMail 后台的 API 模板决定，只传变量
    # direct   = 直接 POST subject + html
    MAIL_BM_MODE: str = _get("MAIL_BM_MODE", "template").strip().lower()
    MAIL_BM_KEY: str = _get("MAIL_BM_KEY", "").strip()
    MAIL_BM_ADDRESSER: str = _get("MAIL_BM_ADDRESSER", "").strip()
    # 模板里引用验证码的变量名（对应 {{.API.code}}）
    MAIL_BM_CODE_VAR: str = _get("MAIL_BM_CODE_VAR", "code").strip()
    # 同一邮箱两次发码的最小间隔（秒）；后台「邮箱服务」里改的值优先
    MAIL_CODE_RESEND: int = _get_int("MAIL_CODE_RESEND", 60)

    @property
    def mail_ready(self) -> bool:
        """老名字保留：统一问 `mail_config.ready()`，后台配置优先于 .env。"""
        from . import mail_config

        return mail_config.ready()

    # ---- 第三方登录（Google / GitHub / Microsoft OAuth）----
    # 实际配置以「管理后台 → 第三方登录」为准（存 system_settings，热生效）；
    # 这里只是 .env 兜底。回调地址固定为 {SITE_URL}/api/auth/oauth/<provider>/callback，
    # 在 Google Cloud Console / GitHub OAuth App / Microsoft Entra 应用里要填成一模一样的一串。
    GOOGLE_CLIENT_ID: str = _get("GOOGLE_CLIENT_ID").strip()
    GOOGLE_CLIENT_SECRET: str = _get("GOOGLE_CLIENT_SECRET").strip()
    GITHUB_CLIENT_ID: str = _get("GITHUB_CLIENT_ID").strip()
    GITHUB_CLIENT_SECRET: str = _get("GITHUB_CLIENT_SECRET").strip()
    MICROSOFT_CLIENT_ID: str = _get("MICROSOFT_CLIENT_ID").strip()
    MICROSOFT_CLIENT_SECRET: str = _get("MICROSOFT_CLIENT_SECRET").strip()
    # 第三方登录首次进来时自动建号；留空 = 自动（配了任一 provider 就允许）
    OAUTH_AUTO_REGISTER: str = _get("OAUTH_AUTO_REGISTER", "").strip().lower()
    # 出站代理：服务器直连不上 Google/GitHub 时填，如 http://127.0.0.1:7890
    # （浏览器开得了授权页不代表服务器出得了网——换 token 是服务器自己发的请求）
    OAUTH_PROXY: str = _get("OAUTH_PROXY").strip()

    # ---- 存储 ----
    STORAGE_DIR: Path = Path(_get("STORAGE_DIR") or str(BASE_DIR / "storage")).resolve()
    THUMB_ENABLED: bool = _get_bool("THUMB_ENABLED", True)

    # ---- 配额与上传 ----
    DEFAULT_QUOTA_GB: int = _get_int("DEFAULT_QUOTA_GB", 10)
    MAX_FILE_SIZE_MB: int = _get_int("MAX_FILE_SIZE_MB", 4096)
    CHUNK_SIZE_MB: int = _get_int("CHUNK_SIZE_MB", 5)
    UPLOAD_SESSION_TTL_HOURS: int = _get_int("UPLOAD_SESSION_TTL_HOURS", 72)

    # ---- 注册开关 ----
    ALLOW_REGISTER: bool = _get_bool("ALLOW_REGISTER", True)

    @property
    def default_quota_bytes(self) -> int:
        return self.DEFAULT_QUOTA_GB * 1024 ** 3

    @property
    def max_file_size_bytes(self) -> int:
        return self.MAX_FILE_SIZE_MB * 1024 ** 2

    @property
    def chunk_size_bytes(self) -> int:
        return max(1, self.CHUNK_SIZE_MB) * 1024 ** 2

    @property
    def is_sqlite(self) -> bool:
        """当前**主库**是不是 SQLite（角色里选的，不是看 DATABASE_URL）。"""
        return self.primary_role == "sqlite"

    @property
    def blob_dir(self) -> Path:
        return self.STORAGE_DIR / "blobs"

    @property
    def tmp_dir(self) -> Path:
        return self.STORAGE_DIR / "tmp"

    @property
    def chunk_dir(self) -> Path:
        """分片上传中转区：storage/chunks/<session_id>/<index>.part"""
        return self.STORAGE_DIR / "chunks"

    @property
    def thumb_dir(self) -> Path:
        return self.STORAGE_DIR / "thumbs"

    @property
    def live2d_model_dir(self) -> Path:
        """Live2D 模型目录：live2d/model/<模型名>/xxx.model3.json"""
        return self.LIVE2D_DIR / "model"

    @property
    def avatar_dir(self) -> Path:
        """用户头像：storage/avatars/<user_id>-<随机>.webp"""
        return self.STORAGE_DIR / "avatars"

    @property
    def background_dir(self) -> Path:
        """自定义背景图：storage/backgrounds/<user_id>-<随机>.webp"""
        return self.STORAGE_DIR / "backgrounds"

    @property
    def cover_dir(self) -> Path:
        """个人主页顶部背景图：storage/covers/<user_id>-<随机>.webp

        和 background_dir（全站壁纸）分开存：两套图尺寸/用途都不一样，
        混在一个目录里清理时容易误删。
        """
        return self.STORAGE_DIR / "covers"

    @property
    def chat_dir(self) -> Path:
        """聊天图片与表情包：storage/chat/img-*.webp / stk-*.webp

        不进 blob 表、不占用户配额：都是为了「点开就说」的小图，
        走内容寻址没有收益，反而让删表情时要小心引用计数。
        """
        return self.STORAGE_DIR / "chat"

    @property
    def group_dir(self) -> Path:
        """群头像与群文件：storage/groups/<群 id>/...

        群文件是持久副本（不跟着发送者的网盘走），独立存放；
        群头像与用户头像同一套规格化逻辑，但单独一个目录方便整目录清理。
        """
        return self.STORAGE_DIR / "groups"

    # ---- 主库 / 次库 ----
    @property
    def mysql_url(self) -> str:
        """可用的 MySQL 连接串；DATABASE_URL 是 MySQL 就用它，否则看 DB_* 有没有配全。"""
        url = self.DATABASE_URL.strip()
        if url.startswith("mysql"):
            return url
        return _mysql_url_from_env()

    @property
    def sqlite_main_path(self) -> Path:
        """SQLite 主库用的文件。

        `DATABASE_URL` 本来就是 sqlite 时沿用它（老用户的 dev.db 不会被换掉，
        管理后台点「主库 = SQLite」立刻看到自己的数据）；否则放到 storage/db/primary.db。
        """
        url = self.DATABASE_URL.strip()
        if url.startswith("sqlite:///"):
            raw = url[len("sqlite:///") :].split("?", 1)[0]
            if raw and not raw.startswith(":"):  # 排除 sqlite:///:memory:
                path = Path(raw)
                return (path if path.is_absolute() else (BASE_DIR / path)).resolve()
        return self.STORAGE_DIR / "db" / "primary.db"

    @property
    def sqlite_main_url(self) -> str:
        url = self.DATABASE_URL.strip()
        return url if url.startswith("sqlite") else f"sqlite:///{self.sqlite_main_path.as_posix()}"

    @property
    def sqlite_spare_path(self) -> Path:
        """SQLite 次库用的文件：默认 storage/db/fallback.db，可用 SQLITE_PATH 改到别处。

        和主库文件撞在一起时自动换个名字——自己备份自己没有任何意义。
        """
        if self.SQLITE_PATH:
            path = Path(self.SQLITE_PATH).expanduser().resolve()
        else:
            path = self.STORAGE_DIR / "db" / "fallback.db"
        if path == self.sqlite_main_path:
            path = path.with_name(f"secondary{path.suffix or '.db'}")
        return path

    @property
    def sqlite_spare_url(self) -> str:
        return f"sqlite:///{self.sqlite_spare_path.as_posix()}"

    @property
    def roles(self) -> dict[str, str]:
        """主库 / 次库类型：{"primary": mysql|sqlite, "secondary": none|mysql|sqlite, "source": ...}。

        每个请求都可能问到，所以只做一次 stat + 内存比较（db_roles 自带 mtime 缓存）。
        """
        from . import db_roles

        default_primary = "mysql" if self.DATABASE_URL.strip().startswith("mysql") else "sqlite"
        default_secondary = "sqlite" if self.DB_FALLBACK_ENABLED else "none"

        saved = db_roles.read(self.STORAGE_DIR)
        if saved:
            primary, secondary = saved["primary"], saved["secondary"]
            source = "admin"
        else:
            primary = self.DB_PRIMARY if self.DB_PRIMARY in db_roles.PRIMARY_KINDS else default_primary
            # 值写错（例如 DB_SECONDARY=mysql5）就退回自动推断，别让站点起不来
            secondary = (
                self.DB_SECONDARY
                if self.DB_SECONDARY in db_roles.SECONDARY_KINDS
                else default_secondary
            )
            source = "env" if (self.DB_PRIMARY or self.DB_SECONDARY) else "default"

        # MySQL 没配账号/库名时选不了，退回 SQLite（否则启动就直接报连不上）
        mysql_ready = bool(self.mysql_url)
        if primary == "mysql" and not mysql_ready:
            primary = "sqlite"
        if secondary == "mysql" and not mysql_ready:
            secondary = "none"
        # 主库和次库都是同一个 MySQL 库等于自己备份自己，直接当没设置
        if secondary == "mysql" and primary == "mysql":
            secondary = "none"
        if secondary not in db_roles.SECONDARY_KINDS:
            secondary = "none"

        return {"primary": primary, "secondary": secondary, "source": source}

    @property
    def primary_role(self) -> str:
        return self.roles["primary"]

    @property
    def secondary_role(self) -> str:
        return self.roles["secondary"]

    @property
    def primary_db_url(self) -> str:
        """主库连接串：主库选 MySQL 就用 mysql_url，否则用本地 SQLite 文件。"""
        return self.mysql_url if self.primary_role == "mysql" else self.sqlite_main_url

    @property
    def secondary_db_url(self) -> str:
        """次库连接串；选「不使用」时为空串（= 不启用容灾）。"""
        role = self.secondary_role
        if role == "mysql":
            return self.mysql_url
        if role == "sqlite":
            return self.sqlite_spare_url
        return ""

    @property
    def secondary_enabled(self) -> bool:
        return bool(self.secondary_db_url)

    # 老名字保留：外部脚本与旧代码还在用 fallback_*
    @property
    def fallback_db_path(self) -> Path:
        """SQLite 次库文件（老名字）。"""
        return self.sqlite_spare_path

    @property
    def fallback_db_url(self) -> str:
        return self.sqlite_spare_url

    # ---- 地址 / TLS 派生值 ----
    @property
    def admin_split(self) -> bool:
        """是否把管理后台分到独立端口（ADMIN_PORT 与服务端口不同才生效）。"""
        return self.ADMIN_PORT > 0 and self.ADMIN_PORT != self.PORT

    @property
    def admin_base(self) -> str:
        return f"{self.scheme}://{self.HOST}:{self.ADMIN_PORT}"

    @property
    def ssl_enabled(self) -> bool:
        return bool(self.SSL_CERTFILE and self.SSL_KEYFILE)

    @property
    def scheme(self) -> str:
        return "https" if self.ssl_enabled else "http"

    @property
    def site_netloc(self) -> str:
        """SITE_URL 的 host:port，用于写操作来源校验与 Cookie 域。"""
        return urlsplit(self.SITE_URL).netloc if self.SITE_URL else ""

    @property
    def wildcard_host(self) -> bool:
        """HOST 是否是「通配监听地址」：0.0.0.0 / :: / 空。

        这类地址只能用于 bind，**不能填进浏览器地址栏**（0.0.0.0 不是一个可路由的目的地址，
        Chrome 124+ 会直接拦掉），所以对外展示时要换成 localhost 或局域网 IP。
        """
        return self.HOST in {"", "0.0.0.0", "::", "::0"}

    @property
    def lan_ip(self) -> str:
        """本机局域网 IP，拿不到返回空串。只做 UDP connect 选路，不发包、不联网。"""
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                sock.settimeout(0.4)
                sock.connect(("223.5.5.5", 80))
                return sock.getsockname()[0]
        except OSError:
            return ""

    @property
    def browse_url(self) -> str:
        """本机浏览器可直接打开的地址：通配地址自动换成 localhost。"""
        host = "localhost" if self.wildcard_host else self.HOST
        return f"{self.scheme}://{host}:{self.PORT}"

    @property
    def lan_url(self) -> str:
        """局域网内其它设备访问的地址；没监听通配地址或取不到 IP 时为空串。"""
        if not self.wildcard_host:
            return ""
        ip = self.lan_ip
        return f"{self.scheme}://{ip}:{self.PORT}" if ip else ""

    @property
    def public_base(self) -> str:
        """对外可访问的站点根地址（无尾斜杠）。"""
        if self.SITE_URL:
            return self.SITE_URL
        host = "localhost" if self.wildcard_host else self.HOST
        return f"{self.scheme}://{host}:{self.PORT}"

    @property
    def cookie_secure(self) -> bool:
        """HTTPS 下自动给会话 Cookie 加 Secure，避免明文回传。"""
        return self.COOKIE_SECURE or self.ssl_enabled


settings = Settings()


def refresh_db_settings() -> dict[str, tuple[object, object]]:
    """重读 .env 里的数据库配置，就地更新 settings 对象。

    其它模块都是 `from .config import settings` 持有同一个引用，所以必须原地 setattr，
    不能重新 new 一个 Settings（那样旧引用还是老值，库和配置会对不上）。
    返回 {键: (旧值, 新值)}，只含真正变化的项。
    """
    _load_env_file(ENV_FILE, refresh=True)
    changes: dict[str, tuple[object, object]] = {}

    def apply(name: str, value: object) -> None:
        old = getattr(settings, name)
        if old != value:
            setattr(settings, name, value)
            changes[name] = (old, value)

    apply("DATABASE_URL", _compose_database_url())
    apply("DB_ECHO", _get_bool("DB_ECHO", False))
    apply("DB_CONNECT_TIMEOUT", _get_int("DB_CONNECT_TIMEOUT", 10))
    apply("DB_TIMEOUT", _get_int("DB_TIMEOUT", 60))
    apply("DB_AUTO_CREATE", _get_bool("DB_AUTO_CREATE", True))
    apply("DB_FALLBACK_ENABLED", _get_bool("DB_FALLBACK_ENABLED", True))
    apply("DB_PRIMARY", _get("DB_PRIMARY", "").strip().lower())
    apply("DB_SECONDARY", _get("DB_SECONDARY", "").strip().lower())
    apply("DB_PROBE_INTERVAL", _get_int("DB_PROBE_INTERVAL", 30))
    apply("DB_MIRROR_INTERVAL", _get_int("DB_MIRROR_INTERVAL", 300))
    apply("SQLITE_PATH", _get("SQLITE_PATH").strip())
    apply("SQLITE_TIMEOUT", _get_int("SQLITE_TIMEOUT", 30))
    apply("SHARED_STATE_BACKEND", _get("SHARED_STATE_BACKEND", "auto").strip().lower())
    apply("REDIS_URL", _get("REDIS_URL", "").strip())
    apply("REDIS_KEY_PREFIX", _get("REDIS_KEY_PREFIX", "cloudnetp:").strip() or "cloudnetp:")
    apply("REDIS_CONNECT_TIMEOUT", _get_float("REDIS_CONNECT_TIMEOUT", 3.0))
    apply("REDIS_SOCKET_TIMEOUT", _get_float("REDIS_SOCKET_TIMEOUT", 3.0))
    return changes


STATIC_DIR = BASE_DIR / "static"
