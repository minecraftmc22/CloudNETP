"""注册 / 登录 / 当前用户 / 偏好设置 / 找回密码。"""

from __future__ import annotations

import base64
import hashlib
import html as html_lib
import ipaddress
import math
import secrets
import time
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from fastapi.responses import FileResponse, JSONResponse
from sqlalchemy import func, or_, select, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from .. import account_service
from .. import admin_auth
from .. import admin_entry
from .. import admin_service
from .. import ban_service
from .. import captcha as cap
from .. import email_code
from .. import human_verify as hv
from .. import job_queue
from .. import shared_state
from .. import mail_config
from .. import mail_service
from .. import oauth_config
from .. import passkey_service
from .. import profile_service as ps
from .. import dav_auth as da
from .. import settings_store, trash_guard
from .. import seo
from .. import twofa
from .. import webauthn_chal
from ..config import settings
from ..db import get_db
from ..deps import get_current_user
from ..models import AdminAccount, Passkey, User, utcnow
from ..schemas import (
    AccountDeleteIn,
    EmailBindIn,
    EmailCodeIn,
    EmailVerifyIn,
    ForgotCheckIn,
    ForgotStartIn,
    LoginIn,
    MeEmailCodeIn,
    PasskeyAssertIn,
    PasskeyLoginOptionsIn,
    PasskeyLoginVerifyIn,
    PasswordIn,
    PasswordInitIn,
    PasswordOnlyIn,
    ProfileIn,
    RegisterIn,
    ResetPasswordIn,
    SettingsIn,
    TrashSwitchIn,
    TwoFactorEmailVerifyIn,
    TwoFactorIn,
    TwoFactorTicketIn,
)
from ..security import (
    check_origin,
    client_ip,
    create_admin_token,
    create_token,
    decode_token,
    email_problem,
    hash_password,
    normalize_email,
    password_problem,
    pending_uid,
    read_body_limited,
    sign_ban_ticket,
    sign_pending,
    sign_reset,
    username_problem,
    verify_password,
    verify_pending,
    verify_reset,
)
from .. import session_service
from ..user_service import ensure_settings, log_action, user_payload

router = APIRouter(prefix="/api", tags=["auth"])

_FAIL_WINDOW = 15 * 60
_FAIL_LIMIT = 5
# 连续失败到这个次数就必须过验证码（需求：输错两次开始弹）
CAPTCHA_AFTER_FAILURES = 2

_FAIL_MESSAGE = "用户名或密码错误"

_FAIL_PREFIX = "auth:fail:"


def _rate_key(request: Request, account: str) -> str:
    return f"{client_ip(request)}|{account.strip().lower()}"


def _login_rate_key(request: Request, user: User | None, ident: str) -> str:
    """登录失败计数按账号 ID 分桶：用户名和邮箱是同一个人的两种写法。

    账号不存在时退回规范化后的输入；存在时一律用 uid，避免「用户名试 5 次、
    邮箱再试 5 次」把总尝试次数翻倍。
    """
    return _rate_key(request, f"uid:{user.id}" if user is not None else ident)


def _fail_name(key: str) -> str:
    slug = hashlib.sha256(key.encode("utf-8", "replace")).hexdigest()[:32]
    return f"{_FAIL_PREFIX}{slug}"


class _FailuresView:
    """兼容旧测试/调用的视图：暴露 pop/clear/len。"""

    def pop(self, key: str, default=None):
        shared_state.delete(_fail_name(key))
        return default

    def clear(self) -> None:
        shared_state.clear_prefix(_FAIL_PREFIX)

    def __len__(self) -> int:
        return shared_state.count_prefix(_FAIL_PREFIX)


_failures = _FailuresView()

_FAIL_PRUNE_AT = 2000


def _prune_failures(now: float) -> None:
    """共享状态按 TTL 自动过期，旧调用保留为空操作。"""
    return None


def _recent_failures(key: str) -> int:
    """返回 15 分钟窗口内的失败次数（存列表，精确按滑动窗口过滤）。"""
    now = time.time()
    data = shared_state.get_json(_fail_name(key))
    if not isinstance(data, list):
        return 0
    recent = []
    for raw in data:
        try:
            stamp = float(raw)
        except (TypeError, ValueError):
            continue
        if now - stamp <= _FAIL_WINDOW:
            recent.append(stamp)
    return len(recent)


def _guard_rate(key: str) -> None:
    if _recent_failures(key) >= _FAIL_LIMIT:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS, "失败次数过多，请 15 分钟后再试"
        )


def _record_failure(key: str) -> None:
    name = _fail_name(key)
    with shared_state.distributed_lock("auth:rate:lock:" + name[-24:], ttl=10, timeout=5):
        now = time.time()
        data = shared_state.get_json(name)
        stamps: list[float] = []
        if isinstance(data, list):
            for raw in data:
                try:
                    stamp = float(raw)
                except (TypeError, ValueError):
                    continue
                if now - stamp <= _FAIL_WINDOW:
                    stamps.append(stamp)
        stamps.append(now)
        shared_state.set_json(name, stamps[-_FAIL_LIMIT * 2 :], _FAIL_WINDOW)


def _clear_failures(key: str) -> None:
    shared_state.delete(_fail_name(key))


def _auth_error(message: str, need_captcha: bool, failures: int = 0) -> JSONResponse:
    """登录失败统一出口：把「要不要验证码」明确告诉前端。"""
    return JSONResponse(
        status_code=status.HTTP_401_UNAUTHORIZED,
        content={"detail": message, "needCaptcha": need_captcha, "failures": failures},
    )


def _banned_response(user: User, request: Request) -> JSONResponse:
    """封禁账号的登录结果：403 + 结构化 detail，并下发短期申诉票据。"""
    ticket = sign_ban_ticket(user.id, ban_service.stamp_of(user))
    res = JSONResponse(
        status_code=status.HTTP_403_FORBIDDEN,
        content={
            "detail": {
                "code": "banned",
                "message": "你已被管理员封禁",
                "username": user.username,
                "ban": ban_service.info(user),
                "ticket": ticket,
            }
        },
    )
    # 票据同时写 cookie：刷新申诉页、或换标签页打开都能继续用
    res.set_cookie(
        ban_service.BAN_COOKIE,
        ticket,
        max_age=3600,
        httponly=True,
        samesite="lax",
        secure=settings.cookie_secure or request.url.scheme == "https",
        path="/",
    )
    return res


def _check_login_allowed(
    db: Session, user: User, request: Request, method: str = "password"
) -> JSONResponse | None:
    """登录前的共同闸门：封禁（到期懒解封）+ 后台端口只认管理员。

    返回 None = 放行；返回 JSONResponse = 账号被封禁，直接原样返回给前端。
    """
    if user.banned:
        # 到期自动解封，直接放行；没到期就把封禁详情 + 申诉票据交给前端
        if ban_service.lift_expired(db, user):
            log_action(db, "ban_expired", user.id, {"reason": "到期自动解封"}, request)
            db.commit()
        else:
            log_action(
                db,
                "login_banned",
                user.id,
                {"account": user.username, "method": method},
                request,
            )
            db.commit()
            return _banned_response(user, request)

    # 管理后台端口不提供普通用户登录：管理员账号已独立，必须走 /api/admin/auth/login
    _app_state = getattr(request.scope.get("app"), "state", None)
    if getattr(_app_state, "admin_edition", False):
        log_action(
            db,
            "login_admin_denied",
            user.id,
            {"account": user.username, "method": method},
            request,
        )
        db.commit()
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, "管理后台请使用管理员账号登录"
        )
    return None


def _set_session(db: Session, response: Response, user: User, request: Request) -> None:
    """发会话 Cookie。每次登录都落一条 login_sessions（设备管理能看到）。

    在 token_version 已经 bump 过的场景（改密码 / 换绑邮箱），调用方先
    revoke_all 把旧会话标记下线，这里再给当前设备签新的。
    """
    row = session_service.start_session(db, user, request)
    # get_db 请求结束只 close 不 commit，这行必须自己提交，否则设备记录
    # 会跟着请求一起回滚，token 里的 sid 查不到、下一次请求就 401
    db.commit()
    token = create_token(user.id, user.token_version, sid=row.sid)
    response.set_cookie(
        key=settings.COOKIE_NAME,
        value=token,
        max_age=settings.SESSION_TTL_SECONDS,
        httponly=True,
        samesite="lax",
        secure=settings.cookie_secure or request.url.scheme == "https",
        path="/",
    )


def _current_sid(request: Request) -> str | None:
    token = request.cookies.get(settings.COOKIE_NAME)
    payload = decode_token(token) if token else None
    return str(payload["s"]) if payload and payload.get("s") else None


