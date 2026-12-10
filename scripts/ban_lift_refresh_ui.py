# -*- coding: utf-8 -*-
"""解封自动刷新 UI 回归：管理员解封后，前端自己发现并回到正常状态。

临时库（不动 dev.db）+ 独立实例 + Playwright：

  A. 在线用户被封 → 遮罩挡住；管理员解封 → 遮罩自动撤掉 + 页面自动重载回网盘
  B. 封禁原因被管理员改判 → 遮罩文案就地更新（不用等下一轮）
  C. 申诉页停留期间：轮询不打断正在写的申诉；管理员解封后自动返回登录页/网盘

    ./.venv/Scripts/python.exe scripts/ban_lift_refresh_ui.py
"""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from datetime import timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
VENV_PY = ROOT / ".venv" / "Scripts" / "python.exe"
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
    print(log_path.read_text(encoding="utf-8", errors="replace")[-1500:])
    return False


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="cloudnetp-banlift-")).resolve()
    db_path = tmp / "ui.db"
    os.environ["DATABASE_URL"] = f"sqlite:///{db_path.as_posix()}"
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
    with SessionLocal() as db:
        boss = User(
            username="liftboss",
            password_hash=hash_password(pw),
            role=1,
            is_super=True,
            quota_bytes=5 * 1024**3,
            created_at=utcnow(),
        )
        bob = User(
            username="liftbob",
            password_hash=hash_password(pw),
            quota_bytes=5 * 1024**3,
            created_at=utcnow(),
        )
        carol = User(
            username="liftcarol",
            password_hash=hash_password(pw),
            quota_bytes=5 * 1024**3,
            created_at=utcnow(),
        )
        db.add_all([boss, bob, carol])
        db.commit()
        for u in (boss, bob, carol):
            db.refresh(u)
        boss_id, bob_id, carol_id = boss.id, bob.id, carol.id
        admin_cookie = create_token(boss.id, boss.token_version)

        # carol 先被封：登录时应该被拒并进申诉页
        carol.banned = True
        carol.ban_reason = "上传违规文件（测试）"
        carol.banned_at = utcnow()
        carol.ban_until = utcnow() + timedelta(days=7)
        carol.banned_by = boss_id
        db.commit()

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
            "DB_FALLBACK_ENABLED": "0",
            "DB_PROBE_INTERVAL": "0",
            "DB_MIRROR_INTERVAL": "0",
            "SECRET_KEY": settings.SECRET_KEY,
        }
    )
    log_path = tmp / "server.log"
    log_file = open(log_path, "w", encoding="utf-8", errors="replace")
    proc = subprocess.Popen(
        [str(VENV_PY), "main.py"], cwd=str(ROOT), env=env, stdout=log_file, stderr=subprocess.STDOUT
    )

    from playwright.sync_api import sync_playwright

    try:
        if not wait_up(base, proc, log_path):
            raise SystemExit("服务没起来，看日志：" + str(log_path))

        with sync_playwright() as p:
            try:
                browser = p.chromium.launch(channel="chrome", headless=True)
            except Exception:
                browser = p.chromium.launch(executable_path=CHROME, headless=True)

            errors: list[str] = []

            def watch(page, bucket: list[str]) -> None:
                page.on("pageerror", lambda exc: bucket.append(str(exc)))
                page.on(
                    "console",
                    lambda msg: bucket.append(msg.text)
                    if msg.type == "error" and not msg.text.startswith("Failed to load resource")
                    else None,
                )

            admin_ctx = browser.new_context(viewport={"width": 1440, "height": 1000})
            admin_ctx.add_cookies([{"name": settings.COOKIE_NAME, "value": admin_cookie, "url": base}])
            apage = admin_ctx.new_page()
            watch(apage, errors)

            # ---------------- A/B：在线被封 → 解封自动刷新 ----------------
            print("\n[A] 在线用户被封 → 解封后遮罩自己撤掉并重载")
            bob_ctx = browser.new_context(viewport={"width": 1280, "height": 900}, device_scale_factor=2)
            bpage = bob_ctx.new_page()
            watch(bpage, errors)
            resp = bob_ctx.request.post(
                f"{base}/api/auth/login", data={"username": "liftbob", "password": pw}
            )
            check("bob 登录成功", resp.status == 200, str(resp.status))
            bpage.goto(f"{base}/#/files", wait_until="domcontentloaded")
            bpage.wait_for_selector("#shell:not([hidden])", timeout=20000)

            ban_resp = admin_ctx.request.patch(
                f"{base}/api/admin/users/{bob_id}",
                data={"banned": True, "banReason": "在线封禁测试", "banDays": 3},
            )
            check("管理员封禁成功", ban_resp.status == 200, f"{ban_resp.status} {ban_resp.text()[:80]}")
            bpage.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
            bpage.wait_for_selector(".ban-host.is-open .ban-card", timeout=20000)
            check("弹出封禁遮罩", "在线封禁测试" in bpage.locator(".ban-card").inner_text())

            print("\n[B] 改判后遮罩文案就地更新")
            reban = admin_ctx.request.patch(
                f"{base}/api/admin/users/{bob_id}",
                data={"banned": True, "banReason": "改判：多次违规", "banDays": 10},
            )
            check("管理员改判成功", reban.status == 200, str(reban.status))
            bpage.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
            try:
                bpage.wait_for_function(
                    "() => document.querySelector('.ban-card')?.textContent.includes('改判：多次违规')",
                    timeout=15000,
                )
                check("遮罩原因已更新", True)
            except Exception:
                check("遮罩原因已更新", False, bpage.locator(".ban-card").inner_text()[:120])

            print("\n[A2] 管理员解封 → 自动撤遮罩 + 自动刷新")
            # 打一个只在当前文档存在的标记：页面真的重载了它就会消失
            bpage.evaluate("window.__liftProbe = 'before'")
            unban = admin_ctx.request.patch(
                f"{base}/api/admin/users/{bob_id}", data={"banned": False}
            )
            check("管理员解封成功", unban.status == 200, str(unban.status))
            bpage.wait_for_function("() => !document.querySelector('.ban-host.is-open')", timeout=30000)
            check("遮罩已自动撤掉", bpage.locator(".ban-card").count() == 0)
            bpage.wait_for_function(
                "() => typeof window.__liftProbe === 'undefined'", timeout=20000
            )
            check("页面已自动重载", True)
            bpage.wait_for_selector("#shell:not([hidden])", timeout=25000)
            check("重载后回到网盘", bpage.locator("#shell").is_visible())
            check("不再是封禁状态", bpage.locator(".ban-card").count() == 0)
            bpage.screenshot(path=str(OUT / "ban_lift_back_to_app.png"))

            # ---------------- C：申诉页停留期间的轮询行为 ----------------
            print("\n[C] 被封用户停在申诉页 → 解封后自动返回")
            carol_ctx = browser.new_context(viewport={"width": 1280, "height": 1000}, device_scale_factor=2)
            cpage = carol_ctx.new_page()
            watch(cpage, errors)
            cpage.goto(f"{base}/", wait_until="domcontentloaded")
            cpage.wait_for_selector('[name="account"]', timeout=20000)
            cpage.fill('[name="account"]', "liftcarol")
            cpage.fill('[name="password"]', pw)
            if not cpage.is_checked("[data-agree]"):
                cpage.check("[data-agree]")
            cpage.click("[data-submit]")
            cpage.wait_for_selector(".appeal-card", timeout=20000)
            check("登录被拒进申诉页", cpage.url.endswith("#/appeal"), cpage.url)

            typed = "我在写申诉，轮询别把我正在打字的框清空"
            cpage.fill("[data-msg]", typed)
            # 等过一轮 30s 轮询：内容没变就不该重画，输入必须还在
            cpage.wait_for_timeout(32000)
            kept = cpage.locator("[data-msg]").input_value()
            check("轮询不打断输入", kept == typed, kept[:40])
            check("轮询后仍停在申诉页", cpage.locator(".appeal-card").count() == 1)

            unban2 = admin_ctx.request.patch(
                f"{base}/api/admin/users/{carol_id}", data={"banned": False}
            )
            check("管理员解封 carol", unban2.status == 200, str(unban2.status))
            cpage.wait_for_url(lambda url: not url.endswith("#/appeal"), timeout=40000)
            check("申诉页自动离开", not cpage.url.endswith("#/appeal"), cpage.url)
            cpage.wait_for_selector('[name="account"]', timeout=20000)
            check("落到登录页（无会话）", cpage.locator('[name="account"]').count() == 1)
            cpage.screenshot(path=str(OUT / "ban_lift_after_appeal.png"))

            print("\n[D] 控制台")
            check("没有 JS 报错", not errors, str(errors[:3]))

            bob_ctx.close()
            carol_ctx.close()
            admin_ctx.close()
            browser.close()

    finally:
        proc.terminate()
        try:
            proc.wait(timeout=8)
        except subprocess.TimeoutExpired:
            proc.kill()
        log_file.close()

    print(f"\n===== {PASS} 通过 / {FAIL} 失败 =====")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
