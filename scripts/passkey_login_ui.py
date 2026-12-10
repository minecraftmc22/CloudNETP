# -*- coding: utf-8 -*-
"""通行密钥免密登录回归：已添加 passkey 的账号不输密码，直接在登录页登录。

临时库 + 单端口实例 + Chrome 虚拟认证器：
  1. 设置页添加一个 resident passkey
  2. 清 Cookie 回登录页：出现「使用通行密钥登录」
  3. 填账号点击 → 进网盘（不需要密码）
  4. 清 Cookie 回登录页：账号留空点击 → 可发现凭据也能登录
  5. 错误账号不弹窗、给出提示

    ./.venv/Scripts/python.exe scripts/passkey_login_ui.py
"""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PY = ROOT / ".venv" / "Scripts" / "python.exe"
CHROME = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
OUT = Path(tempfile.gettempdir()) / "cloudnetp_shots"
OUT.mkdir(exist_ok=True)
urllib.request.install_opener(urllib.request.build_opener(urllib.request.ProxyHandler({})))

PASS = FAIL = 0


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


def wait_up(base: str, proc: subprocess.Popen, log_path: Path) -> bool:
    for _ in range(120):
        if proc.poll() is not None:
            return False
        try:
            with urllib.request.urlopen(f"{base}/api/version", timeout=2) as resp:
                if resp.status == 200:
                    return True
        except Exception:
            time.sleep(0.5)
    print(log_path.read_text(encoding="utf-8", errors="replace")[-2000:])
    return False


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="cloudnetp-passkey-")).resolve()
    db = tmp / "ui.db"
    shutil.copy(ROOT / "dev.db", db)
    os.environ["DATABASE_URL"] = f"sqlite:///{db.as_posix()}"
    os.environ["STORAGE_DIR"] = str(tmp / "storage")
    os.environ["DB_FALLBACK_ENABLED"] = "0"
    os.environ["DB_PROBE_INTERVAL"] = "0"
    os.environ["DB_MIRROR_INTERVAL"] = "0"

    sys.path.insert(0, str(ROOT))
    from app.config import settings
    from app.db import SessionLocal, engine, ensure_schema
    from app.models import User, utcnow
    from app.security import create_token, hash_password

    ensure_schema(engine)
    username = "pkuser"
    password = "Passw0rd!2024"
    with SessionLocal() as s:
        user = User(
            username=username,
            password_hash=hash_password(password),
            created_at=utcnow(),
        )
        s.add(user)
        s.commit()
        uid, ver = user.id, user.token_version
    token = create_token(uid, ver)

    port = free_port()
    # 用 localhost 而不是 127.0.0.1：WebAuthn 不接受 IP 作为 RP ID
    base = f"http://localhost:{port}"
    env = os.environ.copy()
    env.update(
        {
            "PORT": str(port),
            "ADMIN_PORT": "0",
            "HOST": "127.0.0.1",
            "RELOAD": "false",
            "DB_FALLBACK_ENABLED": "0",
            "DB_PROBE_INTERVAL": "0",
            "DB_MIRROR_INTERVAL": "0",
            "SECRET_KEY": settings.SECRET_KEY,
        }
    )
    log_path = tmp / "server.log"
    log_file = open(log_path, "w", encoding="utf-8", errors="replace")
    proc = subprocess.Popen(
        [str(PY), "run.py"], cwd=str(ROOT), env=env, stdout=log_file, stderr=subprocess.STDOUT
    )

    try:
        if not wait_up(base, proc, log_path):
            print(log_path.read_text(encoding="utf-8", errors="replace")[-2500:])
            return 1
        check("隔离实例已启动", True, base)

        from playwright.sync_api import sync_playwright

        errors: list[str] = []
        with sync_playwright() as p:
            try:
                browser = p.chromium.launch(channel="chrome", headless=True)
            except Exception:
                browser = p.chromium.launch(executable_path=CHROME, headless=True)
            ctx = browser.new_context(viewport={"width": 1280, "height": 900})
            ctx.add_cookies(
                [{"name": settings.COOKIE_NAME, "value": token, "url": base}]
            )
            page = ctx.new_page()
            page.on("pageerror", lambda exc: errors.append(str(exc)))

            # 虚拟认证器：无头浏览器里也能走完 WebAuthn
            cdp = ctx.new_cdp_session(page)
            cdp.send("WebAuthn.enable")
            cdp.send(
                "WebAuthn.addVirtualAuthenticator",
                {
                    "options": {
                        "protocol": "ctap2",
                        "transport": "internal",
                        "hasResidentKey": True,
                        "hasUserVerification": True,
                        "isUserVerified": True,
                        "automaticPresenceSimulation": True,
                    }
                },
            )

            print("\n[A] 设置页添加通行密钥")
            page.goto(f"{base}/#/settings", wait_until="domcontentloaded")
            page.wait_for_selector('[data-settings-tab="account"]', timeout=25000)
            page.click('[data-settings-tab="account"]')
            page.wait_for_selector('[data-card="passkeys"]', timeout=20000)
            page.wait_for_timeout(500)
            page.click('[data-act="passkey-add"]')
            page.fill("[data-passkey-label]", "测试密钥")
            page.fill("[data-passkey-password]", password)
            page.click('[data-act="passkey-create"]')
            page.wait_for_selector(".passkey-item", timeout=25000)
            check("通行密钥已添加", page.locator(".passkey-item").count() == 1)

            print("\n[B] 免密登录（带账号）")
            ctx.clear_cookies()
            page.goto(base, wait_until="domcontentloaded")
            page.wait_for_selector(".auth-card", timeout=25000)
            page.wait_for_selector("[data-passkey-login]", timeout=10000)
            check("登录页出现通行密钥按钮", page.locator("[data-passkey-login]").is_visible())
            page.fill('input[name="account"]', username)
            page.click("[data-passkey-login]")
            page.wait_for_selector("#shell:not([hidden])", timeout=25000)
            page.wait_for_timeout(500)
            check("免密登录进入网盘", page.locator("#shell").is_visible())
            page.screenshot(path=str(OUT / "passkey_login_username.png"))

            print("\n[C] 免密登录（无用户名 / 可发现凭据）")
            ctx.clear_cookies()
            page.goto(base, wait_until="domcontentloaded")
            page.wait_for_selector("[data-passkey-login]", timeout=25000)
            page.click("[data-passkey-login]")
            page.wait_for_selector("#shell:not([hidden])", timeout=25000)
            check("无用户名也能用可发现凭据登录", page.locator("#shell").is_visible())
            page.screenshot(path=str(OUT / "passkey_login_discoverable.png"))

            print("\n[D] 错误账号")
            ctx.clear_cookies()
            page.goto(base, wait_until="domcontentloaded")
            page.wait_for_selector("[data-passkey-login]", timeout=25000)
            page.fill('input[name="account"]', "nobody-here")
            page.click("[data-passkey-login]")
            page.wait_for_timeout(1500)
            check("错误账号不会进入应用", not page.locator("#shell").is_visible())
            msg = (page.text_content("[data-msg]") or "").strip()
            check("错误账号有提示", bool(msg), msg[:80])
            ctx.close()
            browser.close()

        print("\n[E] 控制台")
        check("没有 JS 报错", not errors, str(errors[:3]))

    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        log_file.close()
        shutil.rmtree(tmp, ignore_errors=True)

    print(f"\n===== {PASS} 通过 / {FAIL} 失败 =====")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