@router.get("/meta")
def meta(db: Session = Depends(get_db)) -> dict:
    from .. import db_failover

    mail_cfg = mail_config.resolved()
    mail_ready = mail_config.ready(mail_cfg)
    mail_enabled = bool(mail_cfg.get("enabled"))

    return {
        "appName": settings_store.get_value(db, "site_name"),
        # 后台填了 SEO 标题就用它当浏览器标签页标题，跟服务端注入的 <title> 保持一致
        "seoTitle": settings_store.get_value(db, "seo_title"),
        "version": settings.VERSION,
        "allowRegister": settings_store.get_flag(db, "allow_register"),
        # 站里还没有用户：这次注册会自动成为超级管理员，注册页拿它做提示
        "firstUser": db.scalar(select(func.count()).select_from(User)) == 0,
        "announcement": settings_store.get_value(db, "site_announcement"),
        # 站点默认外观：登录页按这个上色；对没自己选过壁纸 / 主题色的用户也生效
        "defaultWallpaper": settings_store.get_value(db, "default_wallpaper") or "sakura",
        "defaultAccentColor": settings_store.get_value(db, "default_accent_color") or "#c084fc",
        "defaultThemeStyle": settings_store.get_value(db, "default_theme_style") or "classic",
        "defaultFontScale": settings_store.get_int(db, "default_font_scale") or 100,
        "chunkSize": settings_store.get_int(db, "chunk_size_bytes") or settings.chunk_size_bytes,
        "maxFileSize": settings_store.get_int(db, "max_file_size_bytes"),
        "trashRetentionDays": settings_store.get_int(db, "trash_retention_days"),
        "siteUrl": settings.SITE_URL,
        # primary = 主库（MySQL）；fallback = 主库不可用，本地 SQLite 接管
        "dbMode": db_failover.mode_label(),
        # 认证相关：前端据此决定要不要显示验证码、找回密码走哪条路
        "mailReady": mail_ready,
        # 开了邮件服务但参数没填全：降级不校验邮箱，但要让用户知道原因
        "mailEnabled": mail_enabled,
        "mailMisconfigured": mail_enabled and not mail_ready,
        # 注册是否强制邮箱验证码（= 邮件服务真的能发信）
        "emailCodeRequired": mail_ready,
        "codeResendSeconds": mail_config.resend_seconds(mail_cfg),
        # 通行密钥依赖服务端装了 webauthn；HTTP 页面另外由前端 isSecureContext 拦
        "passkeyReady": passkey_service.available(),
        # 第三方登录：只回「哪些按钮该显示」，Client ID / Secret 绝不出服务端
        "oauth": oauth_config.ready_providers(),
        "contactEmail": settings_store.get_value(db, "contact_email"),
        "contactQq": settings_store.get_value(db, "contact_qq"),
        # 管理员开启后，前端登录时自动查一次新版本（只提示）
        "autoUpdateCheck": settings_store.get_flag(db, "auto_update_check"),
        # 用户自助申请扩容入口是否开放
        "quotaRequestEnabled": settings_store.get_flag(db, "quota_request_enabled"),
        "preview": {
            "chromecast": settings.PREVIEW_CHROMECAST,
            "vastTag": settings.PREVIEW_VAST_TAG,
        },
    }


@router.get("/auth/captcha")
def get_captcha(request: Request, db: Session = Depends(get_db)) -> dict:
    """签发一张图形验证码，或返回当前外部人机验证服务商的公开配置。"""
    public = hv.public_config(db)
    if public.get("provider") != "builtin":
        # 外部服务商（reCAPTCHA / Turnstile）由前端加载脚本并生成 token，不在服务端建图
        return {
            "provider": public["provider"],
            "siteKey": public.get("siteKey", ""),
            "captchaId": "",
            "image": "",
            "expiresIn": 0,
        }
    try:
        cid, svg = cap.issue(client_ip(request))
    except cap.TooManyRequests:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS, "验证码获取过于频繁，请稍后再试"
        ) from None
    encoded = base64.b64encode(svg.encode("utf-8")).decode("ascii")
    return {
        "provider": "builtin",
        "captchaId": cid,
        "image": f"data:image/svg+xml;base64,{encoded}",
        "expiresIn": cap.CODE_TTL_SECONDS,
    }


@router.get("/auth/check-username")
def check_username(
    username: str = Query(min_length=1, max_length=32), db: Session = Depends(get_db)
) -> dict:
    """注册时实时查重。只回答「能不能用」，不返回任何账号信息。"""
    name = username.strip()
    problem = username_problem(name)
    if problem:
        return {"available": False, "reason": problem}
    taken = db.scalar(select(User.id).where(func.lower(User.username) == name.lower()))
    if taken:
        return {"available": False, "reason": "该用户名已被占用"}
    return {"available": True, "reason": ""}


@router.post("/auth/register", status_code=status.HTTP_201_CREATED)
def register(
    payload: RegisterIn, request: Request, response: Response, db: Session = Depends(get_db)
) -> dict:
    check_origin(request)
    if not settings_store.get_flag(db, "allow_register"):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "站点已关闭注册")
    # 勾选是注册的前置条件：不经过前端、直接调接口也要挡住
    if not payload.agree:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, "请先阅读并同意《用户协议》和《隐私政策》"
        )

    # 先查格式，再验验证码：格式错误不该白烧一张验证码
    username = payload.username.strip()
    problem = (
        username_problem(username)
        or password_problem(payload.password)
        or email_problem(payload.email or "")
    )
    if problem:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, problem)

    passed, reason = hv.verify_request(db, request, payload, "register")
    if not passed:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, reason)

    exists = db.scalar(select(User).where(func.lower(User.username) == username.lower()))
    if exists:
        raise HTTPException(status.HTTP_409_CONFLICT, "该用户名已被占用")

    email = normalize_email(payload.email or "") or None
    if email:
        if db.scalar(select(User.id).where(func.lower(User.email) == email)):
            raise HTTPException(status.HTTP_409_CONFLICT, "该邮箱已被其它账号绑定")

    # 邮件服务真能发信时才强制邮箱验证；未配置就沿用「邮箱可选」的老流程
    mail_ready = mail_config.ready()
    if mail_ready:
        if not email:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "请填写邮箱并完成邮箱验证")
        if not payload.email_code.strip():
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "请填写邮箱验证码")
        # 邮箱码放在最后验：它是「一次一用 + 有冷却」的，前面任何一步失败都不该白烧
        passed, why = email_code.verify(
            "register", email, payload.email_code, requester=client_ip(request)
        )
        if not passed:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, why)

    is_first = db.scalar(select(func.count()).select_from(User)) == 0
    user = User(
        username=username,
        password_hash=hash_password(payload.password),
        email=email,
        # 只有「邮件服务就绪 + 真的验过码」才算已验证
        email_verified=bool(mail_ready and email),
        dav_ha1=da.ha1(username, payload.password),
        # 普通用户与后台管理员彻底分离：注册不再自动授予后台/超管身份
        role=0,
        is_super=False,
        quota_bytes=settings_store.get_int(db, "default_quota_bytes") or settings.default_quota_bytes,
        token_version=1,
        created_at=utcnow(),
        last_login_at=utcnow(),
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    # 新用户登录后自动弹一次新手教程（老库补列后是 NULL = 老用户，不弹）
    setting_row = ensure_settings(db, user.id)
    setting_row.tutorial_done = False
    db.commit()
    log_action(db, "register", user.id, {"firstUser": is_first}, request)
    db.commit()

    _set_session(db, response, user, request)
    return {"user": user_payload(db, user), "firstAdmin": False}


def _finish_login(db: Session, user: User, request: Request, method: str) -> None:
    user.last_login_at = utcnow()
    log_action(db, "login", user.id, {"method": method}, request)
    db.commit()


@router.post("/auth/login")
def login(
    payload: LoginIn, request: Request, response: Response, db: Session = Depends(get_db)
):
    check_origin(request)
    account = payload.username.strip()
    ident = account.lower()
    user = db.scalar(
        select(User).where(
            or_(func.lower(User.username) == ident, func.lower(User.email) == ident)
        )
    )
    # 限流按账号 ID 分桶：同一个账号用用户名或邮箱登录共享一份失败计数，
    # 以前按提交的原始字符串分桶，两种写法各算一套，尝试次数实际翻倍。
    key = _login_rate_key(request, user, ident)
    _guard_rate(key)

    failures = _recent_failures(key)
    need_captcha = failures >= CAPTCHA_AFTER_FAILURES
    if need_captcha:
        passed, reason = hv.verify_request(db, request, payload, "login")
        if not passed:
            # 验证码错不算密码失败，但照样要换一张新的
            return _auth_error(reason, True, failures)

    if user is None or not verify_password(payload.password, user.password_hash):
        _record_failure(key)
        count = _recent_failures(key)
        log_action(db, "login_failed", user.id if user else None, {"account": account}, request)
        db.commit()
        return _auth_error(_FAIL_MESSAGE, count >= CAPTCHA_AFTER_FAILURES, count)

    _clear_failures(key)
    blocked = _check_login_allowed(db, user, request, "password")
    if blocked is not None:
        return blocked
    if not user.dav_ha1:
        # 网页登录拿得到明文，正好给老账号补上 WebDAV Digest 需要的 HA1
        user.dav_ha1 = da.ha1(user.username, payload.password)

    if user.two_factor_enabled:
        methods = twofa.login_methods(db, user)
        if not methods:
            # 开了两步验证却没有可用因子（邮件服务挂了 / 邮箱没验证 / 没通行密钥）：
            # 以前直接放行并记一条高危日志，等于运维一改配置就把 2FA 静默关掉。
            # 现在 fail closed，让用户找管理员恢复一种因子。
            log_action(
                db, "login_2fa_blocked", user.id, {"reason": "no_factor_available"}, request
            )
            db.commit()
            raise HTTPException(
                status.HTTP_403_FORBIDDEN,
                "该账号开启了两步验证，但当前没有可用的验证方式；请联系站点管理员",
            )
        # 密码已通过但还不发会话：只给一张 10 分钟的待验证票据
        ticket = sign_pending(user.id, user.token_version)
        log_action(
            db, "login_2fa_required", user.id, {"account": account, "methods": methods}, request
        )
        db.commit()
        return {
            "twoFactor": {"required": True, "ticket": ticket, "methods": methods},
            "username": user.username,
        }

    _finish_login(db, user, request, "password")
    _set_session(db, response, user, request)
    return {"user": user_payload(db, user)}


# --------------------------------------------------------------------------- #
# 邮箱验证码（接口已就绪，邮件服务未接入时返回 503）
# --------------------------------------------------------------------------- #
def _mask_email(email: str) -> str:
    name, _, domain = email.partition("@")
    if not domain:
        return "***"
    head = name[:2] if len(name) > 2 else name[:1]
    return f"{head}***@{domain}"


def _issue_code(
    db: Session, scene: str, target: str, device: str, request: Request, user_id: int | None = None
) -> dict:
    """发码统一出口：把限流原因与「还剩几秒」一起交给前端。

    ``retryAfter`` 走结构化 detail（前端 `err.payload.detail.retryAfter` 取），
    同时塞进 `Retry-After` 头，非前端调用方也能按标准读。
    """
    try:
        retry_after = email_code.issue(scene, target, device or client_ip(request), client_ip(request))
    except email_code.SendError as exc:
        raise HTTPException(
            exc.status,
            {"message": exc.message, "retryAfter": exc.retry_after, "scene": scene},
            headers={"Retry-After": str(exc.retry_after)} if exc.retry_after else None,
        ) from None

    log_action(db, "email_code_send", user_id, {"scene": scene}, request)
    db.commit()
    return {"sent": True, "retryAfter": retry_after}


@router.post("/auth/email/code")
def send_email_code(
    payload: EmailCodeIn, request: Request, db: Session = Depends(get_db)
) -> dict:
    """发送邮箱验证码（匿名场景：注册、找回密码）。

    限流全部在服务端：同目标按后台配置的间隔（默认 60 秒）重发、同设备发满 10 次
    冷却 1 小时、新码覆盖旧码。邮件服务没配好之前直接 503，不消耗任何配额。
    """
    check_origin(request)
    if not mail_config.ready():
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "邮件服务尚未配置，暂时无法发送验证码"
        )

    target = payload.target.strip()
    problem = email_problem(target)
    if problem:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, problem)
    target = normalize_email(target)

    if payload.scene == "register":
        if db.scalar(select(User.id).where(func.lower(User.email) == target)):
            raise HTTPException(status.HTTP_409_CONFLICT, "该邮箱已被其它账号绑定")

    return _issue_code(db, payload.scene, target, payload.device, request)


