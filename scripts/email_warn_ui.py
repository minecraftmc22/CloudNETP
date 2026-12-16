# -*- coding: utf-8 -*-
"""账号 → 邮箱「未验证」红字提醒 + 「去验证」按钮的界面回归（Playwright）。

起临时实例（复制 dev.db，图形码放行、验证码发信写日志），然后：
已验证 / 未验证 / 未绑定三种状态下的显示，点「去验证」走完密码 + 验证码。

    ./.venv/Scripts/python.exe scripts/email_warn_ui.py
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
VENV_PY = ROOT / ".venv" / "Scripts" / "python.exe"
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


# Chrome 禁止访问的端口（ERR_UNSAFE_PORT）：随机端口偶尔会撞上 6000 这类保留口，
# 撞上时 Playwright 连页面导航都进不去，换一个重取即可。
UNSAFE_PORTS = {
    1, 7, 9, 11, 13, 15, 17, 19, 20, 21, 22, 23, 25, 37, 42, 43, 53, 69, 77, 79, 87,
    95, 101, 102, 103, 104, 109, 110, 111, 113, 115, 117, 119, 123, 135, 137, 139,
    143, 161, 179, 389, 427, 465, 512, 513, 514, 515, 526, 530, 531, 532, 540, 548,
    554, 556, 563, 587, 601, 636, 989, 990, 993, 995, 1719, 1720, 1723, 2049, 3659,
    4045, 5060, 5061, 6000, 6566, 6665, 6666, 6667, 6668, 6669, 6697, 10080,
}


def free_port() -> int:
    for _ in range(50):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = int(sock.getsockname()[1])
        if port not in UNSAFE_PORTS:
            return port
    return 0


RUNNER = r"""
import json, os, sys
sys.path.insert(0, os.environ["SMOKE_ROOT"])
from app import captcha, email_code
captcha.verify = lambda *a, **k: (True, "")
LOG = os.environ["SMOKE_CODE_LOG"]

def fake_deliver(to, scene, code):
    with open(LOG, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"to": to, "scene": scene, "code": code}) + "\n")

