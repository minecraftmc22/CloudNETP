# -*- coding: utf-8 -*-
"""管理后台独立端口回归：前台彻底没有后台，后台端口只认管理员。

临时库 + 独立实例（run.py 双端口，非 reload）：
  1. 两个端口都活着，且共享同一套会话（同 host 不同端口 cookie 通用）
  2. 前台 /api/admin/* 一律 404；后台正常 200
  3. 后台端口拒绝普通账号登录，管理员可登录
  4. 首页注入标记：前台 __CLOUDNETP_NO_ADMIN__、后台 __CLOUDNETP_ADMIN__
  5. 前端：后台端口强制 #/admin 且导航只剩管理后台；前台无后台入口、硬闯 #/admin 会被弹回
  6. 后台端口拿普通账号的会话打开 → 退回登录页，且登录页没有注册 / 第三方登录

    ./.venv/Scripts/python.exe scripts/admin_split_ui.py
"""

from __future__ import annotations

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


def get(url: str, cookie: str = "") -> tuple[int, str]:
    req = urllib.request.Request(url)
    if cookie:
        req.add_header("Cookie", cookie)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")


def post(url: str, body: dict, cookie: str = "") -> tuple[int, str]:
    req = urllib.request.Request(url, method="POST", data=json.dumps(body).encode())
    req.add_header("Content-Type", "application/json")
    req.add_header("Origin", url.rsplit("/", 2)[0])
    if cookie:
        req.add_header("Cookie", cookie)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="cloudnetp-split-")).resolve()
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
    from app.models import Notice, User, utcnow
    from app.security import create_token, hash_password

    ensure_schema(engine)
    pw = "Passw0rd!2024"
    with SessionLocal() as s:
        boss = User(username="splitboss", password_hash=hash_password(pw), role=1, is_super=True, created_at=utcnow())
        bobby = User(username="splitbob", password_hash=hash_password(pw), created_at=utcnow())
        s.add_all([boss, bobby])
        s.commit()
        s.refresh(boss)
        s.refresh(bobby)
        s.add(
            Notice(
                user_id=boss.id,
                kind="system",
                title="未读预览测试",
                body="悬停铃铛时应该看到这条通知",
                created_at=utcnow(),
            )
        )
        s.commit()
        admin_cookie = f"{settings.COOKIE_NAME}={create_token(boss.id, boss.token_version)}"
        user_cookie = f"{settings.COOKIE_NAME}={create_token(bobby.id, bobby.token_version)}"

    front_port, admin_port = free_port(), free_port()
    front = f"http://127.0.0.1:{front_port}"
    back = f"http://127.0.0.1:{admin_port}"
    env = os.environ.copy()
    env.update(
        {
            "PORT": str(front_port),
            "ADMIN_PORT": str(admin_port),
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
        ok_front = wait_up(front, proc, log_path)
        ok_back = wait_up(back, proc, log_path)
        check("前台端口已启动", ok_front, front)
        check("后台端口已启动", ok_back, back)
        if not (ok_front and ok_back):
            print(log_path.read_text(encoding="utf-8", errors="replace")[-2500:])
            return 1

        print("\n[A] 接口隔离")
        code, _ = get(f"{front}/api/admin/overview", admin_cookie)
        check("前台 /api/admin/overview → 404", code == 404, str(code))
        code, body = get(f"{back}/api/admin/overview", admin_cookie)
        check("后台 /api/admin/overview → 200", code == 200, f"{code} {body[:60]}")
        code, _ = get(f"{front}/api/admin/users", admin_cookie)
        check("前台 /api/admin/users → 404", code == 404, str(code))
        code, _ = get(f"{back}/api/admin/overview")
        check("后台未登录访问 → 401/403", code in (401, 403), str(code))

        print("\n[B] 首页注入标记")
        code, html = get(f"{front}/")
        check("前台首页 200", code == 200, str(code))
        check("前台带 NO_ADMIN 标记", "__CLOUDNETP_NO_ADMIN__" in html)
        check("前台不带后台标记", "__CLOUDNETP_ADMIN__" not in html)
        check("匿名首页不暴露后台端口", "__CLOUDNETP_ADMIN_PORT__" not in html)
        check("匿名首页没有 data-admin-port", "data-admin-port" not in html)
        check("匿名首页任何位置都不含后台端口", str(admin_port) not in html, str(admin_port))
        check("前台 html 带 data-no-admin", 'data-no-admin="1"' in html)
        code, html = get(f"{back}/")
        check("后台首页 200", code == 200, str(code))
        check("后台带 ADMIN 标记", "__CLOUDNETP_ADMIN__" in html)
        check("后台 html 带 data-admin-edition", 'data-admin-edition="1"' in html)
        check("后台不注入后台端口", "__CLOUDNETP_ADMIN_PORT__" not in html)

        print("\n[C] 登录限制")
        code, body = post(f"{back}/api/auth/login", {"username": "splitbob", "password": pw, "agree": True})
        check("后台拒绝普通账号登录", code == 403, f"{code} {body[:80]}")
        check("拒绝原因说得清", "不是管理员" in body, body[:80])
        code, body = post(f"{front}/api/auth/login", {"username": "splitbob", "password": pw, "agree": True})
        check("前台普通账号照常登录", code == 200, f"{code} {body[:60]}")
        code, body = post(f"{back}/api/auth/login", {"username": "splitboss", "password": pw, "agree": True})
        check("后台管理员可以登录", code == 200, f"{code} {body[:60]}")

        print("\n[D] 会话同源共享")
        code, _ = get(f"{back}/api/admin/overview", admin_cookie)
        check("前台签发的管理员 cookie 在后台可用", code == 200, str(code))
        code, body = get(f"{front}/api/me", admin_cookie)
        boss_port = (json.loads(body).get("user") or {}).get("adminPort") if code == 200 else None
        check("管理员载荷带后台端口", boss_port == admin_port, f"{boss_port} / {admin_port}")
        code, body = get(f"{front}/api/me", user_cookie)
        bob_port = (json.loads(body).get("user") or {}).get("adminPort") if code == 200 else "?"
        check("普通账号拿不到后台端口", bob_port is None, str(bob_port))
        code, _ = get(f"{front}/api/me", user_cookie)
        check("普通账号会话在前台正常", code == 200, str(code))

        print("\n[E] 前端路由与导航")
        from playwright.sync_api import sync_playwright

        errors: list[str] = []
        with sync_playwright() as p:
            try:
                browser = p.chromium.launch(channel="chrome", headless=True)
            except Exception:
                browser = p.chromium.launch(executable_path=CHROME, headless=True)

            def new_page(cookie: str, url: str, width: int = 1440):
                ctx = browser.new_context(viewport={"width": width, "height": 950}, device_scale_factor=2)
                ctx.add_cookies([{"name": settings.COOKIE_NAME, "value": cookie.split("=", 1)[1], "url": url}])
                page = ctx.new_page()
                page.on("pageerror", lambda exc: errors.append(str(exc)))
                page.goto(url, wait_until="domcontentloaded")
                return ctx, page

            # 后台端口：管理员会话 → 强制进后台
            actx, apage = new_page(admin_cookie, f"{back}/")
            apage.wait_for_selector("[data-tab]", timeout=25000)
            check("后台端口直接落在 #/admin", apage.url.endswith("#/admin"), apage.url)
            nav_display = apage.eval_on_selector("#nav", "el => getComputedStyle(el).display")
            check("后台全局导航已隐藏", nav_display == "none", nav_display)
            tab_count = apage.locator(".admin-nav [data-tab]").count()
            check("后台分类栏齐全", tab_count >= 9, str(tab_count))
            first = apage.locator(".admin-nav [data-tab]").nth(0).bounding_box()
            second = apage.locator(".admin-nav [data-tab]").nth(1).bounding_box()
            check(
                "分类栏竖排（第二项在第一项下方）",
                bool(first and second and second["y"] >= first["y"] + first["height"] - 1),
                f"{first} / {second}",
            )
            apage.hover("#notice-btn")
            apage.wait_for_selector(".notice-peek:not([hidden])", timeout=15000)
            apage.wait_for_selector(".notice-peek__item", timeout=15000)
            check("悬停铃铛出现未读速览", apage.locator(".notice-peek").is_visible())
            check(
                "速览带出未读标题",
                "未读预览测试" in (apage.text_content(".notice-peek") or ""),
                (apage.text_content(".notice-peek") or "")[:80],
            )
            apage.click("#notice-btn")
            apage.wait_for_selector(".notice-body", timeout=15000)
            check(
                "后台点通知能打开消息中心",
                apage.url.endswith("#/notices"),
                apage.url,
            )
            apage.click("#notice-btn")
            apage.wait_for_url(lambda url: url.endswith("#/admin"), timeout=15000)
            check("再点消息图标关闭消息中心", apage.url.endswith("#/admin"), apage.url)
            apage.click("#notice-btn")
            apage.wait_for_selector(".notice-body", timeout=15000)
            apage.click('[data-act="close"]')
            apage.wait_for_url(lambda url: url.endswith("#/admin"), timeout=15000)
            check("消息中心关闭按钮回到后台", apage.url.endswith("#/admin"), apage.url)
            apage.wait_for_selector("[data-tab]", timeout=20000)
            apage.screenshot(path=str(OUT / "split_admin_site.png"))
            actx.close()

            # 前台：管理员会话 → 没有后台入口，硬闯会被弹回
            fctx, fpage = new_page(admin_cookie, f"{front}/#/files")
            fpage.wait_for_selector("#shell:not([hidden])", timeout=25000)
            fpage.wait_for_timeout(800)
            front_routes = fpage.eval_on_selector_all(
                "#nav [data-route]", "els => els.map(e => e.dataset.route)"
            )
            check("前台导航没有管理后台", "admin" not in front_routes, str(front_routes))
            fpage.evaluate("location.hash = '#/admin'")
            fpage.wait_for_timeout(1200)
            check("前台硬闯 #/admin 被弹回", not fpage.url.endswith("#/admin"), fpage.url)

            # 头像菜单里的「管理后台」不能走站内 #/admin（会被弹回），要跳后台端口
            fpage.evaluate("location.hash = '#/files'")
            fpage.wait_for_timeout(600)
            fpage.click("#user-chip")
            fpage.wait_for_selector(".popover .menu-item", timeout=10000)
            fpage.locator(".popover .menu-item", has_text="管理后台").click()
            fpage.wait_for_url(
                lambda url: url.startswith(back) and url.endswith("#/admin"), timeout=30000
            )
            fpage.wait_for_selector("[data-tab]", timeout=25000)
            check(
                "用户菜单的管理后台跳后台端口",
                fpage.url.startswith(back) and fpage.url.endswith("#/admin"),
                fpage.url,
            )
            fctx.close()

            # 后台端口：普通账号会话 → 退回登录页，且没有注册页签
            uctx, upage = new_page(user_cookie, f"{back}/")
            upage.wait_for_selector('[name="account"]', timeout=25000)
            upage.wait_for_timeout(500)
            check("普通账号被退回登录页", upage.locator('[name="account"]').count() == 1, upage.url)
            seg_display = upage.eval_on_selector(
                "[data-segmented]", "el => getComputedStyle(el).display"
            )
            check("登录页藏掉登录/注册页签", seg_display == "none", seg_display)
            title = upage.locator("[data-title]").inner_text()
            check("标题是管理后台", title.strip() == "管理后台", title)
            upage.screenshot(path=str(OUT / "split_admin_login.png"))
            uctx.close()

            print("\n[F] 管理员登录后的进入选择")

            def fill_login(page, account: str) -> None:
                page.wait_for_selector('[data-form] [name="account"]', timeout=25000)
                page.fill('[data-form] [name="account"]', account)
                page.fill('[data-form] [name="password"]', pw)
                page.evaluate(
                    """() => {
                        const box = document.querySelector("input[data-agree]");
                        if (box) {
                            box.checked = true;
                            box.dispatchEvent(new Event("change", { bubbles: true }));
                        }
                    }"""
                )
                page.click("[data-submit]")

            # 第一次：选「进入网盘」，留在前台
            lctx = browser.new_context(viewport={"width": 1440, "height": 950})
            lpage = lctx.new_page()
            lpage.on("pageerror", lambda exc: errors.append(str(exc)))
            lpage.goto(f"{front}/", wait_until="domcontentloaded")
            fill_login(lpage, "splitboss")
            lpage.wait_for_selector('[data-entry="admin"]', timeout=25000)
            choice_title = lpage.locator(".auth-card__title").inner_text().strip()
            check("管理员登录后在登录页出现选择", choice_title == "选择进入方式", choice_title)
            check("选择时还没进网盘", lpage.locator("#shell").is_hidden())
            check(
                "两个选项都在",
                lpage.locator('[data-entry="admin"]').count() == 1
                and lpage.locator('[data-entry="cloud"]').count() == 1,
            )
            lpage.screenshot(path=str(OUT / "split_login_choice.png"))
            lpage.click('[data-entry="cloud"]')
            lpage.wait_for_selector("#shell:not([hidden])", timeout=25000)
            lpage.wait_for_timeout(300)
            check(
                "选进入网盘后留在前台",
                lpage.url.startswith(front) and lpage.url.endswith("#/files"),
                lpage.url,
            )
            check("网盘界面正常显示", lpage.locator("#shell").is_visible())

            # 第二次：选「进入管理后台」，应跳到后台端口
            lctx.clear_cookies()
            lpage.goto(f"{front}/", wait_until="domcontentloaded")
            fill_login(lpage, "splitboss")
            lpage.wait_for_selector('[data-entry="admin"]', timeout=25000)
            lpage.click('[data-entry="admin"]')
            lpage.wait_for_url(
                lambda url: url.startswith(back) and url.endswith("#/admin"), timeout=30000
            )
            lpage.wait_for_selector("[data-tab]", timeout=25000)
            check(
                "选进入管理后台后落到后台端口",
                lpage.url.startswith(back) and lpage.url.endswith("#/admin"),
                lpage.url,
            )
            lctx.close()

            # 普通账号不该看到这个选择框
            nctx = browser.new_context(viewport={"width": 1440, "height": 950})
            npage = nctx.new_page()
            npage.on("pageerror", lambda exc: errors.append(str(exc)))
            npage.goto(f"{front}/", wait_until="domcontentloaded")
            fill_login(npage, "splitbob")
            npage.wait_for_selector("#shell:not([hidden])", timeout=25000)
            npage.wait_for_timeout(1200)
            check("普通账号登录不弹选择框", npage.locator("[data-entry]").count() == 0)
            nctx.close()

            print("\n[E1] 后台设置卡绑定域名")
            sctx, spage = new_page(admin_cookie, f"{back}/")
            spage.wait_for_selector("[data-tab]", timeout=25000)
            spage.click('[data-tab="settings"]')
            spage.wait_for_selector('.admin-subtab[data-settings-section="site"]', timeout=20000)
            spage.click('.admin-subtab[data-settings-section="system"]')
            spage.wait_for_selector('[data-card="security"]', timeout=10000)
            card = spage.locator('[data-card="security"]')
            check("安全入口卡可见", card.is_visible())
            pub_input = card.locator('[data-key="adminPublicUrl"]')
            check("域名输入可编辑", pub_input.is_enabled())
            pub_input.fill("http://admin.example.com")
            card.locator('[data-act="save-entry"]').click()
            spage.wait_for_selector(".dialog", timeout=15000)
            dialog_text = spage.locator(".dialog__body").inner_text()
            check("跨域名保存后询问新地址", "admin.example.com" in dialog_text, dialog_text)
            spage.locator('.dialog [data-act="cancel"]').click()
            spage.wait_for_selector(
                '[data-card="security"] [data-key="adminPublicUrl"]', timeout=15000
            )
            saved = spage.locator('[data-key="adminPublicUrl"]').input_value()
            check("取消后仍留在后台", spage.url.startswith(back), spage.url)
            check("保存后域名回显", saved == "http://admin.example.com", saved)
            spage.screenshot(path=str(OUT / "split_admin_security.png"))
            sctx.close()

            print("\n[E2] 绑定后台域名后的入口跳转")
            dctx = browser.new_context(viewport={"width": 1440, "height": 950})
            # 不真的解析域名：拦下请求直接回一个空页面，只验证跳转地址
            dctx.route(
                "http://admin.example.com/**",
                lambda route: route.fulfill(
                    status=200, content_type="text/html", body="<html><body>admin domain</body></html>"
                ),
            )
            dctx.add_cookies(
                [
                    {
                        "name": settings.COOKIE_NAME,
                        "value": admin_cookie.split("=", 1)[1],
                        "url": f"{front}/",
                    }
                ]
            )
            dpage = dctx.new_page()
            dpage.on("pageerror", lambda exc: errors.append(str(exc)))
            dpage.goto(f"{front}/#/files", wait_until="domcontentloaded")
            dpage.wait_for_selector("#shell:not([hidden])", timeout=25000)
            dpage.click("#user-chip")
            dpage.wait_for_selector(".popover .menu-item", timeout=10000)
            dpage.locator(".popover .menu-item", has_text="管理后台").click()
            dpage.wait_for_url("http://admin.example.com/**", timeout=30000)
            check(
                "用户菜单直接跳到绑定域名",
                dpage.url == "http://admin.example.com/#/admin",
                dpage.url,
            )
            dctx.close()
            browser.close()

        print("\n[G] 控制台")
        check("没有 JS 报错", not errors, str(errors[:3]))

    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        log_file.close()

    print(f"\n===== {PASS} 通过 / {FAIL} 失败 =====")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