@router.post("/me/email/code")
def send_me_email_code(
    payload: MeEmailCodeIn,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    """登录态发码：绑定邮箱 / 改密码 / 开关两步验证 / 注销账号。

    除 ``bind`` 外一律发到**当前账号已绑定并验证过的邮箱**，不接受前端指定收件人。
    ``delete`` 与 ``bind`` 一样要先用密码证明是本人，免得拿着一个登录会话就能往
    别人邮箱里灌验证码。
    """
    check_origin(request)
    if not mail_config.ready():
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "邮件服务尚未配置，暂时无法发送验证码"
        )

    if payload.scene == "bind":
        # 绑邮箱属于敏感操作：先证明知道账户密码，再往新邮箱发码
        if not verify_password(payload.password, user.password_hash):
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "账户密码不正确")
        target = payload.target.strip()
        problem = email_problem(target)
        if problem:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, problem)
        target = normalize_email(target)
        other = db.scalar(
            select(User.id).where(func.lower(User.email) == target, User.id != user.id)
        )
        if other:
            raise HTTPException(status.HTTP_409_CONFLICT, "该邮箱已被其它账号绑定")
    else:
        if payload.scene == "delete" and not verify_password(payload.password, user.password_hash):
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "账户密码不正确")
        if not (user.email and user.email_verified):
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST, "请先绑定并验证邮箱，或改用其它验证方式"
            )
        target = normalize_email(user.email)

    return _issue_code(db, payload.scene, target, payload.device, request, user.id)


@router.post("/auth/email/verify")
def verify_email_code(payload: EmailVerifyIn, request: Request) -> dict:
    """核验邮箱验证码。通过即销毁，前端无法伪造。"""
    check_origin(request)
    passed, reason = email_code.verify(
        payload.scene, payload.target, payload.code, requester=client_ip(request)
    )
    if not passed:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, reason)
    return {"ok": True}


# --------------------------------------------------------------------------- #
# 两步验证：登录第二步（邮件 / 通行密钥）
# --------------------------------------------------------------------------- #
_2FA_MAX_TRIES = 5
_2FA_PREFIX = "auth:2fa:"
_2FA_USED_PREFIX = _2FA_PREFIX + "used:"
_2FA_TRIES_PREFIX = _2FA_PREFIX + "tries:"


def _2fa_used_name(nonce: str) -> str:
    return f"{_2FA_USED_PREFIX}{nonce}"


def _2fa_tries_name(nonce: str) -> str:
    return f"{_2FA_TRIES_PREFIX}{nonce}"


def _purge_2fa(now: float) -> None:
    """共享状态按 TTL 自动过期，保留旧入口供测试/兼容调用。"""
    return None


def reset_auth_state() -> None:
    """清空登录限流与 2FA 状态（测试/运维用）。"""
    shared_state.clear_prefix(_FAIL_PREFIX)
    shared_state.clear_prefix(_2FA_PREFIX)


def _pending_user(payload_ticket: str, db: Session) -> tuple[User, str]:
    """把待验证票据换成用户；票据本身不能当会话用。"""
    uid = pending_uid(payload_ticket)
    if not uid:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "验证已过期，请重新登录")
    user = db.get(User, uid)
    if user is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "验证已过期，请重新登录")
    nonce = verify_pending(payload_ticket, user.id, user.token_version)
    if nonce is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "验证已过期，请重新登录")
    if shared_state.get_json(_2fa_used_name(nonce)):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "验证已过期，请重新登录")
    if shared_state.get_int(_2fa_tries_name(nonce)) >= _2FA_MAX_TRIES:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            {"code": "2fa_locked", "message": "验证失败次数过多，请重新登录"},
        )
    return user, nonce


def _burn_nonce(nonce: str) -> None:
    shared_state.set_json(_2fa_used_name(nonce), {"at": time.time()}, 900)
    shared_state.delete(_2fa_tries_name(nonce))


def _fail_nonce(nonce: str) -> int:
    """记一次失败，返回还剩几次。"""
    with shared_state.distributed_lock(
        _2FA_PREFIX + "lock:" + nonce, ttl=10, timeout=5
    ):
        count = shared_state.incr(_2fa_tries_name(nonce), ttl=900)
    return max(_2FA_MAX_TRIES - int(count), 0)


@router.post("/auth/2fa/email")
def two_factor_send_email(
    payload: TwoFactorTicketIn, request: Request, db: Session = Depends(get_db)
) -> dict:
    """给当前待验证账号的邮箱发登录验证码。"""
    check_origin(request)
    user, _nonce = _pending_user(payload.ticket, db)
    if not twofa.email_bound(user):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "该账号未启用邮箱验证")
    result = _issue_code(db, "login", normalize_email(user.email), "", request, user.id)
    result["maskedEmail"] = _mask_email(user.email)
    return result


