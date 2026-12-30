# -*- coding: utf-8 -*-
"""人机验证（内置图形码 / reCAPTCHA v2 / v3 / Turnstile）与后台个人资料回归。

覆盖：
  A. 后台个人资料：昵称/简介校验与持久化、头像上传/读取/移除、审计 admin_id
  B. 后台人机验证配置：仅超管可读写、Secret 加密落库且接口只回掩码、缺密钥拒绝启用
  C. 外部服务商：reCAPTCHA v2 复选框 token、reCAPTCHA v3 分数/action 校验、
     Cloudflare Turnstile，验证请求参数与失败分支
  D. 切回内置图形码后 /api/auth/captcha 恢复签发 SVG
  E. 普通管理员不能读取/修改人机验证配置

    ./.venv/Scripts/python.exe scripts/human_verify_smoke.py
"""

from __future__ import annotations

import http.cookiejar
import http.server
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="cloudnetp-humanverify-")).resolve()
os.environ.update(
    DATABASE_URL=f"sqlite:///{(TMP / 'hv.db').as_posix()}",
    STORAGE_DIR=str(TMP / "storage"),
    DB_FALLBACK_ENABLED="0",
    DB_PROBE_INTERVAL="0",
    DB_MIRROR_INTERVAL="0",
    SECRET_KEY="human-verify-smoke-secret",
)
sys.path.insert(0, str(ROOT))

PASS = FAIL = 0
MOCK_CALLS: list[dict] = []


def check(label: str, ok: bool, extra: str = "") -> None:
    global PASS, FAIL
    if ok:
        PASS += 1
        print(f"  OK   {label} {extra}")
    else:
        FAIL += 1
        print(f"  FAIL {label} {extra}")


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class MockVerifyHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *_args):  # noqa: D401 - 静默日志
        return

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length).decode("utf-8", "replace")
        form = {k: v[0] for k, v in urllib.parse.parse_qs(raw).items()}
        call = {"path": self.path, **form}
        MOCK_CALLS.append(call)
        secret = form.get("secret", "")
        token = form.get("response", "")
        if self.path == "/recaptcha":
            if secret == "rec-v3-secret":
                table = {
                    "v3-register": {"success": True, "score": 0.9, "action": "register"},
                    "v3-login": {"success": True, "score": 0.9, "action": "login"},
                    "v3-password": {"success": True, "score": 0.9, "action": "password"},
                    "v3-twofactor": {"success": True, "score": 0.9, "action": "twofactor"},
                    "v3-low": {"success": True, "score": 0.2, "action": "register"},
                    "v3-action": {"success": True, "score": 0.9, "action": "login"},
                }
                body = table.get(token, {"success": False, "error-codes": ["invalid-input-response"]})
            else:
                ok = secret == "rec-v2-secret" and token == "v2-ok"
                body = {"success": ok}
        elif self.path == "/turnstile":
            ok = secret == "ts-secret" and token == "ts-ok"
            body = {"success": ok}
        else:
            body = {"success": False}
        payload = json.dumps(body).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


class Client:
    def __init__(self, base: str):
        self.base = base
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.jar),
            urllib.request.ProxyHandler({}),
        )

    def _send(self, req: urllib.request.Request):
        try:
            with self.opener.open(req, timeout=20) as resp:
                raw = resp.read().decode()
                return resp.status, (json.loads(raw) if raw else None), resp
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode()
            try:
                parsed = json.loads(raw) if raw else None
            except json.JSONDecodeError:
                parsed = raw
            return exc.code, parsed, exc

    def call(self, method: str, path: str, body: dict | None = None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method)
        req.add_header("Content-Type", "application/json")
        req.add_header("Origin", self.base)
        status, parsed, _ = self._send(req)
        return status, parsed

    def raw(self, method: str, path: str, body: bytes, content_type: str = "image/png"):
        req = urllib.request.Request(self.base + path, data=body, method=method)
        req.add_header("Content-Type", content_type)
        req.add_header("Origin", self.base)
        return self._send(req)

    def get_raw(self, path: str):
        req = urllib.request.Request(self.base + path, method="GET")
        req.add_header("Origin", self.base)
        try:
            with self.opener.open(req, timeout=20) as resp:
                return resp.status, resp.read(), resp.headers
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read(), exc.headers


