"""第三方登录：Google / GitHub 的授权跳转、回调、绑定与解绑。

流程（前端只是两个链接，没有任何 SDK）::

    GET /api/auth/oauth/google/start?next=/some/path
      → 302 到 Google 授权页（state 里签了 provider / mode / uid / next）
    GET /api/auth/oauth/google/callback?code=...&state=...
      → 校验 state → 换 token → 取身份 → 找/建账号 → 发会话 → 302 回 next

约定：
- **邮箱不参与主键**，绑定只认 provider 侧的稳定 ID（`oauth_google` / `oauth_github`）。
- 第三方邮箱已被本地账号占用时**不自动合并**，宁可让用户先用密码登录再来绑定——
  自动合并等于「谁控制了这个邮箱就能接管账号」，而第三方邮箱的验证状态我们无法完全信任。
- 失败一律 302 到 `/?oauth_error=<code>`，文案由前端按 `ERRORS` 表显示，
  不透传上游返回的英文原文。
"""

from __future__ import annotations

import logging
import re
import secrets
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import RedirectResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .. import oauth_config, oauth_service, session_service, settings_store
from ..config import settings
from ..db import get_db
from ..deps import get_current_user
from ..models import User, utcnow
from ..security import (
    check_origin,
    decode_token,
    hash_password,
    normalize_email,
    sign_oauth_state,
    sign_resource,
    username_problem,
    verify_oauth_state,
    verify_password,
    verify_resource,
)
from ..schemas import OAuthBindIn
from ..user_service import ensure_settings, log_action
from .auth import _check_login_allowed, _finish_login, _set_session

log = logging.getLogger("uvicorn.error").getChild("cloudnetp.oauth")

router = APIRouter(prefix="/api", tags=["oauth"])

# 「绑定成功」回到设置页的账号安全区
SETTINGS_PATH = "/#/settings"

# OAuth state 与浏览器的绑定 Cookie：state 里带 nonce，回调必须和这个 Cookie 对上。
# 只签 state 不绑浏览器的话，攻击者可以把自己授权后的 callback URL 发给受害者，
# 受害者一打开就被登进攻击者的账号（login CSRF / 会话固定）。
OAUTH_NONCE_COOKIE = "cloudnetp_oauth_nonce"
OAUTH_NONCE_PATH = "/api/auth/oauth"
OAUTH_NONCE_TTL = 600


def _fail(code: str, detail: str = "") -> RedirectResponse:
    if detail:
        log.warning("第三方登录失败（%s）：%s", code, detail)
    safe = code if code in oauth_service.ERRORS else "server"
    return RedirectResponse(f"/?oauth_error={safe}", status_code=302)


def _ok(path: str) -> RedirectResponse:
    return RedirectResponse(path or "/", status_code=302)


def _optional_user(request: Request, db: Session) -> User | None:
    """读 cookie 里的会话（不抛 401）：回调里要判断「谁在绑定」。

    和 get_current_user 用同一套校验：设备被单独下线（sid 撤销）或账号被封时
    这里也必须当未登录，否则拿着已注销的旧 Cookie 还能继续绑定第三方账号。
    """
    token = request.cookies.get(settings.COOKIE_NAME)
    payload = decode_token(token) if token else None
    if not payload:
        return None
    user = db.get(User, int(payload.get("u", 0)))
    if not user or int(payload.get("v", 0)) != user.token_version:
        return None
    sid = payload.get("s")
    if sid:
        row = session_service.find_by_sid(db, str(sid))
        if not row or row.user_id != user.id or row.revoked_at is not None:
            return None
    if user.banned:
        return None
    return user


def _column(provider: str) -> str:
    return f"oauth_{provider}"


# --------------------------------------------------------------------------- #
# 跳转
# --------------------------------------------------------------------------- #
def _request_base(request: Request) -> str | None:
    """回调地址的域名基座。配置了 SITE_URL 就是权威值，直接用它；
    没配置就跟随这次请求的 Host（反向代理配好 X-Forwarded-* 后就是真实域名），
    免得绑死在 HOST:PORT（常是 localhost:8000）上。"""
    if settings.SITE_URL:
        return None
    return str(request.base_url).rstrip("/")