@router.post("/auth/2fa/email/verify")
def two_factor_verify_email(
    payload: TwoFactorEmailVerifyIn,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
) -> dict:
    """校验登录验证码，通过才真正建立会话。"""
    check_origin(request)
    user, nonce = _pending_user(payload.ticket, db)
    if not twofa.email_bound(user):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "该账号未启用邮箱验证")

    passed, reason = email_code.verify("login", normalize_email(user.email), payload.code)
    if not passed:
        left = _fail_nonce(nonce)
        log_action(db, "login_2fa_failed", user.id, {"method": "email", "reason": reason}, request)
        db.commit()
        if left <= 0:
            _burn_nonce(nonce)
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                {"code": "2fa_locked", "message": "验证失败次数过多，请重新登录"},
            )
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"{reason}（还可尝试 {left} 次）")

    _burn_nonce(nonce)
    _finish_login(db, user, request, "2fa_email")
    _set_session(db, response, user, request)
    return {"user": user_payload(db, user)}


@router.post("/auth/2fa/passkey/options")
def two_factor_passkey_options(
    payload: TwoFactorTicketIn, request: Request, db: Session = Depends(get_db)
) -> dict:
    """登录第二步：给出通行密钥断言的 challenge。"""
    check_origin(request)
    rp_id, origin = _passkey_handshake(request)

    user, _nonce = _pending_user(payload.ticket, db)
    ids = list(
        db.scalars(select(Passkey.credential_id).where(Passkey.user_id == user.id)).all()
    )
    if not ids:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "该账号没有可用的通行密钥")

    challenge = secrets.token_bytes(32)
    nonce = webauthn_chal.put("auth", user.id, challenge)
    options = passkey_service.authentication_options(rp_id, ids, challenge)
    return {"options": options, "nonce": nonce}


@router.post("/auth/2fa/passkey/verify")
def two_factor_passkey_verify(
    payload: PasskeyAssertIn,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
) -> dict:
    """校验通行密钥断言，通过才建立会话。"""
    check_origin(request)
    rp_id, origin = _passkey_handshake(request)

    user, ticket_nonce = _pending_user(payload.ticket, db)
    challenge = webauthn_chal.pop("auth", user.id, payload.nonce)
    if challenge is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "验证已过期，请重新登录")

    credential_id = str((payload.credential or {}).get("id") or "")
    row = db.scalar(
        select(Passkey).where(
            Passkey.credential_id == credential_id, Passkey.user_id == user.id
        )
    )
    if row is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "这个通行密钥不属于当前账号")

    try:
        result = passkey_service.verify_authentication(
            rp_id, origin, challenge, payload.credential, row.public_key, row.sign_count
        )
    except HTTPException:
        raise
    except Exception:
        left = _fail_nonce(ticket_nonce)
        log_action(db, "login_2fa_failed", user.id, {"method": "passkey", "left": left}, request)
        db.commit()
        if left <= 0:
            _burn_nonce(ticket_nonce)
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                {"code": "2fa_locked", "message": "验证失败次数过多，请重新登录"},
            ) from None
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, f"通行密钥验证失败，还可尝试 {left} 次"
        ) from None

    if result["clone"]:
        # 计数回退通常意味着同一个密钥被复制到了别处：宁可拒绝并留高危日志
        _burn_nonce(ticket_nonce)
        log_action(db, "passkey_clone_warn", user.id, {"passkeyId": row.id}, request)
        db.commit()
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "这个通行密钥的计数异常，请改用其它方式登录")

    row.sign_count = result["sign_count"]
    row.last_used_at = utcnow()
    log_action(db, "passkey_used", user.id, {"passkeyId": row.id}, request)
    _burn_nonce(ticket_nonce)
    _finish_login(db, user, request, "2fa_passkey")
    _set_session(db, response, user, request)
    return {"user": user_payload(db, user)}


# --------------------------------------------------------------------------- #
# 免密通行密钥登录：不输密码，直接弹系统认证器
# --------------------------------------------------------------------------- #
def _find_account(db: Session, account: str) -> User | None:
    ident = (account or "").strip().lower()
    if not ident:
        return None
    return db.scalar(
        select(User).where(
            or_(func.lower(User.username) == ident, func.lower(User.email) == ident)
        )
    )


def _passkey_handshake(request: Request) -> tuple[str, str]:
    """通行密钥相关接口的共同握手：校验依赖、推 rpId/origin、安全上下文。"""
    passkey_service.require()
    rp_id, origin = passkey_service.rp_and_origin(request)
    passkey_service.ensure_secure(rp_id, origin)
    return rp_id, origin


@router.post("/auth/passkey/options")
def passkey_login_options(
    payload: PasskeyLoginOptionsIn, request: Request, db: Session = Depends(get_db)
) -> dict:
    """下发免密登录的断言 challenge。

    不向未认证请求泄露「账号是否存在 / 有哪些凭据 ID」：一律不传 allowCredentials，
    交给设备上的可发现凭据自己挑；填写的账号留到 verify 验签通过后再核对归属。
    """
    check_origin(request)
    rp_id, origin = _passkey_handshake(request)

    challenge = secrets.token_bytes(32)
    nonce = webauthn_chal.put_key("login", challenge)
    # 免密登录把通行密钥当唯一凭证：必须要求用户验证（PIN/生物识别），
    # 否则一把没有 PIN 的安全密钥被捡到就能直接登录。
    options = passkey_service.authentication_options(rp_id, [], challenge, require_uv=True)
    return {"options": options, "nonce": nonce, "usernameBased": bool(payload.username.strip())}


@router.post("/auth/passkey/verify")
def passkey_login_verify(
    payload: PasskeyLoginVerifyIn,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
):
    """校验断言并建立会话；不需要密码，也不走两步验证的待定票据。"""
    check_origin(request)
    rp_id, origin = _passkey_handshake(request)

    key = _rate_key(request, f"passkey:{payload.username}")
    _guard_rate(key)

    challenge = webauthn_chal.pop_key("login", payload.nonce)
    if challenge is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "验证已过期，请重新发起登录")

    credential_id = str((payload.credential or {}).get("id") or "")
    row = db.scalar(select(Passkey).where(Passkey.credential_id == credential_id))
    if row is None:
        _record_failure(key)
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "这个通行密钥不存在")

    account = payload.username.strip()
    if account:
        requested = _find_account(db, account)
        if requested is None or requested.id != row.user_id:
            _record_failure(key)
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "这个通行密钥不属于该账号")

    user = db.get(User, row.user_id)
    if user is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "账号不存在")

    try:
        result = passkey_service.verify_authentication(
            rp_id,
            origin,
            challenge,
            payload.credential,
            row.public_key,
            row.sign_count,
            require_uv=True,
        )
    except HTTPException:
        raise
    except Exception:
        _record_failure(key)
        log_action(
            db,
            "login_failed",
            user.id,
            {"account": user.username, "method": "passkey"},
            request,
        )
        db.commit()
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, "通行密钥验证失败，请重试"
        ) from None

    if result["clone"]:
        log_action(db, "passkey_clone_warn", user.id, {"passkeyId": row.id}, request)
        db.commit()
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, "这个通行密钥的计数异常，请改用密码登录"
        )

    _clear_failures(key)
    row.sign_count = result["sign_count"]
    row.last_used_at = utcnow()
    # 封禁 / 后台端口限制必须在验签成功（证明确实持有密钥）之后才判断：
    # 否则随便伪造一个断言就能按用户名触发封禁响应，拿到带签名的申诉票据。
    blocked = _check_login_allowed(db, user, request, "passkey")
    if blocked is not None:
        return blocked
    # 通行密钥登录不能绕过两步验证：密钥只是「一把钥匙」，2FA 开着就必须再走
    # 一步。这里只给邮箱因子——刚用过的这张通行密钥再验一次不算第二因子。
    if user.two_factor_enabled:
        if not twofa.email_factor_ready(user):
            log_action(
                db,
                "login_2fa_blocked",
                user.id,
                {"reason": "passkey_only_factor", "method": "passkey"},
                request,
            )
            db.commit()
            raise HTTPException(
                status.HTTP_403_FORBIDDEN,
                "该账号开启了两步验证，请改用「密码 + 通行密钥」登录",
            )
        ticket = sign_pending(user.id, user.token_version)
        log_action(
            db,
            "login_2fa_required",
            user.id,
            {"account": user.username, "methods": ["email"], "method": "passkey"},
            request,
        )
        db.commit()
        return {
            "twoFactor": {
                "required": True,
                "ticket": ticket,
                "methods": ["email"],
            },
            "username": user.username,
        }

    log_action(
        db,
        "passkey_login",
        user.id,
        {"passkeyId": row.id, "twoFactor": False},
        request,
    )
    _finish_login(db, user, request, "passkey")
    _set_session(db, response, user, request)
    return {"user": user_payload(db, user)}


