# -*- coding: utf-8 -*-
"""新手教程回归（0.6.20）。

规则：
- 新注册用户（tutorial_done=False）登录后自动弹一次教程；
- 老用户（tutorial_done=NULL，升级前注册的）不自动弹；
- 教程可跳过（右上角 × / Esc），看完或跳过都记 tutorial_done=True，之后不再自动弹；
- 老用户可在「设置 → 账号 → 新手教程」随时重看。

    ./.venv/Scripts/python.exe scripts/tutorial_ui.py
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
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


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def wait_up(base: str, proc: subprocess.Popen, log_path: Path) -> bool:
    for _ in range(90):
        if proc.poll() is not None:
            return False
        try:
            with urllib.request.urlopen(f"{base}/api/version", timeout=2) as resp:
                if resp.status == 200:
                    return True
        except Exception:
            pass
        time.sleep(0.5)
    print(log_path.read_text(encoding="utf-8", errors="replace")[-1200:])
    return False


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="cloudnetp-tut-")).resolve()
    db_path = tmp / "ui.db"
    os.environ["DATABASE_URL"] = f"sqlite:///{db_path.as_posix()}"
    os.environ["STORAGE_DIR"] = str(tmp / "storage")
    os.environ["DB_FALLBACK_ENABLED"] = "0"
    os.environ["DB_PROBE_INTERVAL"] = "0"
    os.environ["DB_MIRROR_INTERVAL"] = "0"

    sys.path.insert(0, str(ROOT))
    from sqlalchemy import select

    from app.config import settings
    from app.db import SessionLocal, engine, ensure_schema
    from app.models import User, UserSetting, utcnow
    from app.security import create_token, hash_password

    ensure_schema(engine)
    with SessionLocal() as db:
        rows = {}
        # tut_old：老用户（NULL，不自动弹）；tut_new：新用户（False，自动弹）；
        # tut_skip：新用户走「跳过」路径
        for name, tut in (("tut_old", None), ("tut_new", False), ("tut_skip", False)):
            row = User(
                username=name,
                display_name=name,
                password_hash=hash_password("Passw0rd!2024"),
                email=f"{name}@example.com",
                email_verified=True,
                role=0,
                quota_bytes=1024**3,
                token_version=1,
                created_at=utcnow(),
            )
            db.add(row)
            rows[name] = (row, tut)
        db.commit()
        tokens = {}
        for name, (row, tut) in rows.items():
            db.add(UserSetting(user_id=row.id, tutorial_done=tut))
            tokens[name] = create_token(row.id, row.token_version)
        db.commit()
        uid_map = {name: row.id for name, (row, _) in rows.items()}

    port = free_port()
    base = f"http://127.0.0.1:{port}"
    env = os.environ.copy()
    env.update(
        {
            "DATABASE_URL": f"sqlite:///{db_path.as_posix()}",
            "STORAGE_DIR": str(tmp / "storage"),
            "HOST": "127.0.0.1",
            "PORT": str(port),
            "RELOAD": "false",
        }
    )
    log_path = tmp / "server.log"
    log_file = open(log_path, "w", encoding="utf-8", errors="replace")
    proc = subprocess.Popen(
        [str(VENV_PY), "-m", "uvicorn", "app.main:app", "--port", str(port)],
        cwd=str(ROOT),
        env=env,
        stdout=log_file,
        stderr=subprocess.STDOUT,
    )

    def tutorial_done_of(uid: int):
        with SessionLocal() as db:
            row = db.scalars(select(UserSetting).where(UserSetting.user_id == uid)).first()
            return None if row is None else row.tutorial_done

    from playwright.sync_api import sync_playwright

    try:
        if not wait_up(base, proc, log_path):
            raise SystemExit("服务没起来")

        with sync_playwright() as p:
            browser = p.chromium.launch(channel="chrome", headless=True)

            def open_page(token: str, errors):
                ctx = browser.new_context(viewport={"width": 1280, "height": 800})
                ctx.add_cookies([{"name": settings.COOKIE_NAME, "value": token, "url": base}])
                page = ctx.new_page()
                page.on("pageerror", lambda exc: errors.append(str(exc)))
                page.goto(f"{base}/#/files", wait_until="domcontentloaded")
                page.wait_for_selector(".view-title", timeout=20000)
                page.wait_for_timeout(600)
                return page

            # ---- 老用户：不自动弹 ----
            errors_old: list[str] = []
            page_old = open_page(tokens["tut_old"], errors_old)
            page_old.wait_for_timeout(2500)
            check(
                "老用户（tutorialDone=NULL）登录不自动弹教程",
                page_old.locator(".tutorial").count() == 0,
            )
            me_tut = page_old.evaluate(
                "async () => (await (await fetch('/api/me')).json()).user.settings.tutorialDone"
            )
            check("老用户接口返回 tutorialDone=null", me_tut is None, str(me_tut))

            # ---- 新用户：自动弹 → 聚光灯逐步点击走完 ----
            errors_new: list[str] = []
            page_new = open_page(tokens["tut_new"], errors_new)
            try:
                page_new.wait_for_selector(".tutorial__card", timeout=6000)
                check("新用户登录后自动弹教程（欢迎卡）", True)
            except Exception:
                check("新用户登录后自动弹教程（欢迎卡）", False)
            eyebrow = page_new.locator(".tutorial__eyebrow").inner_text()
            title1 = page_new.locator(".tutorial__title").inner_text()
            check("第一步是欢迎页", "欢迎" in eyebrow, eyebrow)
            check("欢迎卡有功能预告 chip", page_new.locator(".tutorial__chip").count() >= 2)
            page_new.screenshot(path=str(OUT / "tutorial_step1.png"))

            page_new.click("[data-tut-cta]")  # 开始体验
            page_new.wait_for_selector(".tutorial__ring", timeout=5000)
            check("欢迎后进入聚光灯形态", page_new.locator(".tutorial__ring").count() == 1)
            check("聚光灯有四条遮罩", page_new.locator(".tutorial__mask").count() == 4)
            first_route = page_new.locator(".tutorial__tip-title").inner_text()
            check("第一个高亮是「我的文件」", "我的文件" in first_route, first_route)

            # 高亮区外的导航被遮罩挡住：对「好友」项的位置取 elementFromPoint 应是遮罩
            blocked = page_new.evaluate(
                """() => {
                  const el = document.querySelector('.nav-item[data-route="friends"]');
                  const r = el.getBoundingClientRect();
                  const hit = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
                  return hit ? hit.className : "(none)";
                }"""
            )
            check("高亮区外的导航被遮罩挡住", "tutorial__mask" in str(blocked), str(blocked))
            check("误点位置没有触发跳转", "#/friends" not in page_new.url, page_new.url)

            page_new.screenshot(path=str(OUT / "tutorial_spotlight.png"))

            # 逐步点击高亮入口：真实导航/实战操作发生 + 教程自动进下一步
            # 新教程 9 步：欢迎 → files → 上传实战 → quick → chat → 发消息实战(无会话自动跳过)
            # → settings → CDP娘(隐藏自动跳过) → 收尾
            expect_chain = [
                ('.nav-item[data-route="files"]', "动手试试：上传一个文件"),
                ('#view-root [data-act="upload"]', "快传"),
                ('.nav-item[data-route="quick"]', "聊天"),
                ('.nav-item[data-route="chat"]', "设置"),
            ]
            for selector, next_title in expect_chain:
                if "upload" in selector:
                    # 上传按钮会弹系统文件选择框：用 dispatchEvent 放行点击但不弹窗
                    page_new.evaluate(
                        """() => document.querySelector('#view-root [data-act="upload"]')
                             .dispatchEvent(new MouseEvent('click', {bubbles: true, cancelable: true}))"""
                    )
                else:
                    page_new.click(selector)
                page_new.wait_for_timeout(700)  # 等导航 + 350ms 延迟进入下一步
                tip = page_new.locator(".tutorial__tip-title").inner_text()
                check(f"点击 {selector} 后进入「{next_title}」", next_title in tip, tip)
                # 新卡有要点列表与小技巧
                check(f"[{next_title}] 说明卡有功能要点", page_new.locator(".tutorial__bullets li").count() >= 2)

            page_new.click('.nav-item[data-route="settings"]')
            page_new.wait_for_timeout(700)
            check("点击入口时真实导航发生了", "#/settings" in page_new.url, page_new.url)
            # CDP娘默认可见（桌面端）→ 这一步也走掉；若隐藏则已自动跳到收尾卡
            if page_new.locator(".tutorial__ring").count():
                check("CDP娘步骤高亮看板娘", True)
                page_new.evaluate(
                    """() => document.querySelector('#mascot')
                         .dispatchEvent(new MouseEvent('click', {bubbles: true, cancelable: true}))"""
                )
                page_new.wait_for_timeout(700)
            page_new.wait_for_selector(".tutorial__card", timeout=5000)
            check("走完聚光灯后出现收尾卡", True)
            check("点击入口时真实导航发生了", "#/settings" in page_new.url, page_new.url)
            page_new.click("[data-tut-cta]")  # 开始使用
            page_new.wait_for_timeout(800)
            check("走完后浮层关闭", page_new.locator(".tutorial").count() == 0)
            check("走完后 tutorial_done 已记 True", tutorial_done_of(uid_map["tut_new"]) is True)
            page_new.reload(wait_until="domcontentloaded")
            page_new.wait_for_selector(".view-title", timeout=20000)
            page_new.wait_for_timeout(2500)
            check("再次登录不再自动弹", page_new.locator(".tutorial").count() == 0)

            # ---- 新用户：右上角 × 跳过 ----
            errors_skip: list[str] = []
            page_skip = open_page(tokens["tut_skip"], errors_skip)
            try:
                page_skip.wait_for_selector(".tutorial__card", timeout=6000)
                page_skip.click(".tutorial__skip")
                page_skip.wait_for_timeout(600)
                check("× 可跳过且浮层关闭", page_skip.locator(".tutorial").count() == 0)
                check("跳过后 tutorial_done 也记 True", tutorial_done_of(uid_map["tut_skip"]) is True)
            except Exception:
                check("× 可跳过且浮层关闭", False)

            # ---- 设置页重看入口 + Esc 关闭 ----
            page_old.goto(f"{base}/#/settings", wait_until="domcontentloaded")
            page_old.wait_for_selector("[data-settings-tab=\"account\"]", timeout=20000)
            page_old.click("[data-settings-tab=\"account\"]")
            page_old.wait_for_timeout(300)
            page_old.click("[data-act=\"tutorial\"]")
            try:
                page_old.wait_for_selector(".tutorial__card", timeout=5000)
                check("设置 → 账号 → 新手教程可重看", True)
                page_old.screenshot(path=str(OUT / "tutorial_replay.png"))
                page_old.keyboard.press("Escape")
                page_old.wait_for_timeout(600)
                check("Esc 也能关闭教程", page_old.locator(".tutorial").count() == 0)
            except Exception:
                check("设置 → 账号 → 新手教程可重看", False)
            # 重看不该把老用户的 NULL 影响成别的语义（重看只是看，不自动弹）
            check("老用户重看后仍不自动弹（刷新验证）",
                  not _auto_shows(browser, base, settings, tokens["tut_old"]))

            check("老用户页无 JS 报错", not errors_old, "; ".join(errors_old[:2]))
            check("新用户页无 JS 报错", not errors_new, "; ".join(errors_new[:2]))
            check("跳过用户页无 JS 报错", not errors_skip, "; ".join(errors_skip[:2]))
            browser.close()
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except Exception:
            proc.kill()
        log_file.close()

    print(f"\n结果: {PASS} 通过, {FAIL} 失败")
    return 1 if FAIL else 0


def _auto_shows(browser, base, settings, token) -> bool:
    """开个新页面等 2.5s，看教程是否自动弹出。"""
    ctx = browser.new_context(viewport={"width": 1280, "height": 800})
    ctx.add_cookies([{"name": settings.COOKIE_NAME, "value": token, "url": base}])
    page = ctx.new_page()
    page.goto(f"{base}/#/files", wait_until="domcontentloaded")
    page.wait_for_selector(".view-title", timeout=20000)
    page.wait_for_timeout(2500)
    shown = page.locator(".tutorial").count() > 0
    ctx.close()
    return shown


if __name__ == "__main__":
    raise SystemExit(main())
