# -*- coding: utf-8 -*-
"""第三方账号绑定回归：必须先用账号密码换短期证明，且不写第三方邮箱。

攻击链（审计发现）：偷到会话 Cookie → 直接走 ``start?mode=bind`` 绑上攻击者的
GitHub → 用 GitHub 登录长期接管；旧实现还会把第三方的「已验证邮箱」写进受害者账号。

  A. 绑定前必须验证当前账号密码，正确后签发 5 分钟证明
  B. 没有证明 / 伪造证明不能发起绑定，带证明才跳上游
  C. 绑定只写 provider ID，不覆盖账号邮箱、不置 email_verified

跑法：
    ./.venv/Scripts/python.exe scripts/oauth_bind_smoke.py
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

_TMP = Path(tempfile.mkdtemp(prefix="cloudnetp-oauth-bind-"))
os.environ.update(
    DATABASE_URL=f"sqlite:///{(_TMP / 'bind.db').as_posix()}",
    STORAGE_DIR=str(_TMP / "storage"),
    DB_FALLBACK_ENABLED="0",
    DB_PROBE_INTERVAL="0",
    DB_MIRROR_INTERVAL="0",
    SECRET_KEY="smoke-secret-key-for-oauth-bind",
)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi import HTTPException  # noqa: E402
from starlette.requests import Request  # noqa: E402

from app import oauth_config, oauth_service  # noqa: E402
from app.config import settings  # noqa: E402
from app.db import SessionLocal, engine, ensure_schema  # noqa: E402
from app.models import User, utcnow  # noqa: E402
from app.routers import oauth as oauth_router  # noqa: E402
from app.schemas import OAuthBindIn  # noqa: E402
from app.security import create_token, hash_password, verify_resource  # noqa: E402

PASS = FAIL = 0


def check(name: str, ok: bool, extra: object = "") -> None:
    global PASS, FAIL
    if ok:
        PASS += 1
        print(f"  OK   {name} {extra}")
    else:
        FAIL += 1
        print(f"  FAIL {name}  ({extra})")


def req(cookie: str = "", method: str = "GET", path: str = "/") -> Request:
    headers = []
    if cookie:
        headers.append((b"cookie", f"{settings.COOKIE_NAME}={cookie}".encode()))
    return Request(
        {
            "type": "http",
            "method": method,
            "path": path,
            "headers": headers,
            "query_string": b"",
            "client": ("127.0.0.1", 12345),
            "scheme": "http",
            "server": ("127.0.0.1", 8000),
        }
    )


def main() -> int:
    ensure_schema(engine)
    with SessionLocal() as db:
        user = User(
            username="oauthvictim",
            password_hash=hash_password("Passw0rd!2024"),
            created_at=utcnow(),
        )
        db.add(user)
        db.commit()
        db.refresh(user)
        request = req(create_token(user.id, user.token_version))

        orig_ready, orig_auth = oauth_config.provider_ready, oauth_service.authorize_url
        oauth_config.provider_ready = lambda cfg, provider: True
        oauth_service.authorize_url = (
            lambda provider, cfg, state, base=None: f"https://accounts.example/authorize?state={state}"
        )
        try:
            print("\n[A] 绑定前验证账号密码")
            try:
                oauth_router.oauth_bind_prepare(
                    "google", OAuthBindIn(password="wrong-pass"), request, user=user
                )
                check("错误密码被拒", False)
            except HTTPException as exc:
                check("错误密码被拒", exc.status_code == 403, exc.status_code)
            data = oauth_router.oauth_bind_prepare(
                "google", OAuthBindIn(password="Passw0rd!2024"), request, user=user
            )
            url = str(data.get("url") or "")
            check("正确密码返回绑定地址", "mode=bind" in url and "proof=" in url, url[:80])
            proof = parse_qs(urlsplit(url).query).get("proof", [""])[0]
            check("证明有效", verify_resource("oauth-bind", user.id, proof, "google"))

            print("\n[B] 没有证明不能发起绑定")
            res = oauth_router.oauth_start("google", request, mode="bind", proof="", db=db)
            check(
                "无证明回错误页",
                res.status_code == 302 and "oauth_error=state" in res.headers.get("location", ""),
                res.headers.get("location"),
            )
            res = oauth_router.oauth_start("google", request, mode="bind", proof="forged.1", db=db)
            check(
                "伪造证明被拒",
                "oauth_error=state" in res.headers.get("location", ""),
                res.headers.get("location"),
            )
            res = oauth_router.oauth_start("google", request, mode="bind", proof=proof, db=db)
            check(
                "带证明才跳上游",
                res.status_code == 302
                and res.headers.get("location", "").startswith("https://accounts.example/"),
                res.headers.get("location"),
            )

            print("\n[C] 绑定不写第三方邮箱")
            ident = {
                "subject": "attacker-gh-1001",
                "email": "attacker@example.com",
                "emailVerified": True,
                "nickname": "attacker",
            }
            resp = oauth_router._bind("google", ident, {"uid": user.id}, request, db)
            check("绑定成功回设置页", resp.status_code == 302, resp.status_code)
            db.expire_all()
            fresh = db.get(User, user.id)
            check("provider ID 已写入", fresh.oauth_google == "attacker-gh-1001", fresh.oauth_google)
            check("账号邮箱没被第三方覆盖", not fresh.email, fresh.email)
            check("邮箱也没被置为已验证", not fresh.email_verified, fresh.email_verified)
        finally:
            oauth_config.provider_ready = orig_ready
            oauth_service.authorize_url = orig_auth

    print(f"\n结果：{PASS} 通过，{FAIL} 失败")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())