@router.post("/auth/oauth/{provider}/bind")
def oauth_bind_prepare(
    provider: str,
    payload: OAuthBindIn,
    request: Request,
    user: User = Depends(get_current_user),
) -> dict:
    """绑定前再认证：验一次当前账号密码，返回带短期证明的授权地址。

    绑定后对方就能用第三方登录长期进入这个账号，属于高危操作，不能只凭会话；
    证明只有 5 分钟，且绑定发起人与回调会话仍要一致（见 ``_bind``）。
    """
    check_origin(request)
    if provider not in oauth_config.PROVIDERS:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "不支持的第三方登录方式")
    if not user.password_hash or not verify_password(payload.password, user.password_hash):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "账号密码不正确")
    proof = sign_resource("oauth-bind", user.id, ttl=300, extra=provider)
    url = (
        f"/api/auth/oauth/{provider}/start?mode=bind"
        f"&proof={quote(proof, safe='')}&next={quote(SETTINGS_PATH, safe='')}"
    )
    return {"url": url}


@router.get("/auth/oauth/{provider}/start")
def oauth_start(
    provider: str,
    request: Request,
    next: str = "/",
    mode: str = "login",
    proof: str = "",
    db: Session = Depends(get_db),
) -> RedirectResponse:
    cfg = oauth_config.resolved()
    if not oauth_config.provider_ready(cfg, provider):
        return _fail("disabled")

    bind = mode == "bind"
    uid = 0
    if bind:
        # 绑定必须已登录：否则回调时无从知道要绑到谁
        me = _optional_user(request, db)
        if me is None:
            return _fail("not_linked", "未登录却请求绑定")
        # 绑定等于给账号加一把长期钥匙：光有会话不够，必须先验过账号密码。
        # 偷到 cookie 的人不知道密码，也就没法把自己的第三方账号绑上来。
        if not proof or not verify_resource("oauth-bind", me.id, proof, provider):
            return _fail("state", "绑定需要先验证账号密码")
        uid = me.id

    state = sign_oauth_state(provider, "bind" if bind else "login", uid, next)
    try:
        url = oauth_service.authorize_url(provider, cfg, state, _request_base(request))
    except oauth_service.OAuthError as exc:
        return _fail(exc.code, exc.detail)
    response = RedirectResponse(url, status_code=302)
    # state 里的 nonce 同时写进 HttpOnly Cookie：回调时两者必须一致
    nonce = state.split(".")[4]
    response.set_cookie(
        OAUTH_NONCE_COOKIE,
        nonce,
        max_age=OAUTH_NONCE_TTL,
        httponly=True,
        samesite="lax",
        secure=settings.cookie_secure or request.url.scheme == "https",
        path=OAUTH_NONCE_PATH,
    )
    return response


# --------------------------------------------------------------------------- #
# 回调
# --------------------------------------------------------------------------- #
@router.get("/auth/oauth/{provider}/callback")
def oauth_callback(
    provider: str,
    request: Request,
    code: str = "",
    state: str = "",
    error: str = "",
    db: Session = Depends(get_db),
) -> RedirectResponse:
    data = verify_oauth_state(state)
    if not data or data["provider"] != provider:
        return _fail("state")
    parts = state.split(".")
    expected = request.cookies.get(OAUTH_NONCE_COOKIE) or ""
    if len(parts) != 7 or not expected or not secrets.compare_digest(
        expected.encode("utf-8"), parts[4].encode("utf-8")
    ):
        return _fail("state", "state 与当前浏览器不匹配")
    if error or not code:
        # error=access_denied 是用户自己点了「取消」
        return _fail("denied" if error else "state", f"上游返回 error={error}")

    cfg = oauth_config.resolved()
    if not oauth_config.provider_ready(cfg, provider):
        return _fail("disabled")

    try:
        # 出站代理：服务器直连不上 Google/GitHub 时由后台配置（详见 oauth_config）
        proxy = str(cfg.get("proxy") or "").strip()
        token = oauth_service.exchange_code(provider, cfg, code, _request_base(request), proxy)
        ident = oauth_service.fetch_identity(provider, token, proxy)
    except oauth_service.OAuthError as exc:
        return _fail(exc.code, exc.detail)

    if data["mode"] == "bind":
        return _bind(provider, ident, data, request, db)
    return _login(provider, ident, data["next"], request, db)


