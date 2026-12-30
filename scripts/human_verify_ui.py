# -*- coding: utf-8 -*-
"""人机验证前端 UI 回归（Playwright + 本地假验证服务 + 脚本路由桩）。

验证后台选择外部人机验证方式后，登录 / 注册页真正加载并渲染对应组件：
  [A] reCAPTCHA v2：显示组件、未完成时拦提交、完成后注册成功；登录失败两次后出现并可用
  [B] reCAPTCHA v3：无感验证，按场景发送 action=register / login，核验通过
  [C] Cloudflare Turnstile：显示组件、点击完成后注册成功
  [D] 全程无 JS 异常

    ./.venv/Scripts/python.exe scripts/human_verify_ui.py
"""

from __future__ import annotations

import http.cookiejar
import http.server
import json
import os
import re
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
VENV_PY = ROOT / ".venv" / "Scripts" / "python.exe"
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


class MockVerify(http.server.BaseHTTPRequestHandler):
    def log_message(self, *_args):
        return

    def do_POST(self):  # noqa: N802
        n = int(self.headers.get("Content-Length") or 0)
        form = {k: v[0] for k, v in urllib.parse.parse_qs(self.rfile.read(n).decode()).items()}
        secret = form.get("secret", "")
        token = form.get("response", "")
        if self.path == "/recaptcha":
            if secret == "ui-v3-secret":
                if token == "stub-v3-register":
                    body = {"success": True, "score": 0.9, "action": "register"}
                elif token == "stub-v3-login":
                    body = {"success": True, "score": 0.9, "action": "login"}
                else:
                    body = {"success": False}
            else:
                body = {"success": secret == "ui-v2-secret" and token == "stub-v2-token"}
        elif self.path == "/turnstile":
            body = {"success": secret == "ui-ts-secret" and token == "stub-ts-token"}
        else:
            body = {"success": False}
        data = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class Client:
    def __init__(self, base: str):
        self.base = base
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.jar),
            urllib.request.ProxyHandler({}),
        )

    def call(self, method: str, path: str, body: dict | None = None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method)
        req.add_header("Content-Type", "application/json")
        req.add_header("Origin", self.base)
        try:
            with self.opener.open(req, timeout=20) as resp:
                raw = resp.read().decode()
                return resp.status, (json.loads(raw) if raw else None)
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode()
            try:
                return exc.code, json.loads(raw) if raw else None
            except json.JSONDecodeError:
                return exc.code, raw


V2_STUB = """
window.grecaptcha = {
  ready(cb) { setTimeout(cb, 0); },
  render(el, opts) {
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.setAttribute('data-stub-v2', '1');
    btn.textContent = 'stub recaptcha v2';
    btn.addEventListener('click', () => opts.callback && opts.callback('stub-v2-token'));
    el.appendChild(btn);
    return 1;
  },
  reset() {},
  execute() { return Promise.resolve(''); },
};
"""

V3_STUB = """
window.grecaptcha = {
  ready(cb) { setTimeout(cb, 0); },
  execute(siteKey, opts) {
    const action = (opts && opts.action) || '';
    window.__captchaAction = action;
    return Promise.resolve('stub-v3-' + action);
  },
  render() { return 1; },
  reset() {},
};
"""

TURNSTILE_STUB = """
window.turnstile = {
  render(el, opts) {
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.setAttribute('data-stub-turnstile', '1');
    btn.textContent = 'stub turnstile';
    btn.addEventListener('click', () => opts.callback && opts.callback('stub-ts-token'));
    el.appendChild(btn);
    return 'ts-widget-1';
  },
  reset() {},
};
"""


def wait_http(base: str, proc: subprocess.Popen) -> bool:
    for _ in range(120):
        if proc.poll() is not None:
            return False
        try:
            with urllib.request.urlopen(base + "/api/version", timeout=2) as resp:
                if resp.status == 200:
                    return True
        except Exception:
            pass
        time.sleep(0.2)
    return False


