"""CloudNETP 应用装配。"""

from __future__ import annotations

import logging
import re
import threading
import time
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, HTTPException, Request, Response, status
from fastapi.openapi.docs import get_swagger_ui_html
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
)
from fastapi.staticfiles import StaticFiles
from sqlalchemy.orm import Session
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import seo
from . import admin_entry
from .config import STATIC_DIR, settings
from .db import get_db
from .deps import require_admin
from .models import AdminAccount
from . import db_failover
from . import image_guard  # noqa: F401 - 导入即设置 Pillow 全局像素上限

# 非上传接口的请求体上限。Pydantic 会把整个 JSON 读进来再校验，chunked 请求
# 又没有 Content-Length，不在 ASGI 层挡一道的话，一个超大 JSON 就能把进程内存打满。
MAX_JSON_BODY = 32 * 1024 * 1024
# 只有「裸字节流」上传接口能绕过这个上限，且必须是精确路由：
# 以前整个 /api/uploads/ 前缀都跳过，结果 /api/uploads/init 这种 JSON 接口
# 也能收 32 MiB+ 的 body（未登录就会先被完整读进来）。
_UPLOAD_CHUNK_RE = re.compile(r"^/api/uploads/[^/]+/\d+$")
_DROP_CHUNK_RE = re.compile(r"^/api/public/quick/drop/[^/]+/[^/]+/\d+$")
_GROUP_FILE_RE = re.compile(r"^/api/conversations/\d+/files$")
# 申诉附件的裸 body 上传：体积由 appeal_attach_service 里按类型配置的上限控制，
# 不能套 32 MiB 的 JSON 上限（视频默认就允许 100 MiB）。
_BODY_SKIP_EXACT = ("/api/ban/appeal/attachment",)


def _skip_body_limit(method: str, path: str) -> bool:
    """这些路由自己边读边限流（文件大小/配额），不能套 JSON 的 32 MiB 上限。"""
    if path == "/dav" or path.startswith("/dav/"):
        return True
    if path in _BODY_SKIP_EXACT:
        return True
    if method != "PUT":
        return False
    if path == "/api/nodes/upload":
        return True
    return bool(
        _UPLOAD_CHUNK_RE.match(path)
        or _DROP_CHUNK_RE.match(path)
        or _GROUP_FILE_RE.match(path)
    )


class _BodyTooLarge(Exception):
    pass


class BodyLimitMiddleware:
    """挡住非上传接口的超大请求体（包括没有 Content-Length 的 chunked 流）。"""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope.get("type") != "http" or scope.get("method") not in ("POST", "PUT", "PATCH"):
            await self.app(scope, receive, send)
            return
        path = scope.get("path", "")
        if _skip_body_limit(scope.get("method", ""), path):
            await self.app(scope, receive, send)
            return
        headers = {key.lower(): value for key, value in scope.get("headers", [])}
        declared = headers.get(b"content-length", b"").decode("latin1")
        if declared.isascii() and declared.isdigit() and int(declared) > MAX_JSON_BODY:
            await _send_too_large(send)
            return
        total = 0
        response_started = False

        async def limited_receive():
            nonlocal total
            message = await receive()
            if message.get("type") == "http.request":
                total += len(message.get("body") or b"")
                if total > MAX_JSON_BODY:
                    raise _BodyTooLarge()
            return message

        async def tracked_send(message):
            nonlocal response_started
            if message.get("type") == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, tracked_send)
        except _BodyTooLarge:
            if not response_started:
                await _send_too_large(send)


async def _send_too_large(send) -> None:
    body = b'{"detail":"request body too large","code":413}'
    await send(
        {
            "type": "http.response.start",
            "status": status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode()),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})