def _bind(
    provider: str,
    ident: dict,
    data: dict,
    request: Request,
    db: Session,
) -> RedirectResponse:
    me = _optional_user(request, db)
    if me is None or me.id != data["uid"]:
        # 发起绑定的人和回来的人不是同一个：当作状态失效，绝不绑到别人号上
        return _fail("state", "绑定发起人与回调会话不一致")

    column = _column(provider)
    owner = db.scalar(select(User.id).where(getattr(User, column) == ident["subject"]))
    if owner and owner != me.id:
        return _fail("already_linked")
    current = getattr(me, column)
    if current and current != ident["subject"]:
        return _fail("already_linked", "该账号已绑定另一个第三方账号，需先解绑")
    if current == ident["subject"]:
        return _ok(SETTINGS_PATH)  # 重复绑定当成功，别报错吓人

    setattr(me, column, ident["subject"])
    # 绑定只写 provider 侧的稳定 ID，**不碰账号邮箱**：第三方账号的邮箱是否已验证
    # 我们无法完全信任，写进现有账号（还置成已验证）等于给了「换绑邮箱 → 找回密码」
    # 的接管路径。要改邮箱请走「设置 → 账号」里带密码 + 邮箱验证码的流程。
    db.commit()
    log_action(db, "oauth_bind", me.id, {"provider": provider}, request)
    db.commit()
    return _ok(SETTINGS_PATH)


def _login(provider: str, ident: dict, next_path: str, request: Request, db: Session) -> RedirectResponse:
    column = _column(provider)
    user = db.scalar(select(User).where(getattr(User, column) == ident["subject"]))

    if user is None:
        # 邮箱已被本地账号占用：不自动合并，提示走「密码登录 + 绑定」。
        # 不能只在 emailVerified=true 时查：第三方返回未验证邮箱但与本地账号同邮箱时，
        # 建出第二个同邮箱账号会导致按邮箱登录/找回密码命中任意一条（账号混淆）。
        email_taken = normalize_email(ident.get("email") or "")
        if email_taken:
            taken = db.scalar(
                select(User.id).where(func.lower(User.email) == email_taken)
            )
            if taken is not None:
                return _fail("email_taken")
        user = _create_user(provider, ident, request, db)
        if user is None:
            return _fail("closed")

    # 与密码 / 通行密钥登录共用同一道闸门：封禁（含到期懒解封）与后台端口隔离
    if _check_login_allowed(db, user, request, f"oauth_{provider}") is not None:
        return _fail("banned")
    if user.two_factor_enabled:
        # OAuth 已经把「证明你是你」做完了，但开了 2FA 的人期望第二步不能少。
        # 没有可用因子时同样不能静默放行（fail closed）。
        return _fail("need_2fa")

    _finish_login(db, user, request, f"oauth_{provider}")
    response = _ok(next_path)
    _set_session(db, response, user, request)
    return response


# --------------------------------------------------------------------------- #
# 建号
# --------------------------------------------------------------------------- #
_USERNAME_STRIP = re.compile(r"[^\w.\u4e00-\u9fa5-]", re.UNICODE)


def _pick_username(ident: dict, db: Session) -> str | None:
    """从第三方用户名派一个本地用户名，冲突就加数字后缀。"""
    raw = _USERNAME_STRIP.sub("", ident.get("login") or "")
    base = raw[:20].strip(".-")
    if len(base) < 4:
        suffix = secrets.token_hex(2)
        base = f"{base}{suffix}" if base else f"user{suffix}"

    for attempt in range(20):
        candidate = base if attempt == 0 else f"{base}{attempt + 1}"
        if len(candidate) > 32:
            candidate = candidate[:28] + secrets.token_hex(2)
        if username_problem(candidate):
            continue
        exists = db.scalar(
            select(User.id).where(func.lower(User.username) == candidate.lower())
        )
        if not exists:
            return candidate
    return None