@router.put("/me/2fa")
def update_two_factor(
    payload: TwoFactorIn,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    """开关两步验证。

    开启 / 关闭都要：密码 + 邮箱验证码（没有邮箱因子时用图形验证码兜底）。
    有邮箱就必须走邮箱码，不能因为没填码就退到图形验证码——那不是第二个因子。
    """
    check_origin(request)
    if not verify_password(payload.password, user.password_hash):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "账户密码不正确")

    email_bound = twofa.email_bound(user)
    if payload.enabled and not email_bound and not twofa.passkey_count(db, user.id):
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, "请先绑定并验证邮箱，或添加一个通行密钥"
        )

    if email_bound:
        if not payload.email_code.strip():
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "请填写邮箱验证码")
        passed, reason = email_code.verify(
            "twofactor", normalize_email(user.email), payload.email_code
        )
        if not passed:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, reason)
        via = "email"
    else:
        # 没有邮箱因子：用图形验证码兜底（证明是活人在操作，不是纯脚本）
        passed, reason = hv.verify_request(db, request, payload, "twofactor")
        if not passed:
            return JSONResponse(
                status_code=status.HTTP_400_BAD_REQUEST,
                content={"detail": reason, "needCaptcha": True},
            )
        via = "captcha"

    user.two_factor_enabled = bool(payload.enabled)
    log_action(
        db,
        "twofactor_enable" if payload.enabled else "twofactor_disable",
        user.id,
        {"via": via},
        request,
    )
    db.commit()
    return {
        "twoFactorEnabled": bool(user.two_factor_enabled),
        "user": user_payload(db, user),
    }


# --------------------------------------------------------------------------- #
# 忘记密码：用户名 + 绑定邮箱（邮箱链接流程预留）
# --------------------------------------------------------------------------- #
def _contact(db: Session) -> dict:
    return {
        "contactEmail": settings_store.get_value(db, "contact_email"),
        "contactQq": settings_store.get_value(db, "contact_qq"),
    }


@router.post("/auth/forgot/start")
def forgot_start(
    payload: ForgotStartIn, request: Request, db: Session = Depends(get_db)
) -> dict:
    """看这个账号能不能走自助重置（用户名或邮箱都可以填）。

    统一返回 mode="username"：下一步都要再填一次绑定的邮箱并收验证码，
    没有已实现的「邮件重置链接」流程，不再给出会断掉的邮箱链接提示。
    """
    check_origin(request)
    account = payload.account.strip()
    base = {"mailReady": mail_config.ready(), **_contact(db)}

    if "@" in account:
        user = db.scalar(
            select(User).where(func.lower(User.email) == normalize_email(account))
        )
    else:
        user = db.scalar(
            select(User).where(func.lower(User.username) == account.lower())
        )
    if user is None:
        return {"mode": "username", "found": False, "hasEmail": False, **base}
    return {
        "mode": "username",
        "found": True,
        "hasEmail": bool(user.email),
        "maskedEmail": _mask_email(user.email) if user.email else "",
        **base,
    }


@router.post("/auth/forgot/email")
def forgot_by_email(
    payload: ForgotCheckIn, request: Request, db: Session = Depends(get_db)
) -> dict:
    """用用户名或绑定的邮箱重置密码：邮箱对上还不够，必须收到验证码。

    只凭「用户名 + 邮箱」就发重置令牌等于把邮箱当密码用：邮箱不是秘密，
    知道它的人可以直接接管账号。现在第一次请求只发码，第二次带码才签令牌。
    邮箱没验证过的账号不允许自助重置，联系管理员处理。
    """
    check_origin(request)
    key = _rate_key(request, payload.account)
    _guard_rate(key)

    ident = payload.account.strip().lower()
    user = db.scalar(
        select(User).where(
            or_(func.lower(User.username) == ident, func.lower(User.email) == ident)
        )
    )
    if user is None or not user.email:
        _record_failure(key)
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "该账号不存在或还没有绑定邮箱")
    if normalize_email(payload.email) != normalize_email(user.email):
        _record_failure(key)
        log_action(db, "password_reset_failed", user.id, None, request)
        db.commit()
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "邮箱与绑定的邮箱不一致")
    if not user.email_verified:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "该账号的邮箱还没有验证，无法自助重置；请联系站点管理员核验身份",
        )
    if not mail_config.ready():
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "邮件服务未开通，暂时无法自助重置；请联系站点管理员",
        )

    target = normalize_email(user.email)
    if not payload.code:
        sent = _issue_code(db, "reset", target, client_ip(request), request, user.id)
        log_action(db, "password_reset_code", user.id, None, request)
        db.commit()
        return {
            "needsCode": True,
            "maskedEmail": _mask_email(user.email),
            "retryAfter": sent.get("retryAfter", 0),
            "expiresIn": 900,
        }

    passed, reason = email_code.verify(
        "reset", target, payload.code, requester=client_ip(request)
    )
    if not passed:
        _record_failure(key)
        raise HTTPException(status.HTTP_400_BAD_REQUEST, reason)

    token = sign_reset(user.id, user.password_hash)
    log_action(db, "password_reset_ticket", user.id, None, request)
    db.commit()
    return {"token": token, "expiresIn": 900}


def _link_base(db: Session, request: Request) -> str:
    """邮件里重置链接的站点基座：优先显式配置，不能拿任意 Host 头拼链接。

    没配 SITE_URL / 后台公开地址时，只信任 localhost 与裸 IP（本机/局域网开发）；
    域名部署必须先在配置里写明公开地址，否则一次伪造 Host 就能让受害者收到
    指向攻击者域名的有效重置 token 链接。
    """
    explicit = seo.explicit_base(db)
    if explicit:
        return explicit
    raw_host = (request.headers.get("host") or "").strip()
    if not raw_host:
        # ASGI 测试或没有 Host 头时退回配置里的公开地址（默认 localhost:PORT）
        return settings.public_base.rstrip("/")
    hostname = raw_host
    if hostname.startswith("["):
        hostname = hostname.split("]", 1)[0].lstrip("[")
    else:
        hostname = hostname.rsplit(":", 1)[0]
    if hostname.lower() in {"localhost", "127.0.0.1", "::1"}:
        return str(request.base_url).rstrip("/")
    try:
        ipaddress.ip_address(hostname)
    except ValueError:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "站点还没有配置公开地址（SITE_URL 或后台「公开地址」），暂时无法生成重置链接，请联系管理员",
        ) from None
    return str(request.base_url).rstrip("/")


@router.post("/auth/forgot/link")
def forgot_by_link(
    payload: ForgotCheckIn, request: Request, db: Session = Depends(get_db)
) -> dict:
    """往绑定且已验证的邮箱发一封一次性重置链接（15 分钟有效，改密即失效）。

    与验证码流程共用「账号 + 邮箱必须匹配」校验，但邮件正文直接带 token：
    用户点邮件里的链接进入 #/reset?token=... 设置新密码即可，不用再手工抄验证码。
    同一账号 60 秒内最多发一封，防邮件轰炸。
    """
    check_origin(request)
    ident = payload.account.strip().lower()
    user = db.scalar(
        select(User).where(
            or_(func.lower(User.username) == ident, func.lower(User.email) == ident)
        )
    )
    if user is None or not user.email:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "该账号不存在或还没有绑定邮箱")
    if normalize_email(payload.email) != normalize_email(user.email):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "邮箱与绑定的邮箱不一致")
    if not user.email_verified:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "该账号的邮箱还没有验证，无法自助重置；请联系站点管理员核验身份",
        )
    if not mail_config.ready():
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "邮件服务未开通，暂时无法自助重置；请联系站点管理员",
        )

    target = normalize_email(user.email)
    rail = f"auth:resetlink:{hashlib.sha256(target.encode('utf-8', 'replace')).hexdigest()[:32]}"
    with shared_state.distributed_lock("auth:resetlink:lock", ttl=10, timeout=5):
        if shared_state.incr(rail, ttl=60) > 1:
            raise HTTPException(
                status.HTTP_429_TOO_MANY_REQUESTS,
                "重置链接发送太频繁，请 1 分钟后再试",
                headers={"Retry-After": "60"},
            )

    token = sign_reset(user.id, user.password_hash, ttl=900)
    base = _link_base(db, request)
    link = f"{base}/#reset?token={quote(token, safe='')}"
    safe_link = html_lib.escape(link, quote=True)
    site = html_lib.escape(settings.APP_NAME)
    subject = f"【{settings.APP_NAME}】重置密码"
    text = (
        f"你正在重置 {settings.APP_NAME} 账号 {user.username} 的密码。\n"
        f"打开下面链接设置新密码（15 分钟内有效，只能用一次）：\n{link}\n\n"
        "如果这不是你本人操作，忽略这封邮件即可，密码不会被修改。"
    )
    html_body = f"""<!doctype html>
<html><body style="margin:0;padding:24px;background:#f6f7fb;font-family:-apple-system,'Segoe UI',Roboto,Arial,'PingFang SC','Microsoft YaHei',sans-serif;">
  <div style="max-width:600px;margin:0 auto;background:#fff;border-radius:16px;padding:32px 28px;color:#1f2430;">
    <div style="font-size:15px;font-weight:600;color:#ff7aa8;margin-bottom:18px;">{site}</div>
    <div style="font-size:16px;line-height:1.7;">你正在重置账号 <strong>{html_lib.escape(user.username)}</strong> 的密码。</div>
    <div style="margin:22px 0;text-align:center;">
      <a href="{safe_link}" style="display:inline-block;padding:12px 26px;border-radius:10px;background:#ff7aa8;color:#fff;text-decoration:none;font-weight:600;">设置新密码</a>
    </div>
    <div style="font-size:13px;line-height:1.8;color:#6b7280;">
      链接 15 分钟内有效、只能使用一次；修改密码后旧链接立即失效。<br>
      打不开按钮时，把下面地址复制到浏览器：<br>
      <span style="word-break:break-all;color:#5b6475;">{safe_link}</span><br>
      如果这不是你本人操作，忽略这封邮件即可，密码不会被修改。
    </div>
  </div>
</body></html>"""
    try:
        mail_service.send(target, subject, html_body, text)
    except mail_service.MailError as exc:
        raise HTTPException(
            status.HTTP_502_BAD_GATEWAY, f"重置链接邮件发送失败：{exc.message}"
        ) from None
    log_action(db, "password_reset_link", user.id, None, request)
    db.commit()
    return {
        "sent": True,
        "maskedEmail": _mask_email(user.email),
        "expiresIn": 900,
        "retryAfter": 60,
    }