email_code.deliver = fake_deliver
import app.main as m
import uvicorn
uvicorn.run(m.app, host="127.0.0.1", port=int(os.environ["SMOKE_PORT"]), log_level="warning")
"""


def wait_http(base: str, proc: subprocess.Popen) -> bool:
    for _ in range(120):
        if proc.poll() is not None:
            return False
        try:
            with urllib.request.urlopen(f"{base}/api/meta", timeout=5) as res:
                if res.status == 200:
                    return True
        except Exception:
            pass
        time.sleep(0.5)
    return False


def last_code(log_path: Path, scene: str) -> str:
    code = ""
    for line in log_path.read_text(encoding="utf-8").splitlines():
        item = json.loads(line)
        if item.get("scene") == scene:
            code = str(item.get("code", ""))
    return code


def set_verified(db_path: Path, username: str, verified: bool, drop_email: bool = False) -> None:
    con = sqlite3.connect(db_path)
    if drop_email:
        con.execute("UPDATE users SET email=NULL, email_verified=0 WHERE username=?", (username,))
    else:
        con.execute(
            "UPDATE users SET email_verified=? WHERE username=?", (1 if verified else 0, username)
        )
    con.commit()
    con.close()


def main() -> int:
    from playwright.sync_api import sync_playwright

    work = Path(tempfile.mkdtemp(prefix="cloudnetp-emailwarn-"))
    db_path = work / "test.db"
    shutil.copy(ROOT / "dev.db", db_path)
    code_log = work / "codes.jsonl"
    port = free_port()
    base = f"http://localhost:{port}"
    runner = work / "runner.py"
    runner.write_text(RUNNER, encoding="utf-8")

    env = {
        **os.environ,
        "SMOKE_ROOT": str(ROOT),
        "SMOKE_PORT": str(port),
        "SMOKE_CODE_LOG": str(code_log),
        "DATABASE_URL": f"sqlite:///{db_path.as_posix()}",
        "STORAGE_DIR": str(work / "storage"),
        "SECRET_KEY": "smoke-secret-key-for-email-warn",
        "DB_FALLBACK_ENABLED": "false",
        # 邮件「参数齐备」就够 ready() 为真，不会真发信（deliver 已被替换成写日志）
        "MAIL_ENABLED": "true",
        "MAIL_PROVIDER": "smtp",
        "MAIL_HOST": "smtp.example.test",
        "MAIL_PORT": "465",
        "MAIL_FROM": "no-reply@example.test",
        "MAIL_SMTP_SECURITY": "ssl",
    }

    log_path = work / "server.log"
    log_file = open(log_path, "w", encoding="utf-8")
    proc = subprocess.Popen(
        [str(VENV_PY), str(runner)],
        cwd=str(ROOT),
        env=env,
        stdout=log_file,
        stderr=subprocess.STDOUT,
    )

    try:
        if not wait_http(base, proc):
            print(log_path.read_text(encoding="utf-8")[-3000:])
            return 1

        stamp = str(int(time.time()))[-6:]
        username = f"ew{stamp}"
        email = f"ew{stamp}@example.com"
        password = "abc12345"

        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            ctx = browser.new_context(viewport={"width": 1280, "height": 900})
            api = ctx.request
            r = api.post(f"{base}/api/auth/email/code", data={"scene": "register", "target": email})
            check("注册发码", r.ok, str(r.status))
            code = last_code(code_log, "register")
            r = api.post(
                f"{base}/api/auth/register",
                data={
                    "username": username,
                    "password": password,
                    "email": email,
                    "emailCode": code,
                    "captchaId": "",
                    "captcha": "0000",
                    "agree": True,
                },
            )
            check("注册成功（邮箱已验证）", r.ok, str(r.status) + " " + r.text()[:120])

            # 新注册用户登录会先弹新手教程，遮罩会挡住设置页：本脚本不测教程，直接标成已看过
            con = sqlite3.connect(db_path)
            con.execute(
                "UPDATE user_settings SET tutorial_done = 1 WHERE user_id = "
                "(SELECT id FROM users WHERE username = ?)",
                (username,),
            )
            con.commit()
            con.close()

            page = ctx.new_page()
            page.add_init_script(
                "document.addEventListener('DOMContentLoaded', () => {"
                "  const s = document.createElement('style');"
                "  s.textContent = '#mascot{display:none!important}';"
                "  document.head.appendChild(s);"
                "});"
            )
            errors: list[str] = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            page.on(
                "console",
                lambda msg: errors.append(msg.text) if msg.type == "error" else None,
            )

            def open_account(width: int = 1280) -> None:
                page.set_viewport_size({"width": width, "height": 900})
                # 先回首页让 app 完成登录判断：直接进 #/settings 时偶尔会先撞一次 401 停在登录页
                page.goto(base, wait_until="domcontentloaded")
                page.wait_for_timeout(1200)
                page.goto(f"{base}/#/settings", wait_until="domcontentloaded")
                # 只改 hash 是同文档导航、不会重新拉 /api/me，必须真刷一次才能读到改过的库
                page.reload(wait_until="domcontentloaded")
                try:
                    page.wait_for_selector('[data-settings-tab="account"]', timeout=15000)
                except Exception:
                    page.screenshot(path=str(OUT / "email-warn-debug.png"))
                    print("  DEBUG url:", page.url)
                    print("  DEBUG body:", page.inner_text("body")[:400].replace("\n", " | "))
                    print("  DEBUG errors:", errors[:5])
                    raise
                page.click('[data-settings-tab="account"]')
                page.wait_for_selector("[data-email-desc]", timeout=10000)

            # 1. 已验证：不显示红字
            set_verified(db_path, username, True)
            open_account()
            page.wait_for_timeout(400)
            check("已验证时隐藏红字提醒", page.is_hidden("[data-email-warn]"))
            check(
                "已验证描述含「可用于登录」",
                "可用于登录" in page.inner_text("[data-email-desc]"),
                page.inner_text("[data-email-desc]"),
            )

            # 2. 未验证：红字可见、颜色是 danger
            set_verified(db_path, username, False)
            open_account()
            page.wait_for_timeout(400)
            warn = page.locator("[data-email-warn]")
            check("未验证时显示红字提醒", warn.is_visible())
            color = warn.evaluate("el => getComputedStyle(el).color")
            check("提醒是红色", color in ("rgb(229, 72, 77)", "rgb(255, 99, 105)"), color)
            text = page.inner_text("[data-email-warn]")
            check("提醒文案提到 未验证/两步验证", "未验证" in text and "两步验证" in text, text)
            check("描述行不再重复「（未验证）」", "（未验证）" not in page.inner_text("[data-email-desc]"))
            check("换绑按钮仍在", page.inner_text('[data-act="email"]').strip() == "换绑")

            verify_btn = page.locator('[data-act="email-verify"]')
            check("红字旁显示「去验证」", verify_btn.is_visible(), verify_btn.inner_text().strip())

            # 点「去验证」应直接打开邮箱弹窗并停在密码步
            verify_btn.click()
            page.wait_for_selector(".dialog [data-ed-password]", timeout=8000)
            check("点去验证打开邮箱弹窗", page.is_visible(".dialog [data-ed-password]"))
            page.fill(".dialog [data-ed-password]", password)
            page.click(".dialog [data-act='ok']")
            page.wait_for_selector(".dialog [data-ed-step='code']:not([hidden])", timeout=8000)
            check(
                "邮箱已预填当前地址",
                page.input_value(".dialog [data-ed-address]") == email,
                page.input_value(".dialog [data-ed-address]"),
            )
            page.click(".dialog [data-act='cancel']")
            page.wait_for_timeout(400)
            check("取消后弹窗关闭", page.is_hidden(".dialog [data-ed-password]"))

            size = page.evaluate(
                "() => { const r = document.querySelector('[data-email-warn]').getBoundingClientRect();"
                " return {w: r.width, h: r.height}; }"
            )
            check("提醒行有高度", size["h"] > 10, f'{size}')
            overflow = page.evaluate(
                "() => document.querySelector('[data-email-warn]').scrollWidth -"
                " document.querySelector('[data-email-warn]').clientWidth"
            )
            check("桌面无横向溢出", overflow <= 1, str(overflow))

            page.screenshot(path=str(OUT / "email-warn-desk.png"), full_page=False)

            # 3. 手机宽度：折行但不溢出
            open_account(390)
            page.wait_for_timeout(400)
            page.locator('[data-settings-pane="account"]').scroll_into_view_if_needed()
            overflow = page.evaluate(
                "() => document.documentElement.scrollWidth - document.documentElement.clientWidth"
            )
            check("390px 页面无横向溢出", overflow <= 1, str(overflow))
            page.screenshot(path=str(OUT / "email-warn-mobile.png"), full_page=False)

            # 4. 端到端：点「去验证」走完密码 + 验证码，红字应消失
            open_account()
            page.click('[data-act="email-verify"]')
            page.wait_for_selector(".dialog [data-ed-password]", timeout=8000)
            page.fill(".dialog [data-ed-password]", password)
            page.click(".dialog [data-act='ok']")
            page.wait_for_selector(".dialog [data-ed-step='code']:not([hidden])", timeout=8000)
            page.click(".dialog [data-ed-send]")
            page.wait_for_timeout(900)
            bind_code = last_code(code_log, "bind")
            check("去验证能发码", bool(bind_code), bind_code)
            page.fill(".dialog [data-ed-code]", bind_code)
            page.click(".dialog [data-act='ok']")
            page.wait_for_timeout(900)
            check("验证后红字消失", page.is_hidden("[data-email-warn]"))
            check(
                "验证后描述回到已验证口径",
                "可用于登录" in page.inner_text("[data-email-desc]"),
                page.inner_text("[data-email-desc]"),
            )
            me = api.get(f"{base}/api/me").json()
            check("服务端 emailVerified=True", me.get("user", {}).get("emailVerified") is True)

            # 5. 未绑定邮箱：既不显示红字也不该有地址
            set_verified(db_path, username, False, drop_email=True)
            open_account()
            page.wait_for_timeout(400)
            check("无邮箱时隐藏红字提醒", page.is_hidden("[data-email-warn]"))
            check(
                "无邮箱时描述是引导文案",
                "还没有绑定" in page.inner_text("[data-email-desc]"),
                page.inner_text("[data-email-desc]"),
            )

            check("无前端报错", not errors, "; ".join(errors[:3]))
            browser.close()

        print(f"\n通过 {PASS} / 失败 {FAIL}")
        return 0 if FAIL == 0 else 1
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        log_file.close()
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