def _create_user(
    provider: str, ident: dict, request: Request, db: Session
) -> User | None:
    """首次第三方登录：按站点注册开关建号。返回 None 表示站点不允许注册。"""
    is_first = db.scalar(select(func.count()).select_from(User)) == 0
    if not is_first and not settings_store.get_flag(db, "allow_register"):
        return None
    # 后台的「第三方登录自动建号」开关也要生效；以前只查 allow_register，
    # 管理员关了 autoRegister 仍会冒出账号。
    if not is_first and not oauth_config.resolved().get("autoRegister"):
        return None

    username = _pick_username(ident, db)
    if username is None:
        log.warning("第三方登录建号失败：用户名生成不出来 provider=%s", provider)
        return None

    email = normalize_email(ident["email"] or "") or None
    if email:
        # 建号前再兜一道（_login 已查，但其他调用/并发下也不能落成重复邮箱）
        duplicate = db.scalar(
            select(User.id).where(func.lower(User.email) == email)
        )
        if duplicate is not None:
            log.warning("第三方登录建号失败：邮箱已被占用 provider=%s", provider)
            return None
    # 随机密码：账号确实「有」密码，但没人知道。忘记密码可走邮箱重置。
    # 空串会踩 password_hash NOT NULL，且 sa 层不该出现 NULL 语义
    password = secrets.token_urlsafe(24)
    user = User(
        username=username,
        password_hash=hash_password(password),
        # 随机密码没人知道：标记为未设置，首次登录后引导补设
        password_set=False,
        email=email,
        email_verified=bool(email and ident["emailVerified"]),
        display_name=(ident.get("name") or username)[:32],
        # 普通用户与后台管理员彻底分离：第三方注册也不授予旧版 role=1 / is_super，
        # 否则空库首个 OAuth 用户会成为旧版迁移超管候选 / 被旧代码当成管理员
        role=0,
        is_super=False,
        quota_bytes=settings_store.get_int(db, "default_quota_bytes")
        or settings.default_quota_bytes,
        token_version=1,
        created_at=utcnow(),
        last_login_at=utcnow(),
    )
    setattr(user, _column(provider), ident["subject"])
    db.add(user)
    db.commit()
    db.refresh(user)
    # 新用户登录后自动弹一次新手教程（与账号密码注册同一待遇）
    oauth_setting_row = ensure_settings(db, user.id)
    oauth_setting_row.tutorial_done = False
    log_action(
        db,
        "oauth_register",
        user.id,
        {"provider": provider, "firstAdmin": is_first},
        request,
    )
    db.commit()
    return user


# --------------------------------------------------------------------------- #
# 绑定状态 / 解绑（登录态）
# --------------------------------------------------------------------------- #
@router.get("/me/oauth")
def my_oauth(
    user: User = Depends(get_current_user), db: Session = Depends(get_db)
) -> dict:
    cfg = oauth_config.resolved()
    providers = {}
    for provider in oauth_config.PROVIDERS:
        providers[provider] = {
            "linked": bool(getattr(user, _column(provider), None)),
            # 管理员没配凭据时不显示「绑定」入口，否则点了只会跳到一个错误页
            "ready": oauth_config.provider_ready(cfg, provider),
        }
    return {
        "providers": providers,
        # 账号有没有可用的邮箱：解绑最后一个登录方式前要提醒这个
        "hasEmail": bool(user.email and user.email_verified),
    }


@router.delete("/auth/oauth/{provider}")
def unlink_oauth(
    provider: str,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    check_origin(request)
    if provider not in oauth_config.PROVIDERS:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "未知的登录方式")
    column = _column(provider)
    if not getattr(user, column, None):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "该登录方式还没有绑定")

    remaining = [
        p
        for p in oauth_config.PROVIDERS
        if p != provider and getattr(user, _column(p), None)
    ]
    # 解绑最后一个第三方账号、又没有已验证邮箱时，账号就再也登不上了
    if not remaining and not (user.email and user.email_verified):
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "解绑后账号将没有可用的登录方式，请先绑定邮箱再解绑",
        )

    setattr(user, column, None)
    log_action(db, "oauth_unlink", user.id, {"provider": provider}, request)
    db.commit()
    return {"ok": True}