# 管理后台端口只提供后台：个人网盘的接口与页面一律 404。
# 前端路由守卫已经会拦，但直接调接口 / 手工改 window 标记仍能绕，必须在服务端也挡一道。
_ADMIN_BLOCK_PREFIXES = (
    "/api/ai",
    "/api/chat",
    "/api/collab",
    "/api/friends",
    "/api/nodes",
    "/api/search",
    "/api/shares",
    "/api/quick",
    "/api/uploads",
    "/api/trash",
    "/api/lyrics",
    "/api/public",
    "/api/profile",
    "/api/social",
    "/api/feedback",
    "/api/quota",
    "/api/tasks",
    "/dav",
)


def _admin_blocked_path(path: str) -> bool:
    if path == "/dav" or path.startswith("/dav/"):
        return True
    if path == "/pickup" or path.startswith(("/s/", "/u/", "/drop/")):
        return True
    return any(path == prefix or path.startswith(prefix + "/") for prefix in _ADMIN_BLOCK_PREFIXES)

logger = logging.getLogger("uvicorn.error").getChild("cloudnetp")


def _prepare_dirs() -> None:
    for path in (
        settings.STORAGE_DIR,
        settings.blob_dir,
        settings.tmp_dir,
        settings.thumb_dir,
        settings.chunk_dir,
        settings.live2d_model_dir,
    ):
        path.mkdir(parents=True, exist_ok=True)


def _startup_maintenance() -> None:
    """清理过期的上传会话分片、超期回收站条目，以及作废的站内快传暂存文件。"""
    from . import node_service, quick_service, upload_service
    from .settings_store import get_int

    with db_failover.current_sessionmaker()() as db:
        try:
            stale = upload_service.gc_stale_sessions(db)
            db.commit()
            if stale:
                logger.info("清理过期上传会话 %s 个", stale)
        except Exception:  # pragma: no cover - 维护任务不应阻断启动
            db.rollback()
            logger.exception("清理上传会话失败")
        try:
            days = get_int(db, "trash_retention_days")
            removed = node_service.purge_expired(db, days)
            db.commit()
            if removed:
                logger.info("回收站保留期 %s 天，清理 %s 个条目", days, removed)
        except Exception:  # pragma: no cover
            db.rollback()
            logger.exception("清理回收站失败")
        try:
            # 待接收超过 7 天的站内快传作废，暂存文件一并回收（不占用户配额的副本）
            result = quick_service.cleanup_sends(db)
            db.commit()
            if result.get("expired") or result.get("purged"):
                logger.info(
                    "站内快传清理：作废 %s 条，删除记录 %s 条",
                    result.get("expired", 0),
                    result.get("purged", 0),
                )
        except Exception:  # pragma: no cover
            db.rollback()
            logger.exception("清理站内快传失败")