@router.post("/auth/reset")
def reset_password(
    payload: ResetPasswordIn, request: Request, db: Session = Depends(get_db)
) -> dict:
    """凭令牌重置密码。令牌一次性，改完密码立刻失效。"""
    check_origin(request)
    problem = password_problem(payload.password)
    if problem:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, problem)

    # 先按 uid 取人，再用当前 password_hash 验签 —— 密码一变签名就对不上
    try:
        uid = int(payload.token.split(".")[0])
    except (ValueError, IndexError):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "重置链接无效或已过期") from None
    user = db.get(User, uid)
    if user is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "重置链接无效或已过期")
    old_hash = user.password_hash
    if verify_reset(payload.token, old_hash) is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "重置链接无效或已过期")

    # 并发保护：用旧 password_hash 做条件 UPDATE，两个并发请求只有一个能改成功；
    # 另一个 rowcount=0，按「令牌已失效」处理，后写不能覆盖前写。
    new_hash = hash_password(payload.password)
    try:
        result = db.execute(
            update(User)
            .where(User.id == uid, User.password_hash == old_hash)
            .values(
                password_hash=new_hash,
                dav_ha1=da.ha1(user.username, payload.password),
                # 重置密码也是「设置了密码」：不置回 True，password_set=0 的账号会在重置之后
                # 仍然能调 POST /api/me/password/init 免旧密码/免验证码/免邮箱码改密码。
                password_set=True,
                token_version=User.token_version + 1,  # 旧会话全部失效
            )
        )
    except OperationalError:
        # SQLite WAL 下并发重置可能撞 BUSY_SNAPSHOT / MySQL 死锁：按「令牌已失效」处理
        db.rollback()
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, "重置链接无效或已过期"
        ) from None
    if not result.rowcount:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "重置链接无效或已过期")
    session_service.revoke_all(db, uid)
    log_action(db, "password_reset", uid, None, request)
    db.commit()
    return {"ok": True, "username": user.username}


@router.post("/auth/logout")
def logout(
    request: Request, response: Response, user: User = Depends(get_current_user), db: Session = Depends(get_db)
) -> dict:
    check_origin(request)
    sid = _current_sid(request)
    if sid:
        session_service.revoke_sid(db, user.id, sid)
    log_action(db, "logout", user.id, None, request)
    db.commit()
    response.delete_cookie(settings.COOKIE_NAME, path="/")
    return {"ok": True}


# --------------------------------------------------------------------------- #
# 登录设备管理：列表 / 下线单个 / 下线其它
# --------------------------------------------------------------------------- #
@router.get("/me/sessions")
def list_sessions(
    request: Request, db: Session = Depends(get_db), user: User = Depends(get_current_user)
) -> dict:
    return session_service.list_payload(db, user, _current_sid(request))


@router.delete("/me/sessions/{sid}")
def revoke_session(
    sid: str,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict:
    check_origin(request)
    session_service.revoke_one(db, user, sid, _current_sid(request))
    log_action(db, "session_revoke", user.id, {"sid": sid[:8]}, request)
    db.commit()
    return {"ok": True}


@router.post("/me/sessions/revoke-others")
def revoke_other_sessions(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict:
    check_origin(request)
    count = session_service.revoke_others(db, user, _current_sid(request))
    if count:
        log_action(db, "session_revoke", user.id, {"others": count}, request)
    db.commit()
    return {"ok": True, "revoked": count}


@router.post("/me/delete")
def delete_me(
    payload: AccountDeleteIn,
    request: Request,
    response: Response,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    """注销当前账号：验证通过后删除全部数据，并清掉登录态。

    验证方式是「密码 + 发送到绑定邮箱的验证码」。邮箱是本人在别处也拿得到的凭据，
    能证明操作者不是拿着一个已登录会话的旁人；没绑定 / 没验证过邮箱、或站点压根
    没配邮件服务时，退回只验密码（否则这条路就被彻底堵死了）。
    """
    check_origin(request)

    if not verify_password(payload.password, user.password_hash):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "密码不正确")

    # 管理员账号不能把站点删成「没人管」的状态
    if user.role == 1 and admin_service.admin_count(db) <= 1:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "至少需要保留一名管理员，请先转移管理员身份")
    if user.is_super and admin_service.super_count(db, exclude_id=user.id) <= 0:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, "这是最后一个超级管理员，请先把超级管理员交给别人"
        )

    # 邮箱验证码放在最后：它在成功核验时会作废，前面这些确定性检查先跑完再消耗
    if user.email and user.email_verified and mail_config.ready():
        code = (payload.email_code or "").strip()
        if not code:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "请输入邮箱验证码")
        passed, reason = email_code.verify("delete", normalize_email(user.email), code)
        if not passed:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, reason)

    name = user.username
    uid = user.id
    # 大账号（文件/分享/聊天消息多）同步删会长时间占着请求事务；改为立即锁定
    # 账号并撤销会话，把清理写成持久化后台任务，由 worker 异步执行（失败可重试）
    workload = job_queue.account_delete_workload(db, uid)
    threshold = int(getattr(settings, "ACCOUNT_DELETE_ASYNC_THRESHOLD", 2000) or 0)
    if threshold > 0 and workload >= threshold:
        user.banned = True
        user.ban_reason = "账号注销处理中"
        user.banned_at = utcnow()
        user.ban_until = None
        user.token_version = int(user.token_version or 1) + 1
        session_service.revoke_all(db, uid)
        job = job_queue.enqueue(db, "account_delete", {"user_id": uid, "username": name})
        log_action(
            db,
            "account_delete_queued",
            uid,
            {"jobId": job.id, "target": name, "workload": workload},
            request,
        )
        db.commit()
        response.delete_cookie(settings.COOKIE_NAME, path="/")
        response.delete_cookie(ban_service.BAN_COOKIE, path="/")
        return {
            "deleted": False,
            "queued": True,
            "jobId": job.id,
            "username": name,
            "workload": workload,
            "message": "账号数据较多，已转入后台清理；账号已锁定并退出登录",
        }

    result = account_service.purge_account(db, user)
    # 人已经删了，日志不再挂在 user_id 上（外连接取不到用户名），目标写进 detail
    log_action(db, "account_delete", None, {"id": uid, "target": name, **result}, request)
    db.commit()

    response.delete_cookie(settings.COOKIE_NAME, path="/")
    response.delete_cookie(ban_service.BAN_COOKIE, path="/")
    return {"deleted": True, "username": name, **result}


@router.post("/me/dav/activate")
def activate_dav(
    payload: PasswordOnlyIn,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    """为已登录的老账号补生成 WebDAV 的 Digest 凭据。

    只校验密码、存 HA1（MD5(user:realm:password)），不保存明文。
    """
    check_origin(request)
    if not verify_password(payload.password, user.password_hash):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "密码不正确")
    user.dav_ha1 = da.ha1(user.username, payload.password)
    log_action(db, "dav_activate", user.id, None, request)
    db.commit()
    return {"ok": True}