def main() -> int:
    from sqlalchemy import select
    from app.db import SessionLocal, engine, ensure_schema
    from app.models import AdminAccount, SystemSetting

    ensure_schema(engine)

    mock = http.server.ThreadingHTTPServer(("127.0.0.1", 0), MockVerifyHandler)
    mock_port = mock.server_address[1]
    threading.Thread(target=mock.serve_forever, daemon=True).start()

    port = free_port()
    base = f"http://127.0.0.1:{port}"
    runner = TMP / "runner.py"
    runner.write_text(
        'import os, sys\n'
        'sys.path.insert(0, os.environ["ROOT"])\n'
        'import app.main as m, uvicorn\n'
        'uvicorn.run(m.app, host="127.0.0.1", port=int(os.environ["PORT"]), log_level="warning")\n',
        encoding="utf-8",
    )
    env = {
        **os.environ,
        "ROOT": str(ROOT),
        "PORT": str(port),
        "CLOUDNETP_RECAPTCHA_VERIFY_URL": f"http://127.0.0.1:{mock_port}/recaptcha",
        "CLOUDNETP_TURNSTILE_VERIFY_URL": f"http://127.0.0.1:{mock_port}/turnstile",
        "ADMIN_BOOTSTRAP_TOKEN": "HV-Smoke#Bootstrap",
    }
    log_path = TMP / "server.log"
    log_file = open(log_path, "w", encoding="utf-8", errors="replace")
    proc = subprocess.Popen(
        [sys.executable, str(runner)], env=env, stdout=log_file, stderr=subprocess.STDOUT
    )
    try:
        for _ in range(120):
            if proc.poll() is not None:
                print(log_path.read_text(encoding="utf-8", errors="replace")[-2000:])
                return 1
            try:
                urllib.request.urlopen(base + "/api/version", timeout=1)
                break
            except Exception:
                time.sleep(0.2)

        boss = Client(base)
        code, body = boss.call(
            "POST",
            "/api/admin/migration/complete",
            {"bootstrapToken": "HV-Smoke#Bootstrap", "newAdmin": {"username": "boss", "password": "BossPass123!"}},
        )
        check("创建站长并进入后台", code == 200 and body.get("admins", [{}])[0].get("isSuper") is True, str(body)[:120])
        code, body = boss.call("POST", "/api/admin/auth/login", {"username": "boss", "password": "BossPass123!"})
        check("站长登录", code == 200 and body.get("admin", {}).get("isSuper") is True, f"{code} {str(body)[:100]}")

        print("\n[A] 后台个人资料")
        code, body = boss.call(
            "PATCH", "/api/admin/me/profile", {"displayName": "  站长大人  ", "bio": "负责站点日常维护"}
        )
        admin = body.get("admin", {}) if isinstance(body, dict) else {}
        check(
            "保存昵称与简介",
            code == 200 and admin.get("displayName") == "站长大人" and admin.get("bio") == "负责站点日常维护",
            f"{code} {str(admin)[:140]}",
        )
        code, body = boss.call("GET", "/api/admin/auth/me")
        check(
            "刷新会话读到新资料",
            code == 200 and body.get("admin", {}).get("displayName") == "站长大人"
            and body.get("admin", {}).get("bio") == "负责站点日常维护",
            str(body.get("admin", {}).get("displayName")),
        )
        code, body = boss.call("PATCH", "/api/admin/me/profile", {"bio": "x" * 201})
        check("简介超过 200 字被拒", code == 400, f"{code} {body}")
        code, body = boss.call("PATCH", "/api/admin/me/profile", {"displayName": "bad\x01name"})
        check("昵称控制字符被拒", code == 400, f"{code} {body}")
        code, body = boss.call("PATCH", "/api/admin/me/profile", {"displayName": ""})
        check(
            "清空昵称回落用户名",
            code == 200 and body.get("admin", {}).get("displayName") == "boss",
            str(body.get("admin", {}).get("displayName")),
        )
        png = (ROOT / "static" / "assets" / "brand-avatar-256.png").read_bytes()
        code, body, _ = boss.raw("PUT", "/api/admin/me/avatar", png)
        avatar_url = (body or {}).get("admin", {}).get("avatarUrl") if isinstance(body, dict) else None
        check(
            "上传后台头像成功并返回管理员头像 URL",
            code == 200 and isinstance(avatar_url, str) and avatar_url.startswith("/api/admin/me/avatar/")
            and avatar_url.endswith(".webp"),
            f"{code} {avatar_url}",
        )
        code, raw_bytes, headers = boss.get_raw(avatar_url or "/api/admin/me/avatar/missing.webp")
        check(
            "后台头像可由管理员会话读取",
            code == 200 and (headers.get("Content-Type") or "").startswith("image/") and len(raw_bytes) > 0,
            f"{code} {headers.get('Content-Type')}",
        )
        code, body = boss.call("DELETE", "/api/admin/me/avatar")
        check("移除后台头像", code == 200 and body.get("admin", {}).get("avatarUrl") is None, f"{code} {body}")
        code, raw_bytes, _ = boss.get_raw(avatar_url or "/api/admin/me/avatar/missing.webp")
        check("移除后旧头像地址 404", code == 404, str(raw_bytes)[:80])
        with SessionLocal() as db:
            row = db.scalar(select(AdminAccount).where(AdminAccount.username == "boss"))
            check(
                "后台资料已落库",
                row is not None and row.bio == "负责站点日常维护" and row.avatar is None,
                f"{getattr(row, 'bio', None)} {getattr(row, 'avatar', None)}",
            )

        print("\n[B] 人机验证配置与凭据保护")
        code, body = boss.call("GET", "/api/admin/captcha")
        cfg = body.get("captcha", {}) if isinstance(body, dict) else {}
        check(
            "默认内置图形验证码",
            code == 200 and cfg.get("provider") == "builtin" and cfg.get("activeProvider") == "builtin"
            and cfg.get("ready") is True,
            f"{code} {str(cfg)[:160]}",
        )
        code, body = boss.call("PUT", "/api/admin/captcha", {"provider": "recaptcha_v2"})
        check("缺少站点密钥/密钥不能启用", code == 400 and "站点密钥" in str(body), f"{code} {body}")
        code, body = boss.call(
            "PUT",
            "/api/admin/captcha",
            {
                "provider": "recaptcha_v2",
                "recaptchaV2SiteKey": "rec-v2-site",
                "recaptchaV2Secret": "rec-v2-secret",
            },
        )
        cfg = body.get("captcha", {}) if isinstance(body, dict) else {}
        check(
            "保存 reCAPTCHA v2 配置",
            code == 200 and cfg.get("provider") == "recaptcha_v2" and cfg.get("activeProvider") == "recaptcha_v2"
            and cfg.get("hasRecaptchaV2Secret") is True and "rec-v2-secret" not in json.dumps(body),
            f"{code} {str(cfg)[:180]}",
        )
        check(
            "Secret 只回掩码",
            cfg.get("recaptchaV2SecretMask", "").startswith("…") and len(cfg.get("recaptchaV2SecretMask", "")) <= 6,
            str(cfg.get("recaptchaV2SecretMask")),
        )
        with SessionLocal() as db:
            stored = db.get(SystemSetting, "captcha_config")
            raw_store = stored.v if stored else ""
            check(
                "Secret 加密落库，不存明文",
                "rec-v2-secret" not in raw_store and "enc:" in raw_store,
                raw_store[:80],
            )
        code, body = boss.call("GET", "/api/auth/captcha")
        check(
            "登录页拿到公开配置（无 Secret）",
            code == 200 and body.get("provider") == "recaptcha_v2" and body.get("siteKey") == "rec-v2-site"
            and "secret" not in json.dumps(body).lower() and body.get("captchaId") == "",
            str(body)[:160],
        )

        code, body = boss.call(
            "POST", "/api/admin/admins", {"username": "helper", "password": "HelperPass123", "isSuper": False}
        )
        check("创建普通管理员", code == 200, str(body)[:80])
        helper = Client(base)
        code, body = helper.call(
            "POST", "/api/admin/auth/login", {"username": "helper", "password": "HelperPass123"}
        )
        check("普通管理员登录", code == 200, f"{code} {str(body)[:80]}")
        code, body = helper.call("GET", "/api/admin/captcha")
        check("普通管理员不能读取人机验证配置", code == 403, f"{code} {body}")
        code, body = helper.call("PUT", "/api/admin/captcha", {"provider": "builtin"})
        check("普通管理员不能修改人机验证配置", code == 403, f"{code} {body}")

        print("\n[C] reCAPTCHA v2 / v3 / Cloudflare Turnstile 核验")
        user = Client(base)
        MOCK_CALLS.clear()
        code, body = user.call(
            "POST",
            "/api/auth/register",
            {"username": "v2user", "password": "UserPass123", "agree": True},
        )
        check("v2 缺少 token 被拒", code == 400 and "请完成人机验证" in str(body), f"{code} {body}")
        code, body = user.call(
            "POST",
            "/api/auth/register",
            {
                "username": "v2user",
                "password": "UserPass123",
                "agree": True,
                "captchaToken": "v2-bad",
            },
        )
        check("v2 错误 token 被拒", code == 400 and "未通过" in str(body), f"{code} {body}")
        code, body = user.call(
            "POST",
            "/api/auth/register",
            {
                "username": "v2user",
                "password": "UserPass123",
                "agree": True,
                "captchaToken": "v2-ok",
            },
        )
        check("v2 正确 token 注册成功", code == 201, f"{code} {str(body)[:120]}")
        check(
            "v2 核验请求带上了 secret / token / remoteip",
            any(c.get("path") == "/recaptcha" and c.get("secret") == "rec-v2-secret"
                and c.get("response") == "v2-ok" and c.get("remoteip") for c in MOCK_CALLS),
            str(MOCK_CALLS[-1:] if MOCK_CALLS else []),
        )

        code, body = boss.call(
            "PUT",
            "/api/admin/captcha",
            {
                "provider": "recaptcha_v3",
                "recaptchaV3SiteKey": "rec-v3-site",
                "recaptchaV3Secret": "rec-v3-secret",
                "recaptchaV3Score": 0.7,
            },
        )
        cfg = body.get("captcha", {}) if isinstance(body, dict) else {}
        check(
            "保存 reCAPTCHA v3 配置与分数阈值",
            code == 200 and cfg.get("provider") == "recaptcha_v3"
            and cfg.get("recaptchaV3Score") == 0.7 and cfg.get("hasRecaptchaV3Secret") is True,
            f"{code} {str(cfg)[:160]}",
        )
        code, body = boss.call(
            "PUT", "/api/admin/captcha", {"provider": "recaptcha_v3", "recaptchaV3Score": 1.5}
        )
        check("分数阈值越界被拒", code == 400, f"{code} {body}")
        code, body = boss.call("GET", "/api/auth/captcha")
        check(
            "登录页拿到 reCAPTCHA v3 公开配置",
            code == 200 and body.get("provider") == "recaptcha_v3" and body.get("siteKey") == "rec-v3-site",
            str(body)[:120],
        )
        v3 = Client(base)
        code, body = v3.call(
            "POST",
            "/api/auth/register",
            {
                "username": "v3user",
                "password": "UserPass123",
                "agree": True,
                "captchaToken": "v3-register",
            },
        )
        check("v3 register action + 分数达标注册成功", code == 201, f"{code} {str(body)[:120]}")
        code, body = v3.call(
            "POST",
            "/api/auth/register",
            {
                "username": "v3low",
                "password": "UserPass123",
                "agree": True,
                "captchaToken": "v3-low",
            },
        )
        check("v3 低分被拒", code == 400 and "评分过低" in str(body), f"{code} {body}")
        code, body = v3.call(
            "POST",
            "/api/auth/register",
            {
                "username": "v3action",
                "password": "UserPass123",
                "agree": True,
                "captchaToken": "v3-action",
            },
        )
        check("v3 action 不匹配被拒", code == 400 and "校验失败" in str(body), f"{code} {body}")

        # 登录失败两次后要求人机验证，action=login
        login_cli = Client(base)
        for _ in range(2):
            code, body = login_cli.call(
                "POST", "/api/auth/login", {"username": "v3user", "password": "WrongPass123"}
            )
        check("连续失败后要求人机验证", code == 401 and body.get("needCaptcha") is True, f"{code} {body}")
        code, body = login_cli.call(
            "POST",
            "/api/auth/login",
            {
                "username": "v3user",
                "password": "UserPass123",
                "captchaToken": "v3-login",
            },
        )
        check("v3 login action 核验通过并登录", code == 200, f"{code} {str(body)[:100]}")

        # 改密 action=password（该账号未绑定邮箱，只需人机验证）
        code, body = login_cli.call(
            "PUT",
            "/api/me/password",
            {
                "old_password": "UserPass123",
                "new_password": "UserPass456",
                "captchaToken": "v3-password",
            },
        )
        check("v3 password action 核验通过并改密", code == 200, f"{code} {body}")
        code, body = login_cli.call(
            "PUT",
            "/api/me/2fa",
            {
                "enabled": False,
                "password": "UserPass456",
                "captchaToken": "v3-twofactor",
            },
        )
        check("v3 twofactor action 核验通过", code == 200, f"{code} {body}")

        code, body = boss.call(
            "PUT",
            "/api/admin/captcha",
            {
                "provider": "turnstile",
                "turnstileSiteKey": "ts-site",
                "turnstileSecret": "ts-secret",
            },
        )
        cfg = body.get("captcha", {}) if isinstance(body, dict) else {}
        check(
            "保存 Cloudflare Turnstile 配置",
            code == 200 and cfg.get("provider") == "turnstile" and cfg.get("activeProvider") == "turnstile"
            and cfg.get("hasTurnstileSecret") is True,
            f"{code} {str(cfg)[:160]}",
        )
        code, body = boss.call("GET", "/api/auth/captcha")
        check(
            "登录页拿到 Turnstile 公开配置",
            code == 200 and body.get("provider") == "turnstile" and body.get("siteKey") == "ts-site",
            str(body)[:120],
        )
        MOCK_CALLS.clear()
        ts = Client(base)
        code, body = ts.call(
            "POST",
            "/api/auth/register",
            {"username": "tsbad", "password": "UserPass123", "agree": True, "captchaToken": "ts-bad"},
        )
        check("Turnstile 错误 token 被拒", code == 400 and "未通过" in str(body), f"{code} {body}")
        code, body = ts.call(
            "POST",
            "/api/auth/register",
            {"username": "tsuser", "password": "UserPass123", "agree": True, "captchaToken": "ts-ok"},
        )
        check("Turnstile 正确 token 注册成功", code == 201, f"{code} {str(body)[:120]}")
        check(
            "Turnstile 核验请求带上了 secret / token",
            any(c.get("path") == "/turnstile" and c.get("secret") == "ts-secret"
                and c.get("response") == "ts-ok" for c in MOCK_CALLS),
            str(MOCK_CALLS[-1:] if MOCK_CALLS else []),
        )

        print("\n[D] 切回内置图形验证码")
        code, body = boss.call("PUT", "/api/admin/captcha", {"provider": "builtin"})
        check(
            "切回内置图形码",
            code == 200 and body.get("captcha", {}).get("provider") == "builtin"
            and body.get("captcha", {}).get("activeProvider") == "builtin",
            f"{code} {body}",
        )
        code, body = boss.call("GET", "/api/auth/captcha")
        check(
            "内置模式重新签发 SVG 图片",
            code == 200 and body.get("provider") == "builtin" and body.get("captchaId")
            and str(body.get("image", "")).startswith("data:image/svg+xml;base64,"),
            f"{code} {str(body)[:100]}",
        )
        code, body = boss.call("PUT", "/api/admin/captcha", {"provider": "hcaptcha"})
        check("不支持的服务商被拒", code == 400, f"{code} {body}")

        code, body = boss.call("GET", "/api/admin/logs?action=admin_profile_update&pageSize=5")
        item = (body.get("items") or [{}])[0] if isinstance(body, dict) else {}
        check(
            "个人资料修改写入审计并带 admin_id",
            code == 200 and item.get("adminId") == 1 and item.get("username") == "boss",
            str(item)[:140],
        )
        code, body = boss.call("GET", "/api/admin/logs?action=admin_captcha_save&pageSize=5")
        check(
            "人机验证设置修改写入审计",
            code == 200 and (body.get("total", 0) >= 1),
            str(body.get("total") if isinstance(body, dict) else body),
        )
    finally:
        mock.shutdown()
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        log_file.close()

    print(f"\n===== {PASS} 通过 / {FAIL} 失败 =====")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