# 双端口模式下两个实例共用同一个过程：建表、迁移、维护任务、后台线程只需要跑一次，
# 第二个实例等第一个初始化完再放行（不同线程，阻塞 await 不影响先启动的那个）。
_boot_lock = threading.Lock()
_boot_ready = threading.Event()
_boot_started = False


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _boot_started
    with _boot_lock:
        mine = not _boot_started
        if mine:
            _boot_started = True
    if not mine:
        # 后启动的那个实例：等第一个把库和后台线程都准备好
        _boot_ready.wait(timeout=120)
        yield
        return

    started = time.perf_counter()
    _prepare_dirs()
    active_mode = db_failover.startup()
    logger.info(
        "建表检查完成 %.1fs | 数据库模式 %s",
        time.perf_counter() - started,
        active_mode,
    )
    if settings.SECRET_KEY_IS_EPHEMERAL:
        logger.warning("SECRET_KEY 未配置，使用临时密钥：重启后所有会话失效，请在 .env 中设置。")
    # 全新安装：输出首次初始化令牌（创建首位站长时必须填写，防止后台端口暴露被抢注）
    try:
        from . import admin_migration
        from .db import SessionLocal

        with SessionLocal() as _db:
            if admin_migration.is_setup_required(_db):
                if (settings.ADMIN_BOOTSTRAP_TOKEN or "").strip():
                    logger.warning(
                        "管理后台尚未初始化：请用 .env 里 ADMIN_BOOTSTRAP_TOKEN 的值作为初始化令牌创建首位站长"
                    )
                else:
                    logger.warning(
                        "管理后台尚未初始化：首次创建站长的初始化令牌为 %s（同时保存在 %s；也可在 .env 设置 ADMIN_BOOTSTRAP_TOKEN）",
                        admin_migration.bootstrap_token(),
                        admin_migration.bootstrap_token_path(),
                    )
    except Exception:
        logger.exception("检查管理后台初始化状态失败")
    # 共享运行态后端提示：启用 Redis 时做一次连通性探测（失败仅告警，不阻断启动）
    from . import shared_state

    state_backend = shared_state.backend()
    if state_backend == "redis":
        if shared_state.ping():
            logger.info("共享运行态后端：redis（连通正常）")
        else:
            logger.warning("共享运行态后端：redis（当前无法连接，请检查 REDIS_URL 与依赖）")
    else:
        logger.info("共享运行态后端：%s", state_backend)
    # 网易云 Cookie 读进内存：取歌词的路径就不用每次查库；失败时自动退回 .env
    from . import netease_auth

    netease_auth.hydrate()
    # 歌词来源（后台可能配了歌词库密钥/地址）也读进内存，同样失败就先用 .env
    from . import lyrics_config

    lyrics_config.hydrate()
    # AI 默认接口（后台可覆盖 .env）也是同一套路
    from . import ai_defaults

    ai_defaults.hydrate()
    # 邮箱服务（后台可覆盖 .env）同样读进内存：/api/meta 每次都要问它能不能发码
    from . import mail_config

    mail_config.hydrate()
    # 第三方登录（Google / GitHub）的客户端凭据：登录页每次都要问「哪些按钮该显示」
    from . import oauth_config

    oauth_config.hydrate()
    _startup_maintenance()
    # 存储空间的自动清理：管理员在后台设了整点才真正执行，没开时线程只是空转
    from . import cleanup_service

    cleanup_service.start_scheduler()
    # 持久化后台任务 worker：异步删号/重清理；多实例靠条件 UPDATE 原子抢任务
    from . import job_queue

    job_queue.start_worker()
    # 自动更新看门狗：默认关闭；管理员可在后台自定义间隔或每天固定时刻
    from . import update_service

    update_service.start_auto_watcher()
    update_service.start_startup_check()
    # AI 审核自动处置：默认关闭；管理员在后台打开后按配置轮询
    from . import ai_audit_service

    ai_audit_service.start_auto_loop()
    logger.info(
        "监听配置 %s://%s:%s（.env）| 若与 uvicorn 打印的地址不一致，说明启动方式没走 run.py / main.py",
        settings.scheme,
        settings.HOST,
        settings.PORT,
    )
    if settings.wildcard_host:
        lan = settings.lan_url
        logger.info(
            "浏览器访问 %s%s —— %s 只是「监听所有网卡」，不是能打开的地址",
            settings.browse_url,
            f"，局域网内的设备用 {lan}" if lan else "",
            settings.HOST or "0.0.0.0",
        )
    else:
        logger.info("浏览器访问 %s", settings.browse_url)
    logger.info(
        "CloudNETP %s 启动完成（共 %.1fs）| DB=%s",
        settings.VERSION,
        time.perf_counter() - started,
        db_failover.active_db_label(),
    )
    # 初始化完成：放行另一个端口上的实例
    _boot_ready.set()
    yield


def _mark_shell(html: str, attrs: str) -> str:
    """把部署形态写进首页的 <html> 标签。

    内联脚本可能被 CSP、反代或浏览器扩展拦掉；写在标签上的 data 属性
    不依赖脚本执行，CSS 也能据此收起导航。模板里没有 <html> 时原样返回。
    """
    if "<html " in html:
        return html.replace("<html ", f"<html {attrs} ", 1)
    if "<html>" in html:
        return html.replace("<html>", f"<html {attrs}>", 1)
    return html