@router.get("/me")
def me(user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> dict:
    from .. import quota_service

    # 先把到期的限时奖励空间回收掉，页面/侧栏配额才是最新的
    quota_service.expire_due_grants(db, user.id)
    db.commit()
    return {"user": user_payload(db, user)}


@router.post("/auth/admin-handoff")
def admin_handoff(
    request: Request,
    response: Response,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    """站长（超级管理员）从普通云盘直接进入管理后台。

    仅当当前普通用户账号在 admin_accounts 里关联为启用的超级管理员时放行；
    普通管理员/普通用户的前台会话不会被提升。同主机直接下发后台 Cookie（跨端口
    共享），独立后台域名则用一次性交接令牌在后台域名换取会话。
    """
    check_origin(request)
    admin = db.scalar(
        select(AdminAccount).where(
            AdminAccount.legacy_user_id == user.id,
            AdminAccount.is_super.is_(True),
            AdminAccount.disabled.is_(False),
        )
    )
    if admin is None:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, "仅站长（超级管理员）可以从云盘进入管理后台"
        )
    handoff_token = secrets.token_urlsafe(24)
    shared_state.set_json(
        f"admin:handoff:{handoff_token}",
        {"adminId": admin.id, "userId": user.id},
        120,
    )
    admin.last_login_at = utcnow()
    row = admin_auth.start_admin_session(db, admin, request)
    admin_cookie = create_admin_token(admin.id, admin.token_version, sid=row.sid)
    admin_auth.set_admin_cookie(response, admin_cookie, request)
    log_action(db, "admin_auth_handoff", user.id, {"adminId": admin.id}, request)
    db.commit()
    entry = admin_entry.snapshot(db, can_edit=True)
    return {
        "token": handoff_token,
        "entry": entry,
        "adminEntryUrl": admin_entry.entry_url(db) or "",
        "entryPath": "" if entry.get("invalid") else entry.get("path") or "",
        "adminPort": settings.ADMIN_PORT if settings.admin_split else None,
        "driveUrl": seo.explicit_base(db) or None,
        "drivePort": settings.PORT if settings.admin_split else None,
    }


@router.patch("/me/email")
def update_email(
    payload: EmailBindIn,
    request: Request,
    response: Response,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    """绑定 / 换绑邮箱：必须重新输入账户密码；邮件服务就绪时还要新邮箱验证码。"""
    check_origin(request)
    # 邮箱是登录标识，也是找回密码的凭据：只有会话还不够，必须知道账户密码。
    # 邮件服务没配置时同样要求，否则一条被盗会话就能把邮箱换成攻击者的。
    if not payload.password or not verify_password(payload.password, user.password_hash):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "账户密码不正确")
    problem = email_problem(payload.email)
    if problem:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, problem)

    email = normalize_email(payload.email)
    other = db.scalar(
        select(User.id).where(func.lower(User.email) == email, User.id != user.id)
    )
    if other:
        raise HTTPException(status.HTTP_409_CONFLICT, "该邮箱已被其它账号绑定")

    mail_ready = mail_config.ready()
    if mail_ready:
        if not payload.code.strip():
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "请填写邮箱验证码")
        passed, reason = email_code.verify("bind", email, payload.code)
        if not passed:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, reason)

    rebind = bool(user.email) and user.email.lower() != email
    same = bool(user.email) and user.email.lower() == email
    if not same:
        user.email = email or None
        user.email_verified = bool(mail_ready and email)
    elif not email:
        user.email = None
        user.email_verified = False
    # same：邮箱没变就保留原来的验证状态，不能因为邮件服务临时关掉把已验证邮箱清成未验证
    if rebind:
        # 邮箱也是登录标识（登录按 username/email 查人），换绑等于身份凭证变了：
        # 让其它设备上的旧会话失效，当前设备重新签一次避免把自己踢掉
        user.token_version += 1
        session_service.revoke_all(db, user.id)

    log_action(
        db,
        "email_bind",
        user.id,
        {"email": email, "rebind": rebind, "verified": bool(user.email_verified)},
        request,
    )
    db.commit()
    if rebind:
        _set_session(db, response, user, request)
    return {"user": user_payload(db, user)}


# --------------------------------------------------------------------------- #
# 个人资料：昵称 / 简介 / 头像
# --------------------------------------------------------------------------- #
def _clean_display_name(raw: str) -> str | None:
    """昵称只做长度与控制字符校验；空串表示清空（回落到用户名）。"""
    name = " ".join(raw.split())  # 折叠连续空白 + 去首尾
    if not name:
        return None
    if len(name) > ps.DISPLAY_NAME_MAX:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, f"昵称最多 {ps.DISPLAY_NAME_MAX} 个字符"
        )
    if any(ord(ch) < 32 for ch in name):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "昵称不能包含控制字符")
    return name


@router.patch("/me/profile")
def update_profile(
    payload: ProfileIn,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    check_origin(request)
    changed: list[str] = []

    if payload.display_name is not None:
        if user.name_banned:
            raise HTTPException(
                status.HTTP_403_FORBIDDEN, "昵称已被管理员封禁，暂时不能修改"
            )
        user.display_name = _clean_display_name(payload.display_name)
        changed.append("displayName")

    if payload.bio is not None:
        bio = payload.bio.strip()
        if len(bio) > ps.BIO_MAX:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, f"简介最多 {ps.BIO_MAX} 个字符")
        user.bio = bio or None
        changed.append("bio")

    if changed:
        log_action(db, "profile_update", user.id, {"fields": changed}, request)
        db.commit()
    return {"user": user_payload(db, user)}


@router.put("/me/avatar")
async def upload_avatar(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    """头像走原始字节上传（不走 multipart，省一个依赖）；服务端裁方图 + 缩到 256px。"""
    check_origin(request)
    if user.avatar_banned:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "头像已被管理员封禁，暂时不能修改")

    declared = request.headers.get("content-length")
    if declared and declared.isascii() and declared.isdigit() and int(declared) > ps.AVATAR_MAX_BYTES:
        raise HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, "头像不能超过 4 MB")

    raw = await read_body_limited(request, ps.AVATAR_MAX_BYTES)
    if not raw:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "没有收到图片数据")

    try:
        name = ps.save_avatar(user.id, raw)
    except ValueError as exc:
        if str(exc) == "too-large":
            raise HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, "头像不能超过 4 MB") from None
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "图片读取失败，请换一张试试") from None
    except Exception:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, "无法识别这张图片，请用 png / jpg / webp"
        ) from None

    old = user.avatar
    user.avatar = name
    log_action(db, "avatar_update", user.id, None, request)
    db.commit()
    ps.drop_avatar(old)  # 落库成功再删旧文件，避免中途失败丢头像
    return {"user": user_payload(db, user)}


@router.delete("/me/avatar")
def remove_avatar(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    check_origin(request)
    if user.avatar_banned:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "头像已被管理员封禁，暂时不能修改")
    old = user.avatar
    if old:
        user.avatar = None
        log_action(db, "avatar_remove", user.id, None, request)
        db.commit()
        ps.drop_avatar(old)
    return {"user": user_payload(db, user)}


@router.put("/me/background")
async def upload_background(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    """自定义背景：原始字节上传，服务端等比缩到长边 2560 并转 webp。

    上传成功后自动把 wallpaper 切成 custom，前端再从图片取主色。
    """
    check_origin(request)

    declared = request.headers.get("content-length")
    if declared and declared.isascii() and declared.isdigit() and int(declared) > ps.BACKGROUND_MAX_BYTES:
        raise HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, "背景图片不能超过 16 MB")

    raw = await read_body_limited(request, ps.BACKGROUND_MAX_BYTES)
    if not raw:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "没有收到图片数据")

    try:
        name = ps.save_background(user.id, raw)
    except ValueError as exc:
        if str(exc) == "too-large":
            raise HTTPException(
                status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, "背景图片不能超过 16 MB"
            ) from None
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "图片读取失败，请换一张试试") from None
    except Exception:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, "无法识别这张图片，请用 png / jpg / webp"
        ) from None

    row = ensure_settings(db, user.id)
    old = row.background_image
    row.background_image = name
    row.wallpaper = "custom"
    row.wallpaper_custom = True  # 用了自己的图：站点默认壁纸不再覆盖
    log_action(db, "background_update", user.id, None, request)
    db.commit()
    ps.drop_background(old)  # 落库成功再删旧图，避免中途失败丢背景
    return {"user": user_payload(db, user)}


