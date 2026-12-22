"""WebAuthn 的 challenge 缓存（一次一用）。

单实例默认仍走进程内存（由 shared_state 统一管理）；多实例或
SHARED_STATE_BACKEND=db 时落 runtime_state 表，A 实例发 challenge、B 实例验签
也能取到同一份；pop 是原子取出并删除，并发重放只有一个请求能拿到值。

注册（reg）与登录断言（auth）用不同命名空间，互相顶不掉。
"""

from __future__ import annotations

import base64
import secrets

from . import shared_state

CHALLENGE_TTL = 300
_PREFIX = "chal:"


def _name(kind: str, user_id: int | None, nonce: str) -> str:
    who = "key" if user_id is None else str(int(user_id))
    return f"{_PREFIX}{kind}|{who}|{(nonce or '').strip()}"


def _enc(challenge: bytes) -> str:
    return base64.b64encode(challenge or b"").decode("ascii")


def _dec(raw: object) -> bytes | None:
    if not isinstance(raw, dict):
        return None
    try:
        return base64.b64decode(str(raw.get("v") or ""), validate=True)
    except (ValueError, TypeError):
        return None


def put(kind: str, user_id: int, challenge: bytes) -> str:
    """存下 challenge，返回给前端的 nonce（放进 options 响应里带回）。"""
    nonce = secrets.token_urlsafe(12)
    shared_state.set_json(_name(kind, user_id, nonce), {"v": _enc(challenge)}, CHALLENGE_TTL)
    return nonce


def pop(kind: str, user_id: int, nonce: str) -> bytes | None:
    """取出并销毁。取不到（过期/伪造/已用）返回 None。"""
    raw = shared_state.pop_json(_name(kind, user_id, nonce))
    return _dec(raw)


def put_key(kind: str, challenge: bytes) -> str:
    """不绑定用户的 challenge：免密通行密钥登录时，断言前还不知道是谁。"""
    nonce = secrets.token_urlsafe(12)
    shared_state.set_json(_name(kind, None, nonce), {"v": _enc(challenge)}, CHALLENGE_TTL)
    return nonce


def pop_key(kind: str, nonce: str) -> bytes | None:
    raw = shared_state.pop_json(_name(kind, None, nonce))
    return _dec(raw)


def reset() -> None:
    """清空（测试用）。"""
    shared_state.clear_prefix(_PREFIX)