def create_app(*, admin_edition: bool = False, allow_admin: bool | None = None) -> FastAPI:
    """装配一个应用实例。

    admin_edition=True 是管理后台端口专用的实例：额外挂 /api/admin/*，
    并在首页注入 window.__CLOUDNETP_ADMIN__，让前端强制进 #/admin。
    两个实例共享同一套 engine / 存储目录，只是暴露的路由不同。

    allow_admin：是否挂 /api/admin/*（默认跟 admin_edition 一致）。
    不分端口部署时（ADMIN_PORT 与 PORT 相同）主站要保持老行为，
    由末尾的 app = create_app(allow_admin=...) 显式传 True。
    """
    if allow_admin is None:
        allow_admin = admin_edition
    app = FastAPI(
        title="CloudNETP",
        version=settings.VERSION,
        lifespan=lifespan,
        # 默认的 /docs、/redoc、/openapi.json 会公开列出所有接口（含 /api/admin/*），
        # 这里全关掉，改成下面的自定义路由，只放给管理员看。
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.add_middleware(BodyLimitMiddleware)

    if admin_edition:
        @app.middleware("http")
        async def block_drive_on_admin_port(request: Request, call_next):
            """管理端口不提供个人网盘：个人接口 / 分享页 / 取件页全部当不存在。"""
            if _admin_blocked_path(request.url.path):
                return JSONResponse(
                    {"detail": "Not Found", "code": status.HTTP_404_NOT_FOUND},
                    status_code=status.HTTP_404_NOT_FOUND,
                )
            return await call_next(request)


    app.state.admin_edition = admin_edition
    # 单端口部署也挂后台接口：消息中心据此决定要不要下发 admin 口径的通知
    app.state.allow_admin = allow_admin

    if not allow_admin:
        @app.middleware("http")
        async def block_admin_api(request: Request, call_next):
            """管理接口只在管理后台端口开放，前台一律当它不存在。

            这里按前缀拦而不是少挂路由：/api/admin/* 除了 routers/admin.py，
            ban / feedback / update 里也各有一两个，前缀拦截能一并盖住，
            以后新加的后台接口也不用再回来补名单。
            """
            path = request.url.path
            if path == "/api/admin" or path.startswith("/api/admin/"):
                return JSONResponse(
                    {"detail": "Not Found", "code": status.HTTP_404_NOT_FOUND},
                    status_code=status.HTTP_404_NOT_FOUND,
                )
            return await call_next(request)


    @app.get("/api/openapi.json", include_in_schema=False)
    def openapi_spec(_: AdminAccount = Depends(require_admin)) -> JSONResponse:
        """接口清单只对管理员开放（内网自用项目，不打算对外提供 API 文档）。"""
        return JSONResponse(app.openapi())


    @app.get("/api/docs", include_in_schema=False)
    def api_docs(_: AdminAccount = Depends(require_admin)) -> HTMLResponse:
        return get_swagger_ui_html(
            openapi_url="/api/openapi.json",
            title=f"{settings.APP_NAME} API",
            swagger_favicon_url="/assets/favicon-32.png",
        )


    @app.exception_handler(StarletteHTTPException)
    async def http_exception_handler(request: Request, exc: StarletteHTTPException):
        return JSONResponse(
            status_code=exc.status_code,
            content={"detail": exc.detail, "code": exc.status_code},
            headers=getattr(exc, "headers", None),
        )


    @app.middleware("http")
    async def static_no_cache(request: Request, call_next):
        """静态资源必须回源验证（配合 ETag 走 304），避免浏览器启发式缓存吃旧文件。"""
        response = await call_next(request)
        path = request.url.path
        if path.startswith("/static/") or path.startswith("/assets/"):
            response.headers["Cache-Control"] = "no-cache"
        return response


    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        """通用安全响应头：防 MIME 嗅探、防被外站 iframe、少漏 Referer。

        加在最后 = 最外层，404 / 中间件提前返回的响应也会带上。
        预览页自己设的 CSP 不动；HSTS 只在 HTTPS 下补（HTTP 下浏览器会忽略）。
        """
        response = await call_next(request)
        headers = response.headers
        headers.setdefault("X-Content-Type-Options", "nosniff")
        headers.setdefault("X-Frame-Options", "SAMEORIGIN")
        # 分享链接的 token 在路径里，跨站图片/链接不该把带 token 的地址送出去
        headers.setdefault("Referrer-Policy", "no-referrer")
        if request.url.scheme == "https":
            headers.setdefault("Strict-Transport-Security", "max-age=31536000")
        return response


    @app.get("/api/version")
    def version() -> dict:
        return {"version": settings.VERSION, "app": settings.APP_NAME}


    def _index_html(db: Session) -> Response:
        """首页：返回前把 SEO 元信息（title / description / og:* / canonical）写进 <head>。

        爬虫和 IM 的链接预览不跑 JS，这些标签只能在服务端拼好。
        读设置失败（比如主库抖了一下）就退回原样的静态页，首页不能因为 SEO 挂掉。
        后台端口额外注入一个标记，前端据此强制进 #/admin 并隐藏网盘导航。
        """
        try:
            html = seo.render_index(db)
        except Exception:  # pragma: no cover - 兜底，正常不会走到
            logger.exception("注入 SEO 元信息失败，回退静态首页")
            html = ""
        if not html:
            html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
        # <html> 上的标记先写：内联脚本被 CSP / 代理拦掉时，CSS 也能收起导航
        if admin_edition:
            html = _mark_shell(html, 'data-admin-edition="1"')
            html = html.replace("</head>", "  <script>window.__CLOUDNETP_ADMIN__=true;</script>\n</head>", 1)
        elif not allow_admin:
            # 前台已经把后台分出去了：前端据此隐藏入口、不让进 #/admin。
            # 后台端口不写进首页（匿名访客也能拿到，等于把后台端口告诉扫描器），
            # 而是随管理员登录后的 user 载荷下发（见 user_payload 的 adminPort）。
            html = _mark_shell(html, 'data-no-admin="1"')
            html = html.replace(
                "</head>",
                "  <script>window.__CLOUDNETP_NO_ADMIN__=true;</script>\n</head>",
                1,
            )
        return HTMLResponse(html, headers={"Cache-Control": "no-cache"})


    @app.get("/", include_in_schema=False)
    def index(db: Session = Depends(get_db)) -> Response:
        # 后台端口设了自定义入口后，根路径不再暴露登录页
        if admin_edition and admin_entry.resolve(db):
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Not Found")
        return _index_html(db)

    @app.get("/robots.txt", include_in_schema=False)
    def robots_txt(db: Session = Depends(get_db)) -> PlainTextResponse:
        """不收录时整站 Disallow；收录时挡掉接口、分享页、取件页这些不该被抓的路径。"""
        # 后台端口不对外提供站点 SEO 文件，避免把隐藏入口暴露给爬虫
        if admin_edition:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Not Found")
        try:
            text = seo.robots_txt(db)
        except Exception:  # pragma: no cover - 读不到设置时按最保守的策略来
            text = "User-agent: *\nDisallow: /\n"
        return PlainTextResponse(text, headers={"Cache-Control": "no-cache"})


    @app.get("/sitemap.xml", include_in_schema=False)
    def sitemap(db: Session = Depends(get_db)) -> Response:
        """只在「允许收录 + 填了公开地址」时给出；否则 404，避免出现指向 localhost 的站点地图。"""
        if admin_edition:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Not Found")
        xml = seo.sitemap_xml(db)
        if not xml:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "站点地图未启用")
        return Response(
            content=xml,
            media_type="application/xml",
            headers={"Cache-Control": "no-cache"},
        )


    @app.get("/favicon.ico", include_in_schema=False)
    def favicon() -> FileResponse:
        """根路径兜底：浏览器即使没读到 link 标签也会主动请求 /favicon.ico。"""
        return FileResponse(STATIC_DIR / "assets" / "favicon.ico", media_type="image/x-icon")


    @app.get("/terms", include_in_schema=False)
    def terms_page() -> FileResponse:
        """用户协议：登录/注册页的「已阅读并同意」指向这里，未登录也能打开。"""
        return FileResponse(STATIC_DIR / "terms.html", headers={"Cache-Control": "no-cache"})


    @app.get("/privacy", include_in_schema=False)
    def privacy_page() -> FileResponse:
        """隐私政策：同上，独立页面，不依赖登录态。"""
        return FileResponse(STATIC_DIR / "privacy.html", headers={"Cache-Control": "no-cache"})


    @app.get("/manifest.webmanifest", include_in_schema=False)
    def webmanifest() -> FileResponse:
        """PWA 清单。必须挂在根路径，start_url / scope 才能覆盖整站。"""
        return FileResponse(
            STATIC_DIR / "manifest.webmanifest",
            media_type="application/manifest+json",
            headers={"Cache-Control": "no-cache"},
        )


    @app.get("/sw.js", include_in_schema=False)
    def service_worker() -> FileResponse:
        """Service Worker 必须在根路径，作用域才能是 /。永远不缓存。"""
        return FileResponse(
            STATIC_DIR / "sw.js",
            media_type="application/javascript",
            headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"},
        )


    if STATIC_DIR.is_dir():
        app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
        app.mount("/assets", StaticFiles(directory=STATIC_DIR / "assets"), name="assets")

    # Live2D 模型：/live2d/model/<模型名>/xxx.model3.json，目录不存在时先建出来再挂载
    settings.live2d_model_dir.mkdir(parents=True, exist_ok=True)
    app.mount("/live2d", StaticFiles(directory=settings.LIVE2D_DIR), name="live2d")

    from .routers import admin as admin_router  # noqa: E402
    from .routers import admin_account as admin_account_router  # noqa: E402
    from .routers import admin_ai as admin_ai_router  # noqa: E402
    from .routers import admin_migration as admin_migration_router  # noqa: E402
    from .routers import ai as ai_router  # noqa: E402
    from .routers import ai_audit as ai_audit_router  # noqa: E402
    from .routers import auth as auth_router  # noqa: E402
    from .routers import ban as ban_router  # noqa: E402
    from .routers import chat as chat_router  # noqa: E402
    from .routers import chat_ws as chat_ws_router  # noqa: E402
    from .routers import collab as collab_router  # noqa: E402
    from .routers import dav as dav_router  # noqa: E402
    from .routers import feedback as feedback_router  # noqa: E402
    from .routers import quota as quota_router  # noqa: E402
    from .routers import tasks as tasks_router  # noqa: E402
    from .routers import social as social_router  # noqa: E402
    from .routers import live2d as live2d_router  # noqa: E402
    from .routers import nodes as nodes_router  # noqa: E402
    from .routers import oauth as oauth_router  # noqa: E402
    from .routers import passkeys as passkeys_router  # noqa: E402
    from .routers import profile as profile_router  # noqa: E402
    from .routers import quick as quick_router  # noqa: E402
    from .routers import shares as shares_router  # noqa: E402
    from .routers import update as update_router  # noqa: E402
    from .routers import uploads as uploads_router  # noqa: E402

    app.include_router(auth_router.router)
    app.include_router(oauth_router.router)
    app.include_router(passkeys_router.router)
    app.include_router(ban_router.router)
    app.include_router(nodes_router.router)
    app.include_router(shares_router.router)
    app.include_router(quick_router.router)
    app.include_router(uploads_router.router)
    # 后台主路由只挂在管理后台端口；前台连路由表里都不出现
    if allow_admin:
        app.include_router(admin_router.router)
        app.include_router(admin_account_router.router)
        app.include_router(admin_migration_router.router)
        app.include_router(admin_ai_router.router)
        app.include_router(ai_audit_router.router)
    app.include_router(dav_router.router)
    app.include_router(live2d_router.router)
    app.include_router(feedback_router.router)
    app.include_router(quota_router.router)
    app.include_router(tasks_router.router)
    app.include_router(social_router.router)
    app.include_router(chat_router.router)
    app.include_router(chat_ws_router.router)
    app.include_router(collab_router.router)
    app.include_router(profile_router.router)
    app.include_router(update_router.router)
    app.include_router(ai_router.router)


    @app.get("/s/{token}", include_in_schema=False)
    def share_page(token: str) -> FileResponse:
        """公开分享页（独立页面，不依赖登录态）。"""
        return FileResponse(STATIC_DIR / "share.html", headers={"Cache-Control": "no-cache"})


    @app.get("/u/{token}", include_in_schema=False)
    def profile_page(token: str) -> FileResponse:
        """公开个人主页（独立页面，不依赖登录态）。"""
        return FileResponse(STATIC_DIR / "profile.html", headers={"Cache-Control": "no-cache"})


    @app.get("/pickup", include_in_schema=False)
    def pickup_page() -> FileResponse:
        """免登录取件页：输 6 位取件码下载文件。"""
        return FileResponse(STATIC_DIR / "quick.html", headers={"Cache-Control": "no-cache"})


    @app.get("/drop/{token}", include_in_schema=False)
    def drop_page(token: str) -> FileResponse:
        """扫码直传页：手机扫码后打开这里，往会话主人的目录里传文件。"""
        return FileResponse(STATIC_DIR / "quick.html", headers={"Cache-Control": "no-cache"})


    # --------------------------------------------------------------------------- #
    # 路径式入口 → hash 路由
    # --------------------------------------------------------------------------- #
    # 前端是 hash 路由（/#/admin）。总有人把地址写成 /admin 或 /admin#/admin
    # （旧书签、外部链接、手敲），这类请求以前直接 404。
    # 这里把已知视图名 302 到 /#/<视图>；Location 自带 fragment，
    # 浏览器不会继承原来的 #/admin，所以最终就是干净的 /#/admin。
    VIEW_ROUTES = frozenset(
        {
            "files",
            "shares",
            "quick",
            "trash",
            "chat",
            "friends",
            "mascot",
            "notices",
            "settings",
            "about",
            "feedback",
            "quota",
            "tasks",
            "admin",
            "appeal",
            "profile",
        }
    )


    @app.get("/{view}", include_in_schema=False)
    def view_route_alias(view: str, db: Session = Depends(get_db)) -> Response:
        # 后台端口：只认自定义入口；设了入口后其它路径一律 404（旧 /admin 书签也失效）
        if admin_edition:
            entry = admin_entry.resolve(db)
            if entry:
                if view == entry:
                    return _index_html(db)
                # 设了入口后，前缀 / 其它视图 / 旧别名都不再是后台
                raise HTTPException(status.HTTP_404_NOT_FOUND, "Not Found")
            # 没设入口：根路径已经是后台登录页，/admin 只做书签兼容；
            # 个人网盘的 /files、/settings 等路径在管理端口一律 404
            if view == "admin":
                return RedirectResponse("/#/admin", status_code=status.HTTP_302_FOUND)
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Not Found")
        if view not in VIEW_ROUTES:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Not Found")
        return RedirectResponse(f"/#/{view}", status_code=status.HTTP_302_FOUND)


    if admin_edition:
        @app.get("/{path:path}", include_in_schema=False)
        def admin_entry_tail(path: str, db: Session = Depends(get_db)) -> Response:
            """兜住 /<entry>/ 这类带尾斜杠的入口；其它未匹配路径 404。"""
            entry = admin_entry.resolve(db)
            if entry and path.rstrip("/") == entry:
                return _index_html(db)
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Not Found")

    return app


# 不分端口时主站要保留后台（老部署行为）；分了端口前台就彻底没有后台
app = create_app(allow_admin=not settings.admin_split)
# 管理后台端口专用实例（run.py 在 ADMIN_PORT 上启动它）
admin_app = create_app(admin_edition=True)