@router.delete("/me/background")
def remove_background(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    check_origin(request)
    row = ensure_settings(db, user.id)
    old = row.background_image
    if old or row.wallpaper == "custom":
        row.background_image = None
        if row.wallpaper == "custom":
            row.wallpaper = "sakura"  # 回到默认壁纸，别留一个没有图的 custom
        log_action(db, "background_remove", user.id, None, request)
        db.commit()
        ps.drop_background(old)
    return {"user": user_payload(db, user)}


@router.get("/background/{name}")
def get_background(
    name: str,
    user: User = Depends(get_current_user),
):
    """背景图只有本人能读：文件名前缀是所有者 id。"""
    if not name.startswith(f"{user.id}-"):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "背景不存在")
    path = ps.background_path(name)
    if path is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "背景不存在")
    return FileResponse(
        path,
        media_type=ps.background_media_type(name),
        headers={"Cache-Control": "private, max-age=31536000, immutable"},
    )


@router.get("/avatar/{name}")
def get_avatar(
    name: str,
    _user: User = Depends(get_current_user),
):
    """登录用户都能读任意头像：好友列表、聊天、群成员都要显示对方的头像。

    以前只放行「文件名以自己 id 开头」的，管理员例外，于是普通用户看好友头像
    一律 404「头像不存在」。放开后也不怕遍历：文件名是 `<用户 id>-<12 位随机 hex>`，
    随机段枚举不出来，且换头像就换 URL。真正防穿越的是 avatar_path 里的
    AVATAR_NAME_RE（只允许 id-12hex.webp|png），与调用者身份无关。
    """
    path = ps.avatar_path(name)
    if path is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "头像不存在")
    return FileResponse(
        path,
        media_type=ps.avatar_media_type(name),
        headers={"Cache-Control": "private, max-age=31536000, immutable"},
    )


def _hex_color(value) -> str:
    """校验 #rrggbb，合法返回小写形式，否则空串。"""
    text = str(value or "").strip()
    if len(text) != 7 or not text.startswith("#"):
        return ""
    try:
        int(text[1:], 16)
    except ValueError:
        return ""
    return text.lower()


def _clean_accent_style(value: dict) -> dict:
    """主题色样式只收单色/渐变两种模式与合法色值，渐变至少两色。"""
    if not isinstance(value, dict):
        return {}
    mode = "gradient" if value.get("mode") == "gradient" else "solid"
    colors: list[str] = []
    raw = value.get("colors")
    if isinstance(raw, list):
        for item in raw[:12]:  # 先截断再校验，避免超长数组拖慢请求
            color = _hex_color(item)
            if color and color not in colors:
                colors.append(color)
    colors = colors[:5]
    if mode == "gradient" and len(colors) < 2:
        mode = "solid"
    return {"mode": mode, "colors": colors}


@router.patch("/me/settings")
def update_settings(
    payload: SettingsIn,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    check_origin(request)
    row = ensure_settings(db, user.id)
    allowed = {
        "theme_mode",
        "accent_color",
        "accent_style",
        "wallpaper",
        "theme_style",
        "font_scale",
        "show_mascot",
        "show_petals",
        "view_mode",
        "language",
        "nav_collapsed",
        "share_show_name",
        "webdav_enabled",
        "lyrics_style",
        "surface_opacity",
        # 快传接收偏好（存放目录另走 PUT /api/quick/inbox-folder，因为要支持恢复默认）
        "quick_receive_enabled",
        "quick_auto_accept",
        # 消息提醒开关
        "notify_inapp",
        "notify_desktop",
        # 新手教程完成标记（看完或跳过都置 True，之后不再自动弹）
        "tutorial_done",
    }
    for field, value in payload.model_dump(exclude_none=True).items():
        if field in allowed:
            if field == "lyrics_style":
                # 整体覆盖，且只收白名单键，避免塞进任意垃圾
                value = {
                    k: value[k]
                    for k in ("fontSize", "hotColor", "showTrans")
                    if k in value
                }
            elif field == "surface_opacity":
                # 只收白名单里的模块键，值夹到 0-100 的整数。
                # 1e309 / Infinity / NaN 这类非有限浮点会让 round() 抛 OverflowError，
                # 先 isfinite 过滤掉（JSON 里的 1e309 会解析成 inf，是能打过来的）
                value = {
                    k: max(0, min(100, int(round(v))))
                    for k in ("nav", "titlebar", "panel", "dialog", "card")
                    if isinstance((v := value.get(k)), (int, float))
                    and not isinstance(v, bool)
                    and math.isfinite(v)
                }
            elif field == "accent_style":
                value = _clean_accent_style(value)
            setattr(row, field, value)
    # 动过壁纸 / 主题色 / 主题风格就记下来：之后站点默认外观对这个人不再生效
    patch = payload.model_dump(exclude_none=True)
    if "wallpaper" in patch:
        row.wallpaper_custom = True
    if "theme_style" in patch:
        row.theme_style_custom = True
    if "font_scale" in patch:
        row.font_scale_custom = True
    if "accent_color" in patch or "accent_style" in patch:
        # 换预设壁纸时前端会把主题色一起换成壁纸的搭配色（云母取色的联动）：
        # 这种跟着壁纸走的变色不算「自己挑过颜色」，之后换壁纸还能继续跟着走
        follow = "wallpaper" in patch and patch.get("wallpaper") != "custom"
        if not follow:
            row.accent_custom = True
    db.commit()
    return {"settings": user_payload(db, user)["settings"]}


@router.post("/me/trash/challenge")
def trash_challenge(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    """签发"关闭回收站"用的验证码。

    码由服务端随机生成并保存，这里明文返回只是给用户照着输入；
    是否通过完全由 /me/trash/switch 在服务端核验。
    """
    check_origin(request)
    try:
        item = trash_guard.issue(user.id)
    except trash_guard.TooManyRequests:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS, "获取验证码过于频繁，请稍后再试"
        ) from None
    return {"code": item.code, "expiresIn": trash_guard.CODE_TTL_SECONDS}


@router.post("/me/trash/switch")
def switch_trash(
    payload: TrashSwitchIn,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    """开关回收站。关闭属于破坏性变更，必须带服务端签发的验证码。"""
    check_origin(request)
    row = ensure_settings(db, user.id)

    if payload.enabled:
        row.trash_enabled = True
        log_action(db, "trash_enable", user.id, None, request)
        db.commit()
        return {"settings": user_payload(db, user)["settings"]}

    passed, reason = trash_guard.verify(user.id, payload.code)
    if not passed:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, reason)

    row.trash_enabled = False
    log_action(db, "trash_disable", user.id, None, request)
    db.commit()
    return {"settings": user_payload(db, user)["settings"]}


@router.post("/me/password/init")
def init_password(
    payload: PasswordInitIn,
    request: Request,
    response: Response,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    """第三方自动建号后的首次补设密码：只允许 password_set=0 的账号。"""
    check_origin(request)
    if bool(user.password_set):
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, "密码已经设置过了，请使用「修改密码」"
        )
    problem = password_problem(payload.password)
    if problem:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, problem)
    user.password_hash = hash_password(payload.password)
    user.password_set = True
    user.dav_ha1 = da.ha1(user.username, payload.password)
    # init 是「免旧密码、免验证码」改密码的入口，必须和普通改密一样把旧会话踢掉：
    # 否则别人拿着补设前泄露的旧会话还能继续用。
    user.token_version += 1
    session_service.revoke_all(db, user.id)
    log_action(db, "password_init", user.id, {"via": "oauth_first_login"}, request)
    db.commit()
    _set_session(db, response, user, request)
    return {"user": user_payload(db, user)}


@router.put("/me/password")
def change_password(
    payload: PasswordIn,
    request: Request,
    response: Response,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    check_origin(request)
    if not verify_password(payload.old_password, user.password_hash):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "原密码不正确")
    problem = password_problem(payload.new_password)
    if problem:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, problem)
    if payload.old_password == payload.new_password:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "新密码不能与原密码相同")

    # 人机验证码先过：一次性但能立刻换图，失败了不用等发码冷却
    passed, reason = hv.verify_request(db, request, payload, "password")
    if not passed:
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content={"detail": reason, "needCaptcha": True},
        )

    email_bound = twofa.email_bound(user)
    if email_bound:
        if not payload.email_code.strip():
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "请填写邮箱验证码")
        passed, reason = email_code.verify(
            "password", normalize_email(user.email), payload.email_code
        )
        if not passed:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, reason)

    user.password_hash = hash_password(payload.new_password)
    user.dav_ha1 = da.ha1(user.username, payload.new_password)
    # 改密即视为已经设置过密码：第三方建号走「补设密码」入口改完这一条，
    # 之后不能再拿 password_set=0 反复走免旧密码的 init（包一层保险）。
    user.password_set = True
    user.token_version += 1  # 踢掉其它设备
    session_service.revoke_all(db, user.id)
    log_action(db, "change_password", user.id, {"via": "email" if email_bound else "captcha"}, request)
    db.commit()

    _set_session(db, response, user, request)
    return {"ok": True}
