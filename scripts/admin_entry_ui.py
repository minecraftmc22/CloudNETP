# -*- coding: utf-8 -*-
"""管理员登录后的进入选择（单端口模式）回归。

0.6.36 起管理员登录成功要二选一——「进入网盘」/「进入管理后台」；
0.6.52 起选择直接画在登录页卡片里（不再用 Dialog 盖在网盘上）。
单端口部署下后台仍挂在主站，选后台走站内 #/admin。

临时库 + 独立实例（run.py 单端口，非 reload）：
  1. 单端口首页不注入 NO_ADMIN / ADMIN_PORT（老部署行为不变）
  2. 管理员登录 → 登录页卡片里出现选择（标题与两个按钮文案），此时还没进网盘
  3. 选「进入网盘」→ 留在前台 #/files，网盘界面正常
  4. 重新登录选「进入管理后台」→ 落到 #/admin，后台页签渲染
  5. 普通账号登录不弹选择框

    ./.venv/Scripts/python.exe scripts/admin_entry_ui.py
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


def get(url: str) -> tuple[int, str]:
    try:
        with urllib.request.urlopen(url, timeout=15) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="cloudnetp-entry-")).resolve()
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
    pw = "Passw0rd!2024"
    with SessionLocal() as s:
        boss = User(
            username="entryboss",
            password_hash=hash_password(pw),
            role=1,
            is_super=True,
            created_at=utcnow(),
        )
        bobby = User(username="entrybob", password_hash=hash_password(pw), created_at=utcnow())
        s.add_all([boss, bobby])
        s.commit()
        boss_id, boss_ver = boss.id, boss.token_version
    admin_cookie = f"{settings.COOKIE_NAME}={create_token(boss_id, boss_ver)}"

    port = free_port()
    base = f"http://127.0.0.1:{port}"
    env = os.environ.copy()
    env.update(
        {
            "PORT": str(port),
            "ADMIN_PORT": "0",  # 0 = 不分离，后台仍在主站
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
        check("单端口实例已启动", True, base)

        print("\n[A] 单端口不注入分离标记")
        code, html = get(f"{base}/")
        check("首页 200", code == 200, str(code))
        check("没有 NO_ADMIN 标记", "__CLOUDNETP_NO_ADMIN__" not in html)
        check("没有 ADMIN_PORT 标记", "__CLOUDNETP_ADMIN_PORT__" not in html)

        print("\n[B] 管理员登录后的选择")
        from playwright.sync_api import sync_playwright

        errors: list[str] = []
        with sync_playwright() as p:
            try:
                browser = p.chromium.launch(channel="chrome", headless=True)
            except Exception:
                browser = p.chromium.launch(executable_path=CHROME, headless=True)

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

            ctx = browser.new_context(viewport={"width": 1440, "height": 950})
            page = ctx.new_page()
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            page.goto(f"{base}/", wait_until="domcontentloaded")
            fill_login(page, "entryboss")
            page.wait_for_selector('[data-entry="admin"]', timeout=25000)
            title = page.locator(".auth-card__title").inner_text().strip()
            check("管理员登录后在登录页出现选择", title == "选择进入方式", title)
            check("选择时还没进网盘", page.locator("#shell").is_hidden())
            check(
                "两个选项都在",
                page.locator('[data-entry="admin"]').count() == 1
                and page.locator('[data-entry="cloud"]').count() == 1,
            )
            page.screenshot(path=str(OUT / "entry_choice.png"))
            page.locator('[data-entry="cloud"]').click()
            page.wait_for_selector("#shell:not([hidden])", timeout=25000)
            page.wait_for_timeout(300)
            check("选进入网盘后留在 #/files", page.url.endswith("#/files"), page.url)
            check("网盘界面正常显示", page.locator("#shell").is_visible())

            print("\n[C] 选「进入管理后台」")
            ctx.clear_cookies()
            page.goto(f"{base}/", wait_until="domcontentloaded")
            fill_login(page, "entryboss")
            page.wait_for_selector('[data-entry="admin"]', timeout=25000)
            page.locator('[data-entry="admin"]').click()
            page.wait_for_url(lambda url: url.endswith("#/admin"), timeout=30000)
            page.wait_for_selector("[data-tab]", timeout=25000)
            check("落到站内 #/admin", page.url.endswith("#/admin"), page.url)
            check("后台页签已渲染", page.locator("[data-tab]").count() > 0)
            nav_display = page.eval_on_selector("#nav", "el => getComputedStyle(el).display")
            check("单端口保留全局导航", nav_display != "none", nav_display)
            check("分类栏竖排 9 项", page.locator(".admin-nav [data-tab]").count() >= 9)
            page.screenshot(path=str(OUT / "entry_admin_site.png"))

            # 头像菜单里的「管理后台」也应能进（单端口走站内 hash）
            page.evaluate("location.hash = '#/files'")
            page.wait_for_timeout(600)
            page.click("#user-chip")
            page.wait_for_selector(".popover .menu-item", timeout=10000)
            page.locator(".popover .menu-item", has_text="管理后台").click()
            page.wait_for_selector("[data-tab]", timeout=15000)
            check("用户菜单的管理后台入口可用", page.url.endswith("#/admin"), page.url)

            print("\n[C2] 系统设置二级标签")
            page.click('[data-tab="settings"]')
            page.wait_for_selector('.admin-subtab[data-settings-section="site"]', timeout=20000)
            check("三个分组标签齐全", page.locator(".admin-subtab").count() == 3)
            check("默认在「站点」组", page.locator('[data-card="site"]').is_visible())
            check("「功能」组默认隐藏", page.locator('[data-card="limits"]').is_hidden())
            check("「系统」组默认隐藏", page.locator('[data-card="ai"]').is_hidden())
            page.click('.admin-subtab[data-settings-section="feature"]')
            page.wait_for_timeout(300)
            check("切「功能」显示配额卡", page.locator('[data-card="limits"]').is_visible())
            check("切「功能」显示申诉次数卡", page.locator('[data-card="appeal"]').is_visible())
            appeal_card = page.locator('[data-card="appeal"]')
            appeal_card.locator('[data-key="appealPerDay"]').fill("5")
            appeal_card.locator('[data-save="appeal"]').click()
            page.wait_for_timeout(1000)
            saved = page.evaluate(
                "async () => await (await fetch('/api/admin/settings', { credentials: 'include' })).json()"
            )
            check(
                "申诉次数保存生效",
                (saved.get("settings") or {}).get("appealPerDay") == 5,
                str((saved.get("settings") or {}).get("appealPerDay")),
            )
            check("切「功能」后站点卡隐藏", page.locator('[data-card="site"]').is_hidden())
            page.click('.admin-subtab[data-settings-section="system"]')
            page.wait_for_timeout(300)
            check(
                "切「系统」显示数据库 / AI 卡",
                page.locator('[data-card="db"]').is_visible()
                and page.locator('[data-card="ai"]').is_visible(),
            )
            check("切「系统」后功能卡隐藏", page.locator('[data-card="limits"]').is_hidden())
            check(
                "单端口下域名输入禁用",
                page.locator('[data-card="security"] [data-key="adminPublicUrl"]').is_disabled(),
            )
            check(
                "单端口下提示后台域名不生效",
                "单端口部署" in page.locator('[data-card="security"]').inner_text(),
            )
            page.screenshot(path=str(OUT / "entry_admin_settings_system.png"))
            check(
                "未滚动时二级标签无吸顶底色",
                "is-stuck" not in (page.locator(".admin-subtabs").get_attribute("class") or ""),
            )
            page.evaluate("document.querySelector('[data-panel]').scrollTop = 400")
            page.wait_for_timeout(300)
            check(
                "滚动后二级标签吸顶加玻璃底色",
                "is-stuck" in (page.locator(".admin-subtabs").get_attribute("class") or ""),
            )
            page.evaluate("document.querySelector('[data-panel]').scrollTop = 0")
            page.wait_for_timeout(300)
            check(
                "回到顶部后移除吸顶底色",
                "is-stuck" not in (page.locator(".admin-subtabs").get_attribute("class") or ""),
            )

            print("\n[C3] 审核分组")
            page.click('[data-tab="audit"]')
            page.wait_for_selector('.admin-subtab[data-audit-section="reports"]', timeout=20000)
            check("审核四个子页签", page.locator(".admin-subtab[data-audit-section]").count() == 4)
            check(
                "默认落在举报审核",
                page.locator('[data-audit-section="reports"]').evaluate(
                    "el => el.classList.contains('is-active')"
                ),
            )
            page.click('.admin-subtab[data-audit-section="ai"]')
            page.wait_for_selector("[data-ai-audit-card]", timeout=20000)
            check("AI 审核配置卡可见", page.locator("[data-ai-audit-card]").is_visible())
            check("AI 待审核队列可见", page.locator("[data-ai-audit-queue]").is_visible())
            page.click('.admin-subtab[data-audit-section="reports"]')
            page.wait_for_selector("[data-table]", timeout=20000)
            check("切回举报审核渲染列表", page.locator("[data-table]").count() == 1)
            page.screenshot(path=str(OUT / "entry_admin_audit.png"))
            ctx.close()

            print("\n[D] 普通账号不弹")
            nctx = browser.new_context(viewport={"width": 1440, "height": 950})
            npage = nctx.new_page()
            npage.on("pageerror", lambda exc: errors.append(str(exc)))
            npage.goto(f"{base}/", wait_until="domcontentloaded")
            fill_login(npage, "entrybob")
            npage.wait_for_selector("#shell:not([hidden])", timeout=25000)
            npage.wait_for_timeout(1200)
            check("普通账号登录不弹选择框", npage.locator("[data-entry]").count() == 0)
            nctx.close()

            print("\n[E] 第三方登录回跳（模拟）")
            # OAuth 是整页跳转：登录页点按钮写 sessionStorage 标记，回跳后 boot 消费。
            # 这里用「已有管理员会话 + 手工写标记」模拟回跳那一刻。
            octx = browser.new_context(viewport={"width": 1440, "height": 950})
            octx.add_cookies(
                [
                    {
                        "name": settings.COOKIE_NAME,
                        "value": admin_cookie.split("=", 1)[1],
                        "url": base,
                    }
                ]
            )
            opage = octx.new_page()
            opage.on("pageerror", lambda exc: errors.append(str(exc)))
            opage.goto(f"{base}/", wait_until="domcontentloaded")
            opage.wait_for_selector("#shell:not([hidden])", timeout=25000)
            opage.wait_for_timeout(600)
            check("普通刷新（无标记）不弹", opage.locator("[data-entry]").count() == 0)
            opage.evaluate("sessionStorage.setItem('cn:oauth-login', String(Date.now()))")
            opage.reload(wait_until="domcontentloaded")
            opage.wait_for_selector('[data-entry="admin"]', timeout=15000)
            check(
                "第三方登录回跳后在登录页出现选择",
                opage.locator(".auth-card__title").inner_text().strip() == "选择进入方式",
            )
            check(
                "标记只消费一次",
                opage.evaluate("sessionStorage.getItem('cn:oauth-login')") is None,
            )
            opage.locator('[data-entry="cloud"]').click()
            opage.wait_for_timeout(500)

            # 授权失败（302 回 ?oauth_error=）：标记要清掉，别留到下次
            opage.evaluate("sessionStorage.setItem('cn:oauth-login', String(Date.now()))")
            opage.goto(f"{base}/?oauth_error=denied", wait_until="domcontentloaded")
            opage.wait_for_timeout(1200)
            check(
                "授权失败会清掉标记",
                opage.evaluate("sessionStorage.getItem('cn:oauth-login')") is None,
            )
            octx.close()
            browser.close()

        print("\n[F] 控制台")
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
