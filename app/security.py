"""密码哈希、会话令牌、签名 URL、来源校验 —— 全部基于标准库。"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import secrets
import time
from urllib.parse import urlsplit

from fastapi import HTTPException, Request, status

from .config import settings


def _sig_equal(a: str, b: str) -> bool:
    """比较签名字符串：统一按 utf-8 字节比较，非 ASCII 输入不会触发 compare_digest TypeError。"""
    try:
        return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))
    except (AttributeError, TypeError, UnicodeEncodeError):
        return False


_SCRYPT_N = 2**14
_SCRYPT_R = 8
_SCRYPT_P = 1
_SCRYPT_MAXMEM = 64 * 1024 * 1024


# --------------------------------------------------------------------------- #
# 密码
# --------------------------------------------------------------------------- #
def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=_SCRYPT_N,
        r=_SCRYPT_R,
        p=_SCRYPT_P,
        maxmem=_SCRYPT_MAXMEM,
        dklen=32,
    )
    return "scrypt${}${}${}${}${}".format(
        _SCRYPT_N,
        _SCRYPT_R,
        _SCRYPT_P,
        base64.b64encode(salt).decode(),
        base64.b64encode(dk).decode(),
    )


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, n, r, p, salt_b64, hash_b64 = stored.split("$")
        if scheme != "scrypt":
            return False
        salt = base64.b64decode(salt_b64)
        expected = base64.b64decode(hash_b64)
        dk = hashlib.scrypt(
            password.encode("utf-8"),
            salt=salt,
            n=int(n),
            r=int(r),
            p=int(p),
            maxmem=_SCRYPT_MAXMEM,
            dklen=len(expected),
        )
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(dk, expected)


def password_problem(password: str) -> str | None:
    """密码规则：8-128 位、必须同时含数字与小写字母、只允许可见 ASCII。

    大写字母和符号是可选的（加了更安全，但不强制）。
    非 ASCII 一律拒绝——emoji、全角字符、带变体选择符的组合字符在不同输入法下
    长度和比对结果不一致，很容易出现「明明输对了却登不上」。
    """
    if len(password) < 8:
        return "密码至少 8 位"
    if len(password) > 128:
        return "密码太长（上限 128 位）"
    if password.strip() != password:
        return "密码首尾不能是空格"
    if any(ord(ch) < 33 or ord(ch) > 126 for ch in password):
        return "密码只能用键盘上的英文、数字和符号，不支持中文、空格和 emoji"
    if not any(ch.isdigit() for ch in password):
        return "密码需要包含数字"
    if not any("a" <= ch <= "z" for ch in password):
        return "密码需要包含小写字母"
    if password.isdigit():
        return "密码不能是纯数字"
    return None


# --------------------------------------------------------------------------- #
# 会话令牌
# --------------------------------------------------------------------------- #
def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _b64d(text: str) -> bytes:
    padding = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + padding)


def _sign(payload: bytes) -> str:
    return _b64e(hmac.new(settings.SECRET_KEY.encode(), payload, hashlib.sha256).digest())


def create_token(
    user_id: int, token_version: int, ttl: int | None = None, sid: str | None = None
) -> str:
    """`sid` 是会话标识（login_sessions.sid）：带上它，单个设备才能被单独下线。

    不带 sid 的旧式 token（升级前签发的、测试脚本直签的）继续有效，
    只是「设备管理」里看不到、也不能被单独撤销。
    """
    payload = {
        "u": user_id,
        "v": token_version,
        "exp": int(time.time()) + (ttl or settings.SESSION_TTL_SECONDS),
    }
    if sid:
        payload["s"] = sid
    raw = json.dumps(payload, separators=(",", ":")).encode()
    return f"{_b64e(raw)}.{_sign(raw)}"


def decode_token(token: str) -> dict | None:
    try:
        body_b64, sig = token.split(".")
        raw = _b64d(body_b64)
    except (ValueError, TypeError):
        return None
    if not _sig_equal(_sign(raw), sig):
        return None
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict) or int(payload.get("exp", 0)) < int(time.time()):
        return None
    # 后台管理员/迁移专用 token 不能被当作普通用户会话
    if payload.get("typ") in ("admin", "migration"):
        return None
    return payload


def create_admin_token(
    admin_id: int, token_version: int, ttl: int | None = None, sid: str | None = None
) -> str:
    payload = {
        "typ": "admin",
        "a": int(admin_id),
        "v": int(token_version),
        "exp": int(time.time()) + (ttl or settings.SESSION_TTL_SECONDS),
    }
    if sid:
        payload["s"] = sid
    raw = json.dumps(payload, separators=(",", ":")).encode()
    return f"{_b64e(raw)}.{_sign(raw)}"


def decode_admin_token(token: str) -> dict | None:
    try:
        body_b64, sig = token.split(".")
        raw = _b64d(body_b64)
    except (ValueError, TypeError):
        return None
    if not _sig_equal(_sign(raw), sig):
        return None
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if (
        not isinstance(payload, dict)
        or payload.get("typ") != "admin"
        or "a" not in payload
        or int(payload.get("exp", 0)) < int(time.time())
    ):
        return None
    return payload


def create_migration_token(legacy_user_id: int, ttl: int = 1800) -> str:
    payload = {
        "typ": "migration",
        "lu": int(legacy_user_id),
        "exp": int(time.time()) + ttl,
    }
    raw = json.dumps(payload, separators=(",", ":")).encode()
    return f"{_b64e(raw)}.{_sign(raw)}"


def decode_migration_token(token: str) -> dict | None:
    try:
        body_b64, sig = token.split(".")
        raw = _b64d(body_b64)
    except (ValueError, TypeError):
        return None
    if not _sig_equal(_sign(raw), sig):
        return None
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if (
        not isinstance(payload, dict)
        or payload.get("typ") != "migration"
        or "lu" not in payload
        or int(payload.get("exp", 0)) < int(time.time())
    ):
        return None
    return payload


# --------------------------------------------------------------------------- #
# 短期签名 URL（供 <video>/<audio>/分享下载这类无法带 header 的场景）
# --------------------------------------------------------------------------- #
def sign_resource(scope: str, resource_id: int, ttl: int = 300, extra: str = "") -> str:
    exp = int(time.time()) + ttl
    raw = f"{scope}:{resource_id}:{exp}:{extra}".encode()
    return f"{exp}.{_sign(raw)}"


def verify_resource(scope: str, resource_id: int, token: str, extra: str = "") -> bool:
    try:
        exp_s, sig = token.split(".")
        exp = int(exp_s)
    except (ValueError, AttributeError):
        return False
    if exp < int(time.time()):
        return False
    raw = f"{scope}:{resource_id}:{exp}:{extra}".encode()
    return _sig_equal(_sign(raw), sig)


# --------------------------------------------------------------------------- #
# 找回密码令牌
# --------------------------------------------------------------------------- #
def sign_reset(user_id: int, password_hash: str, ttl: int = 900) -> str:
    """签发一次性重置令牌。

    签名里带 password_hash 的尾巴：密码一改，旧令牌立刻失效，
    不需要额外存表，也不会出现「重置完还能再重置一次」。
    """
    exp = int(time.time()) + ttl
    raw = f"pwreset:{user_id}:{exp}:{password_hash[-16:]}".encode()
    return f"{user_id}.{exp}.{_sign(raw)}"


def verify_reset(token: str, password_hash: str) -> int | None:
    """校验令牌，返回 user_id；失败返回 None。"""
    try:
        uid_s, exp_s, sig = token.split(".")
        uid, exp = int(uid_s), int(exp_s)
    except (ValueError, AttributeError):
        return None
    if exp < int(time.time()):
        return None
    raw = f"pwreset:{uid}:{exp}:{password_hash[-16:]}".encode()
    if not _sig_equal(_sign(raw), sig):
        return None
    return uid


# --------------------------------------------------------------------------- #
# 封禁申诉令牌
# --------------------------------------------------------------------------- #
def sign_ban_ticket(user_id: int, stamp: str, ttl: int = 3600) -> str:
    """签发给被ban用户的短期票据：只够读封禁信息、提交申诉。

    `stamp` 是这次封禁的时间戳（banned_at 的秒数）。管理员解封后重新封禁，
    stamp 变了，旧票据自动作废。
    """
    exp = int(time.time()) + ttl
    raw = f"banticket:{user_id}:{exp}:{stamp}".encode()
    return f"{user_id}.{exp}.{stamp}.{_sign(raw)}"


def verify_ban_ticket(token: str) -> tuple[int, str] | None:
    """校验封禁票据，返回 (user_id, stamp)；无效/过期返回 None。"""
    try:
        uid_s, exp_s, stamp, sig = token.split(".", 3)
        uid, exp = int(uid_s), int(exp_s)
    except (ValueError, AttributeError):
        return None
    if exp < int(time.time()):
        return None
    raw = f"banticket:{uid}:{exp}:{stamp}".encode()
    if not _sig_equal(_sign(raw), sig):
        return None
    return uid, stamp


# --------------------------------------------------------------------------- #
# 登录第二步（两步验证）待验证票据
# --------------------------------------------------------------------------- #
def _pending_raw(user_id: int, exp: int, nonce: str, token_version: int) -> bytes:
    return f"pending2fa:{user_id}:{token_version}:{exp}:{nonce}".encode()


def sign_pending(user_id: int, token_version: int, ttl: int = 600) -> str:
    """密码已通过、但还差第二步时签发的短期票据。

    **它不是会话**：四段结构（`uid.exp.nonce.sig`），而 `decode_token` 只认两段，
    所以塞进 Cookie 也过不了 `get_current_user`。签名里带 `token_version`，
    改密码 / 被踢之后旧票据自动失效。
    """
    exp = int(time.time()) + ttl
    nonce = secrets.token_urlsafe(9)
    return f"{user_id}.{exp}.{nonce}.{_sign(_pending_raw(user_id, exp, nonce, token_version))}"


def pending_uid(token: str) -> int | None:
    """只取出 uid（还没验签），用于按用户回填 token_version 再验。"""
    try:
        uid_s, exp_s, _nonce, _sig = token.split(".")
        if int(exp_s) < int(time.time()):
            return None
        return int(uid_s)
    except (ValueError, AttributeError):
        return None


def verify_pending(token: str, user_id: int, token_version: int) -> str | None:
    """校验票据，通过返回 nonce（调用方用它做一次性消费）；否则 None。"""
    try:
        uid_s, exp_s, nonce, sig = token.split(".")
        uid, exp = int(uid_s), int(exp_s)
    except (ValueError, AttributeError):
        return None
    if uid != user_id or exp < int(time.time()):
        return None
    if not _sig_equal(_sign(_pending_raw(uid, exp, nonce, token_version)), sig):
        return None
    return nonce


# --------------------------------------------------------------------------- #
# 第三方登录（OAuth）的 state
# --------------------------------------------------------------------------- #
_SAFE_NEXT_MAX = 300


def safe_next(path: str | None) -> str:
    """只放行站内相对路径：`//evil.com`、`https://evil.com` 一律回首页。

    OAuth 回调的最后一步是 302，任由 `next` 带外站地址就成了开放重定向。
    """
    text = (path or "").strip()
    if not text.startswith("/") or text.startswith("//"):
        return "/"
    # 反斜杠在 WHATWG URL 里等同于斜杠：/\evil.com 会被解析成 //evil.com
    if len(text) > _SAFE_NEXT_MAX or "\\" in text or "\n" in text or "\r" in text:
        return "/"
    return text


def _oauth_state_raw(
    provider: str, mode: str, uid: int, exp: int, nonce: str, next_b64: str
) -> bytes:
    return f"oauth:{provider}:{mode}:{uid}:{exp}:{nonce}:{next_b64}".encode()


def sign_oauth_state(
    provider: str,
    mode: str = "login",
    uid: int = 0,
    next_path: str = "/",
    ttl: int = 600,
) -> str:
    """签发 OAuth `state`（防 CSRF + 记住回来之后去哪）。

    同时把 `mode`（登录 / 绑定）和 `uid` 签进去，回调就不必再信 URL 上的参数：
    改一个字节签名就对不上。`next` 编码进签名，也不需要额外 Cookie。
    """
    exp = int(time.time()) + ttl
    nonce = secrets.token_urlsafe(9)
    next_b64 = _b64e(safe_next(next_path).encode())
    sig = _sign(_oauth_state_raw(provider, mode, uid, exp, nonce, next_b64))
    return f"{provider}.{mode}.{uid}.{exp}.{nonce}.{next_b64}.{sig}"


def verify_oauth_state(state: str) -> dict | None:
    """校验 state，返回 {provider, mode, uid, next}；无效/过期返回 None。"""
    try:
        provider, mode, uid_s, exp_s, nonce, next_b64, sig = state.split(".")
        uid, exp = int(uid_s), int(exp_s)
    except (ValueError, AttributeError):
        return None
    if exp < int(time.time()):
        return None
    raw = _oauth_state_raw(provider, mode, uid, exp, nonce, next_b64)
    if not _sig_equal(_sign(raw), sig):
        return None
    if mode not in {"login", "bind"}:
        return None
    try:
        target = _b64d(next_b64).decode()
    except (ValueError, UnicodeDecodeError):
        target = "/"
    return {"provider": provider, "mode": mode, "uid": uid, "next": safe_next(target)}


# --------------------------------------------------------------------------- #
# 请求来源 / IP
# --------------------------------------------------------------------------- #
async def read_body_limited(request: Request, limit: int) -> bytes:
    """读请求体并限制上限。

    直接 `await request.body()` 会先把整个流读进内存再判断大小；chunked 请求
    没有 Content-Length，发个几 GB 的体就能把进程打爆。这里逐块累加，超了立刻 413。
    """
    declared = request.headers.get("content-length", "")
    if declared.isascii() and declared.isdigit() and int(declared) > limit:
        raise HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, "请求体过大")
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        if not chunk:
            continue
        total += len(chunk)
        if total > limit:
            raise HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, "请求体过大")
        chunks.append(chunk)
    return b"".join(chunks)


def client_ip(request: Request) -> str:
    """真实来源 IP：交给 uvicorn 的 ProxyHeadersMiddleware 解析。

    只有 `TRUSTED_PROXIES` 里的代理发来的 X-Forwarded-For 才会改写
    `request.client`；这里再自己读请求头的话，任何直连客户端都能伪造，
    登录限流、验证码限流、审计日志全会失真。
    """
    host = request.client.host if request.client else ""
    return (host or "")[:45]


def check_origin(request: Request) -> None:
    """写操作来源校验：比 CSRF token 简单，且对 fetch 天然友好。"""
    origin = request.headers.get("origin") or request.headers.get("referer")
    if not origin:
        # 部分原生客户端（WebDAV/RaiDrive）不发 Origin，交给其它机制兜底
        return
    # 沙箱 iframe / 某些重定向会发 Origin: null；它的 netloc 为空，
    # 不能当「解析不出来就放行」处理。
    if origin.strip().lower() == "null":
        raise HTTPException(status.HTTP_403_FORBIDDEN, "来源校验失败")
    host = request.headers.get("host", "")
    origin_host = urlsplit(origin).netloc
    if not origin_host:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "来源校验失败")
    # 反向代理会改写 Host，SITE_URL 里配置的域名同样算合法来源
    allowed = {h for h in (host, settings.site_netloc, urlsplit(settings.public_base).netloc) if h}
    if origin_host not in allowed:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "来源校验失败")


# --------------------------------------------------------------------------- #
# 名称校验
# --------------------------------------------------------------------------- #
_USERNAME_RE = re.compile(r"^[\w\u4e00-\u9fa5.-]{4,32}$")
_ILLEGAL_NAME_CHARS = set('/\\:*?"<>|\0\n\r\t')
_RESERVED_NAMES = {"CON", "PRN", "AUX", "NUL"} | {f"COM{i}" for i in range(1, 10)} | {
    f"LPT{i}" for i in range(1, 10)
}


def username_problem(username: str) -> str | None:
    if len(username) < 4:
        return "用户名至少 4 个字符"
    if not _USERNAME_RE.match(username):
        return "用户名 4-32 位，仅支持中英文、数字、下划线、点、连字符"
    return None


# 只做「看起来像邮箱」的宽松校验：真正的有效性靠验证码证明
_EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-]{1,64}@[A-Za-z0-9\-]{1,63}(\.[A-Za-z0-9\-]{1,63})+$")


def normalize_email(email: str) -> str:
    return (email or "").strip().lower()


def email_problem(email: str) -> str | None:
    email = normalize_email(email)
    if not email:
        return None  # 邮箱是可选的
    if len(email) > 254:
        return "邮箱地址过长"
    if not _EMAIL_RE.match(email):
        return "邮箱格式不正确"
    return None


def normalize_name(name: str) -> str:
    """文件名只做展示，永不参与磁盘路径拼接；这里仍拒绝危险字符以便 WebDAV 兼容。"""
    name = (name or "").strip().strip(".")
    if not name:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "名称不能为空")
    if len(name) > 255:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "名称过长（上限 255 字符）")
    if _ILLEGAL_NAME_CHARS & set(name):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, '名称不能包含 \\ / : * ? " < > | 等字符')
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in name):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "名称不能包含控制字符")
    if name.split(".")[0].upper() in _RESERVED_NAMES:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "该名称是系统保留名")
    return name
