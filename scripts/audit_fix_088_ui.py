# -*- coding: utf-8 -*-
"""0.8.8 后台修复回归：仅管理员会话加载用户头像 / 手机端后台底部空白。

覆盖：
  A. API：后台用户列表返回 /api/admin/avatar/...，只带管理员 Cookie 可读；
     未登录 / 普通用户 Cookie 被拒绝；非法文件名 404
  B. 浏览器 390x844：后台概览无 96px 底部留白、无横向溢出、无 JS 报错
  C. 浏览器：用户列表与资料弹窗头像在「只登录后台」的上下文里正常加载

    ./.venv/Scripts/python.exe scripts/audit_fix_088_ui.py
"""
from __future__ import annotations

import base64
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="cloudnetp-audit088ui-")).resolve()
os.environ.update(
    DATABASE_URL=f"sqlite:///{(TMP / 'ui.db').as_posix()}",
    STORAGE_DIR=str(TMP / "storage"),
    DB_FALLBACK_ENABLED="0",
    DB_PROBE_INTERVAL="0",
    DB_MIRROR_INTERVAL="0",
    SECRET_KEY="audit088-ui-secret",
    MAIL_ENABLED="false",
    RELOAD="false",
)
sys.path.insert(0, str(ROOT))
urllib.request.install_opener(urllib.request.build_opener(urllib.request.ProxyHandler({})))

PW = "Audit088#Ui"
# 1x1 PNG：save_avatar 会规格化成 256x256 webp
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)

PASS = FAIL = 0


def check(label: str, ok: bool, extra: object = "") -> None:
    global PASS, FAIL
    if ok:
        PASS += 1
        print(f"  OK   {label} {extra}")
    else:
        FAIL += 1
        print(f"  FAIL {label}  ({extra})")


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def wait_up(base: str, proc: subprocess.Popen, log_path: Path) -> bool:
    for _ in range(150):
        if proc.poll() is not None:
            return False
        try:
            with urllib.request.urlopen(base + "/api/version", timeout=2) as resp:
                if resp.status == 200:
                    return True
        except Exception:
            pass
        time.sleep(0.3)
    print(log_path.read_text(encoding="utf-8", errors="replace")[-2000:])
    return False


