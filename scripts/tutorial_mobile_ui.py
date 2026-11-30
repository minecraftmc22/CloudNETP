# -*- coding: utf-8 -*-
"""新手教程手机端专项检查（0.6.21 聚光灯引导）。

390×844 视口（iPhone 12/13 尺寸）逐步走完教程，断言：
- 欢迎卡完整在视口内；
- 每个聚光灯步：高亮圈对准目标元素、说明卡完整在视口内且不压住高亮目标；
- 页面无水平溢出；点击高亮入口可走完全程（真实导航）；无 JS 报错。

    ./.venv/Scripts/python.exe scripts/tutorial_mobile_ui.py
"""
from __future__ import annotations

import os
import socket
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
    tmp = Path(tempfile.mkdtemp(prefix="cloudnetp-tutm-")).resolve()
    db_path = tmp / "ui.db"
    os.environ["DATABASE_URL"] = f"sqlite:///{db_path.as_posix()}"
    os.environ["STORAGE_DIR"] = str(tmp / "storage")
    os.environ["DB_FALLBACK_ENABLED"] = "0"
    os.environ["DB_PROBE_INTERVAL"] = "0"
    os.environ["DB_MIRROR_INTERVAL"] = "0"

    sys.path.insert(0, str(ROOT))
    from app.config import settings
    from app.db import SessionLocal, engine, ensure_schema
    from app.models import User, UserSetting, utcnow
    from app.security import create_token, hash_password

    ensure_schema(engine)
    with SessionLocal() as db:
        row = User(
            username="tut_mobile",
            display_name="tut_mobile",
            password_hash=hash_password("Passw0rd!2024"),
            email="tutmobile@example.com",
            email_verified=True,
            role=0,
            quota_bytes=1024**3,
            token_version=1,
            created_at=utcnow(),
        )
        db.add(row)
        db.commit()
        db.add(UserSetting(user_id=row.id, tutorial_done=False))
        token = create_token(row.id, row.token_version)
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

    from playwright.sync_api import sync_playwright

    try:
        if not wait_up(base, proc, log_path):
            raise SystemExit("服务没起来")

        with sync_playwright() as p:
            browser = p.chromium.launch(channel="chrome", headless=True)
            errors: list[str] = []
            ctx = browser.new_context(
                viewport={"width": 390, "height": 844},
                is_mobile=True,
                has_touch=True,
                device_scale_factor=2,
            )
            ctx.add_cookies([{"name": settings.COOKIE_NAME, "value": token, "url": base}])
            page = ctx.new_page()
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            page.goto(f"{base}/#/files", wait_until="domcontentloaded")
            page.wait_for_selector(".view-title", timeout=20000)

            # ---- 欢迎卡 ----
            try:
                page.wait_for_selector(".tutorial__card", timeout=6000)
                check("手机端新用户自动弹欢迎卡", True)
            except Exception:
                check("手机端新用户自动弹欢迎卡", False)
            card_fit = page.evaluate(
                """() => {
                  const r = document.querySelector('.tutorial__card').getBoundingClientRect();
                  return r.left >= 0 && r.top >= 0
                    && r.right <= window.innerWidth + 1 && r.bottom <= window.innerHeight + 1;
                }"""
            )
            check("欢迎卡完整在视口内", card_fit)
            page.screenshot(path=str(OUT / "tutorial_mobile_welcome.png"))

            page.click("[data-tut-cta]")  # 开始体验
            page.wait_for_selector(".tutorial__ring", timeout=5000)

            # 逐个点击高亮入口：点击后教程进入下一步，圈/说明卡要对准**下一步**的目标
            # 新教程：files → 上传实战 → quick → chat → settings → CDP娘 → 收尾
            # （聊天输入框无会话自动跳过）
            steps_chain = [
                # (被点元素的选择器或路由, 下一步标题, 下一步目标选择器)
                ('.nav-item[data-route="files"]', "动手试试：上传一个文件", '#view-root [data-act="upload"]'),
                ('#view-root [data-act="upload"]', "快传", '.nav-item[data-route="quick"]'),
                ('.nav-item[data-route="quick"]', "聊天", '.nav-item[data-route="chat"]'),
                ('.nav-item[data-route="chat"]', "设置", '.nav-item[data-route="settings"]'),
            ]

            def spotlight_checks(selector: str, step_name: str) -> None:
                stats = page.evaluate(
                    """(selector) => {
                      const target = document.querySelector(selector);
                      const ring = document.querySelector('.tutorial__ring');
                      const tip = document.querySelector('.tutorial__tip');
                      const nr = target.getBoundingClientRect();
                      const rr = ring.getBoundingClientRect();
                      const tr = tip.getBoundingClientRect();
                      return {
                        ringOnTarget:
                          Math.abs(rr.left - (nr.left - 8)) <= 2
                          && Math.abs(rr.top - (nr.top - 8)) <= 2,
                        tipInViewport:
                          tr.left >= 0 && tr.top >= 0
                          && tr.right <= window.innerWidth + 1
                          && tr.bottom <= window.innerHeight + 1,
                        tipNotCoverTarget:
                          !(tr.left < nr.right && tr.right > nr.left
                            && tr.top < nr.bottom && tr.bottom > nr.top),
                      };
                    }""",
                    selector,
                )
                check(f"[{step_name}] 高亮圈对准目标", stats["ringOnTarget"])
                check(f"[{step_name}] 说明卡完整在视口内", stats["tipInViewport"])
                check(f"[{step_name}] 说明卡不压住高亮目标", stats["tipNotCoverTarget"])

            spotlight_checks('.nav-item[data-route="files"]', "我的文件")
            page.screenshot(path=str(OUT / "tutorial_mobile_spotlight.png"))
            overflow = page.evaluate(
                "() => document.scrollingElement.scrollWidth - window.innerWidth"
            )
            check("页面无水平溢出", overflow <= 1, f"{overflow}px")

            for clicked, next_title, next_target in steps_chain:
                if "upload" in clicked:
                    page.evaluate(
                        """() => document.querySelector('#view-root [data-act="upload"]')
                             .dispatchEvent(new MouseEvent('click', {bubbles: true, cancelable: true}))"""
                    )
                else:
                    page.click(clicked)
                page.wait_for_timeout(700)
                tip = page.locator(".tutorial__tip-title").inner_text()
                check(f"点击高亮项进入「{next_title}」", next_title in tip, tip)
                spotlight_checks(next_target, next_title)

            page.screenshot(path=str(OUT / "tutorial_mobile_settings.png"))
            page.click('.nav-item[data-route="settings"]')  # → CDP娘步（手机端可见）
            page.wait_for_timeout(700)
            if page.locator(".tutorial__ring").count():
                spotlight_checks("#mascot", "CDP娘")
                page.evaluate(
                    """() => document.querySelector('#mascot')
                         .dispatchEvent(new MouseEvent('click', {bubbles: true, cancelable: true}))"""
                )
                page.wait_for_timeout(700)
            page.wait_for_selector(".tutorial__card", timeout=5000)
            card_fit2 = page.evaluate(
                """() => {
                  const r = document.querySelector('.tutorial__card').getBoundingClientRect();
                  return r.left >= 0 && r.top >= 0
                    && r.right <= window.innerWidth + 1 && r.bottom <= window.innerHeight + 1;
                }"""
            )
            check("收尾卡完整在视口内", card_fit2)
            page.click("[data-tut-cta]")
            page.wait_for_timeout(600)
            check("走完后浮层关闭", page.locator(".tutorial").count() == 0)
            check("全程无 JS 报错", not errors, "; ".join(errors[:2]))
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


if __name__ == "__main__":
    raise SystemExit(main())