def main() -> int:
    from playwright.sync_api import sync_playwright

    work = Path(tempfile.mkdtemp(prefix="cloudnetp-hv-ui-")).resolve()
    mock = http.server.ThreadingHTTPServer(("127.0.0.1", 0), MockVerify)
    mock_port = mock.server_address[1]
    threading.Thread(target=mock.serve_forever, daemon=True).start()

    port = free_port()
    base = f"http://127.0.0.1:{port}"
    runner = work / "runner.py"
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
        "RELOAD": "false",
        "DB_FALLBACK_ENABLED": "0",
        "DB_PROBE_INTERVAL": "0",
        "DB_MIRROR_INTERVAL": "0",
        "SECRET_KEY": "human-verify-ui-secret",
        "DATABASE_URL": f"sqlite:///{(work / 'ui.db').as_posix()}",
        "STORAGE_DIR": str(work / "storage"),
        "CLOUDNETP_RECAPTCHA_VERIFY_URL": f"http://127.0.0.1:{mock_port}/recaptcha",
        "CLOUDNETP_TURNSTILE_VERIFY_URL": f"http://127.0.0.1:{mock_port}/turnstile",
        "ADMIN_BOOTSTRAP_TOKEN": "HV-Ui#Bootstrap",
    }
    log_path = work / "server.log"
    log_file = open(log_path, "w", encoding="utf-8", errors="replace")
    proc = subprocess.Popen(
        [sys.executable, str(runner)], cwd=str(ROOT), env=env,
        stdout=log_file, stderr=subprocess.STDOUT,
    )
    try:
        if not wait_http(base, proc):
            print(log_path.read_text(encoding="utf-8", errors="replace")[-3000:])
            return 1

        boss = Client(base)
        boss.call(
            "POST",
            "/api/admin/migration/complete",
            {"bootstrapToken": "HV-Ui#Bootstrap", "newAdmin": {"username": "boss", "password": "BossPass123!"}},
        )
        boss.call("POST", "/api/admin/auth/login", {"username": "boss", "password": "BossPass123!"})

        def set_provider(payload: dict):
            code, body = boss.call("PUT", "/api/admin/captcha", payload)
            check(f"后台配置人机验证 {payload.get('provider')}", code == 200, f"{code} {str(body)[:100]}")

        def stub_routes(page):
            def recaptcha_route(route):
                url = route.request.url
                body = V3_STUB if ("render=explicit" not in url) else V2_STUB
                route.fulfill(status=200, content_type="application/javascript", body=body)

            def turnstile_route(route):
                route.fulfill(status=200, content_type="application/javascript", body=TURNSTILE_STUB)

            page.route(re.compile(r"https://www\.google\.com/recaptcha/api\.js.*"), recaptcha_route)
            page.route(re.compile(r"https://challenges\.cloudflare\.com/turnstile/v0/api\.js.*"), turnstile_route)

        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)

            def new_page(errors: list[str]):
                ctx = browser.new_context(viewport={"width": 1280, "height": 940})
                page = ctx.new_page()
                stub_routes(page)
                page.on("pageerror", lambda exc: errors.append(f"PAGEERROR {exc}"))
                page.on(
                    "console",
                    lambda msg: errors.append(f"CONSOLE {msg.text}")
                    if msg.type == "error"
                    and "Failed to load resource" not in msg.text
                    and "status of 401" not in msg.text
                    else None,
                )
                return ctx, page

            def fill_register_password(page, username: str, password: str):
                page.goto(base + "/#/auth", wait_until="domcontentloaded")
                page.wait_for_selector(".auth-card", timeout=15000)
                page.click('[data-mode="register"]')
                page.wait_for_timeout(250)
                page.fill('input[name="account"]', username)
                page.click("[data-submit]")
                page.wait_for_timeout(500)
                page.fill('input[name="password"]', password)
                page.fill('input[name="confirm"]', password)

            errors: list[str] = []
            print("\n[A] reCAPTCHA v2 前端")
            set_provider(
                {
                    "provider": "recaptcha_v2",
                    "recaptchaV2SiteKey": "ui-v2-site",
                    "recaptchaV2Secret": "ui-v2-secret",
                }
            )
            ctx, page = new_page(errors)
            fill_register_password(page, "hv_v2user", "UserPass123")
            page.wait_for_selector("[data-f-captcha]:not([hidden])", timeout=10000)
            page.wait_for_selector("[data-stub-v2]", timeout=10000)
            check(
                "v2 渲染外部组件并替换图形码输入框",
                page.locator(".captcha.is-external").is_visible()
                and page.locator('input[name="captcha"]').count() == 0,
            )
            check(
                "v2 字段标签切换为「人机验证」",
                "人机验证" in (page.locator("[data-f-captcha] .field__label").inner_text() or ""),
                page.locator("[data-f-captcha] .field__label").inner_text(),
            )
            page.check("[data-agree]")
            page.click("[data-submit]")
            page.wait_for_timeout(500)
            msg = (page.locator("[data-msg]").inner_text() or "").strip()
            check("v2 未完成时拦提交并提示", "请完成人机验证" in msg, msg)
            page.click("[data-stub-v2]")
            page.click("[data-submit]")
            page.wait_for_selector("#view-root", timeout=20000)
            check("v2 完成后注册成功进入网盘", page.locator("#view-root").is_visible())
            ctx.close()

            print("\n[A2] reCAPTCHA v2 登录失败后出现验证码")
            ctx, page = new_page(errors)
            page.goto(base + "/#/auth", wait_until="domcontentloaded")
            page.wait_for_selector(".auth-card", timeout=15000)
            page.fill('input[name="account"]', "hv_v2user")
            page.fill('input[name="password"]', "WrongPass123")
            page.check("[data-agree]")
            page.click("[data-submit]")
            page.wait_for_timeout(700)
            page.fill('input[name="password"]', "WrongPass123")
            page.click("[data-submit]")
            page.wait_for_timeout(700)
            page.wait_for_selector("[data-f-captcha]:not([hidden])", timeout=10000)
            page.wait_for_selector("[data-stub-v2]", timeout=10000)
            check("登录失败两次后显示 v2 组件", page.locator(".captcha.is-external").is_visible())
            page.fill('input[name="password"]', "UserPass123")
            page.check("[data-agree]")
            page.click("[data-stub-v2]")
            page.click("[data-submit]")
            page.wait_for_selector("#view-root", timeout=20000)
            check("v2 登录验证通过", page.locator("#view-root").is_visible())
            ctx.close()

            print("\n[B] reCAPTCHA v3 前端")
            set_provider(
                {
                    "provider": "recaptcha_v3",
                    "recaptchaV3SiteKey": "ui-v3-site",
                    "recaptchaV3Secret": "ui-v3-secret",
                    "recaptchaV3Score": 0.5,
                }
            )
            ctx, page = new_page(errors)
            fill_register_password(page, "hv_v3user", "UserPass123")
            page.wait_for_selector("[data-f-captcha]:not([hidden])", timeout=10000)
            page.wait_for_timeout(800)
            check(
                "v3 显示无感验证说明",
                page.locator(".captcha.is-external").is_visible()
                and "reCAPTCHA v3" in (page.locator("[data-captcha-note]").inner_text() or ""),
                page.locator("[data-captcha-note]").inner_text() if page.locator("[data-captcha-note]").count() else "",
            )
            page.check("[data-agree]")
            page.click("[data-submit]")
            page.wait_for_selector("#view-root", timeout=20000)
            action = page.evaluate("() => window.__captchaAction || ''")
            check("v3 注册按 register action 取 token 并成功", action == "register", f"action={action}")
            ctx.close()

            print("\n[B2] reCAPTCHA v3 登录 action")
            ctx, page = new_page(errors)
            page.goto(base + "/#/auth", wait_until="domcontentloaded")
            page.wait_for_selector(".auth-card", timeout=15000)
            page.fill('input[name="account"]', "hv_v3user")
            page.fill('input[name="password"]', "WrongPass123")
            page.check("[data-agree]")
            page.click("[data-submit]")
            page.wait_for_timeout(700)
            page.fill('input[name="password"]', "WrongPass123")
            page.click("[data-submit]")
            page.wait_for_timeout(700)
            page.wait_for_selector("[data-f-captcha]:not([hidden])", timeout=10000)
            page.wait_for_timeout(500)
            page.fill('input[name="password"]', "UserPass123")
            page.check("[data-agree]")
            page.click("[data-submit]")
            page.wait_for_selector("#view-root", timeout=20000)
            action = page.evaluate("() => window.__captchaAction || ''")
            check("v3 登录按 login action 取 token 并成功", action == "login", f"action={action}")
            ctx.close()

            print("\n[C] Cloudflare Turnstile 前端")
            set_provider(
                {
                    "provider": "turnstile",
                    "turnstileSiteKey": "ui-ts-site",
                    "turnstileSecret": "ui-ts-secret",
                }
            )
            ctx, page = new_page(errors)
            fill_register_password(page, "hv_tsuser", "UserPass123")
            page.wait_for_selector("[data-f-captcha]:not([hidden])", timeout=10000)
            page.wait_for_selector("[data-stub-turnstile]", timeout=10000)
            check("Turnstile 渲染外部组件", page.locator(".captcha.is-external").is_visible())
            page.check("[data-agree]")
            page.click("[data-submit]")
            page.wait_for_timeout(500)
            msg = (page.locator("[data-msg]").inner_text() or "").strip()
            check("Turnstile 未完成时拦提交", "请完成人机验证" in msg, msg)
            page.click("[data-stub-turnstile]")
            page.click("[data-submit]")
            page.wait_for_selector("#view-root", timeout=20000)
            check("Turnstile 完成后注册成功", page.locator("#view-root").is_visible())
            ctx.close()

            check("前端无 JS 异常", not errors, str(errors[:4]))
            browser.close()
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