def main() -> int:
    from app import profile_service as ps
    from app.config import settings
    from app.db import SessionLocal, engine, ensure_schema
    from app.models import AdminAccount, User, UserSetting, utcnow
    from app.security import create_token, hash_password

    ensure_schema(engine)
    with SessionLocal() as db:
        admin = AdminAccount(
            username="audit088_boss",
            display_name="站长",
            password_hash=hash_password(PW),
            is_super=True,
            token_version=1,
            created_at=utcnow(),
            updated_at=utcnow(),
        )
        user = User(
            username="audit088_user",
            display_name="用户头像",
            password_hash=hash_password(PW),
            quota_bytes=5 * 1024**3,
            used_bytes=1024,
            token_version=1,
            created_at=utcnow(),
        )
        db.add_all([admin, user])
        db.flush()
        db.add(UserSetting(user_id=user.id))
        db.commit()
        avatar_name = ps.save_avatar(user.id, PNG)
        user.avatar = avatar_name
        db.commit()
        user_id = user.id
        user_token = create_token(user.id, user.token_version)

    front_port = free_port()
    admin_port = free_port()
    while admin_port == front_port:
        admin_port = free_port()
    abase = f"http://127.0.0.1:{admin_port}"
    env = dict(
        os.environ,
        HOST="127.0.0.1",
        PORT=str(front_port),
        ADMIN_PORT=str(admin_port),
        RELOAD="false",
        PYTHONUTF8="1",
    )
    log_path = TMP / "server.log"
    log_fh = log_path.open("w", encoding="utf-8", errors="replace")
    proc = subprocess.Popen([sys.executable, "run.py"], cwd=str(ROOT), env=env, stdout=log_fh, stderr=subprocess.STDOUT)

    def call(method: str, path: str, cookie: str = "", payload=None):
        data = None if payload is None else json.dumps(payload, ensure_ascii=False).encode()
        req = urllib.request.Request(abase + path, data=data, method=method)
        if cookie:
            req.add_header("Cookie", cookie)
        if payload is not None:
            req.add_header("Content-Type", "application/json")
        req.add_header("Origin", abase)
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                return resp.status, resp.headers.get("Content-Type", ""), resp.read()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.headers.get("Content-Type", ""), exc.read()

    try:
        if not wait_up(abase, proc, log_path):
            raise SystemExit("服务没起来")

        print("\n[A] 只登录后台时的用户头像接口")
        st, _, raw = call("POST", "/api/admin/auth/login", "", {"username": "audit088_boss", "password": PW})
        check("A1 管理员登录成功", st == 200, st)
        with urllib.request.urlopen(
            urllib.request.Request(
                abase + "/api/admin/auth/login",
                data=json.dumps({"username": "audit088_boss", "password": PW}).encode(),
                method="POST",
                headers={"Content-Type": "application/json", "Origin": abase},
            ),
            timeout=20,
        ) as resp:
            admin_cookie = resp.headers.get("Set-Cookie", "").split(";", 1)[0]
        check("A2 拿到管理员 Cookie", admin_cookie.startswith("cloudnetp_admin_session="), admin_cookie[:32])

        st, _, raw = call("GET", "/api/admin/users?page=1&pageSize=20", admin_cookie)
        items = json.loads(raw.decode())["items"] if st == 200 else []
        row = next((x for x in items if x.get("id") == user_id), {})
        avatar_url = row.get("avatarUrl") or ""
        check("A3 后台用户列表头像走管理员接口", avatar_url.startswith("/api/admin/avatar/"), avatar_url)
        st, ct, raw = call("GET", avatar_url, admin_cookie)
        check("A4 管理员 Cookie 能读用户头像", st == 200 and ct.startswith("image/") and len(raw) > 100, (st, ct, len(raw)))
        st, _, _ = call("GET", avatar_url)
        check("A5 未登录读取用户头像被拒", st in (401, 403), st)
        user_cookie = f"{settings.COOKIE_NAME}={user_token}"
        st, _, _ = call("GET", avatar_url, user_cookie)
        check("A6 普通用户会话不能调用后台头像接口", st in (401, 403), st)
        st, _, _ = call("GET", "/api/admin/avatar/not-a-valid-name.webp", admin_cookie)
        check("A7 非法头像文件名返回 404", st == 404, st)

        from playwright.sync_api import sync_playwright

        with sync_playwright() as p:
            try:
                browser = p.chromium.launch(channel="chrome", headless=True)
            except Exception:
                browser = p.chromium.launch(
                    executable_path=r"C:\Program Files\Google\Chrome\Application\chrome.exe", headless=True
                )
            ctx = browser.new_context(viewport={"width": 390, "height": 844}, device_scale_factor=1)
            ctx.add_cookies(
                [
                    {
                        "name": admin_cookie.split("=", 1)[0],
                        "value": admin_cookie.split("=", 1)[1],
                        "url": abase,
                    }
                ]
            )
            page = ctx.new_page()
            bad: list[tuple[int, str]] = []
            errors: list[str] = []
            page.on("response", lambda r: bad.append((r.status, r.url)) if r.status >= 400 else None)
            page.on("pageerror", lambda e: errors.append(str(e)))

            print("\n[B] 手机端后台概览（390x844）")
            page.goto(abase + "/#/admin", wait_until="domcontentloaded")
            page.wait_for_selector(".admin-layout", timeout=20000)
            page.wait_for_timeout(900)
            layout = page.evaluate(
                """() => {
                  const q = (s) => document.querySelector(s);
                  const cs = (s) => getComputedStyle(q(s));
                  const r = (s) => { const e = q(s); const b = e.getBoundingClientRect(); return {top: b.top, bottom: b.bottom, height: b.height}; };
                  const panel = q(".admin-body");
                  return {
                    innerH: window.innerHeight,
                    innerW: window.innerWidth,
                    scrollW: document.documentElement.scrollWidth,
                    layoutPadB: cs(".admin-layout").paddingBottom,
                    layoutSidePadB: cs(".admin-side").paddingBottom,
                    layoutRect: r(".admin-layout"),
                    panelRect: r(".admin-body"),
                    panelScrollH: panel.scrollHeight,
                    panelClientH: panel.clientHeight,
                    navDisplay: cs(".nav").display,
                  };
                }"""
            )
            check("B1 不再给后台布局留 96px 底部内边距", layout["layoutPadB"] == "0px", layout["layoutPadB"])
            check(
                "B2 内容面板铺到视口底部（无大片空白）",
                abs(layout["panelRect"]["bottom"] - layout["innerH"]) <= 2 and layout["layoutSidePadB"] == "0px",
                (round(layout["panelRect"]["bottom"]), layout["innerH"]),
            )
            check("B3 390px 无横向溢出", layout["scrollW"] <= layout["innerW"] + 1, (layout["scrollW"], layout["innerW"]))
            check("B4 概览页无 JS 报错 / 4xx", not errors and not bad, (errors[:2], bad[:2]))

            print("\n[C] 用户列表 / 资料弹窗头像")
            page.goto(abase + "/#/admin/users", wait_until="domcontentloaded")
            page.wait_for_selector(".admin-row:not(.admin-row--head)", timeout=20000)
            page.wait_for_timeout(900)
            avatars = page.evaluate(
                """() => [...document.querySelectorAll('.admin-row .admin-avatar img')].map((i) => ({
                  src: i.getAttribute('src'), complete: i.complete, nw: i.naturalWidth,
                }))"""
            )
            check(
                "C1 用户列表头像正常加载",
                bool(avatars) and all(a["src"].startswith("/api/admin/avatar/") and a["complete"] and a["nw"] > 0 for a in avatars),
                avatars[:2],
            )
            page.locator(".admin-row:not(.admin-row--head) [data-menu]").first.click()
            page.wait_for_timeout(350)
            menu_item = page.locator(".popover .menu-item").filter(has_text="资料")
            if menu_item.count():
                menu_item.first.click()
                page.wait_for_timeout(800)
                dialog_avatar = page.evaluate(
                    """() => {
                      const img = document.querySelector('.dialog [data-ap-avatar] img');
                      return img ? {src: img.getAttribute('src'), complete: img.complete, nw: img.naturalWidth} : null;
                    }"""
                )
            else:
                dialog_avatar = None
            check(
                "C2 资料弹窗头像正常加载",
                bool(dialog_avatar)
                and str(dialog_avatar.get("src", "")).startswith("/api/admin/avatar/")
                and dialog_avatar.get("complete")
                and dialog_avatar.get("nw", 0) > 0,
                dialog_avatar,
            )
            check("C3 用户页无 JS 报错 / 4xx", not errors and not bad, (errors[:2], bad[:2]))
            page.screenshot(path=str(TMP / "admin_mobile.png"))
            ctx.close()
            browser.close()

    finally:
        try:
            proc.terminate()
            proc.wait(timeout=10)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        log_fh.close()
        if os.environ.get("AUDIT088UI_KEEP") == "1":
            print("---- server log ----")
            print(log_path.read_text(encoding="utf-8", errors="replace")[-3000:])
            print("TMP:", TMP)
        else:
            shutil.rmtree(TMP, ignore_errors=True)

    print(f"\n===== {PASS} 通过 / {FAIL} 失败 =====")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
