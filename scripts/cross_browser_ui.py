# -*- coding: utf-8 -*-
"""跨浏览器基础冒烟：Chromium / Firefox / WebKit（Playwright）。

启一个隔离临时实例，用 Playwright 各引擎打开登录页，检查：
  - 页面能正常渲染登录表单（#auth-root / [data-form] 可见）
  - 390px 手机视口没有横向溢出
  - 切换 English 后布局仍不溢出、选择器可点
  - 控制台无未捕获 JS 错误
任一引擎启动失败（本机未安装对应浏览器）会记为 SKIP 而不是失败；
CI 工作流 browser-smoke.yml 会先 `playwright install chromium firefox webkit`。

    ./.venv/Scripts/python.exe scripts/cross_browser_ui.py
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
sys.path.insert(0, str(ROOT))

RUNNER = r"""
import sys
sys.path.insert(0, sys.argv[1])
import uvicorn
import app.main as m
uvicorn.run(m.app, host="127.0.0.1", port=int(sys.argv[2]), log_level="warning")
"""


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
            time.sleep(0.25)
    return False


def main() -> int:
    try:
        from playwright.sync_api import sync_playwright
    except Exception as exc:  # noqa: BLE001
        print(f"SKIP: 未安装 playwright（pip install -r requirements-dev.txt）：{exc}")
        return 0

    tmp = Path(tempfile.mkdtemp(prefix="cloudnetp-xbrowser-"))
    port = free_port()
    base = f"http://127.0.0.1:{port}"
    log_path = tmp / "server.log"
    env = dict(os.environ)
    env.update(
        DATABASE_URL=f"sqlite:///{(tmp / 'xb.db').as_posix()}",
        STORAGE_DIR=str(tmp / "storage"),
        DB_FALLBACK_ENABLED="0",
        DB_PROBE_INTERVAL="0",
        DB_MIRROR_INTERVAL="0",
        SECRET_KEY="cross-browser-smoke-secret",
        SHARED_STATE_BACKEND="db",
        PYTHONUTF8="1",
    )
    passed = skipped = failed = 0
    log_fh = log_path.open("w", encoding="utf-8")
    proc = subprocess.Popen(
        [sys.executable, "-c", RUNNER, str(ROOT), str(port)],
        cwd=str(ROOT),
        env=env,
        stdout=log_fh,
        stderr=subprocess.STDOUT,
    )
    try:
        if not wait_up(base, proc, log_path):
            print("FAIL: 隔离测试实例启动失败")
            print(log_path.read_text(encoding="utf-8", errors="replace")[-1200:])
            return 1
        with sync_playwright() as pw:
            for engine_name in ("chromium", "firefox", "webkit"):
                engine = getattr(pw, engine_name)
                try:
                    browser = engine.launch(headless=True)
                except Exception as exc:  # noqa: BLE001
                    print(f"SKIP [{engine_name}] 浏览器未安装/无法启动：{str(exc).splitlines()[0]}")
                    skipped += 1
                    continue
                errors: list[str] = []
                try:
                    page = browser.new_page(viewport={"width": 390, "height": 844})
                    page.on("pageerror", lambda exc: errors.append(str(exc)))
                    # 未登录打开登录页时 /api/me 的 401 会被浏览器记为一条资源加载失败，
                    # 属于预期状态而非 JS 报错，过滤掉；其它 console.error 仍算失败
                    page.on(
                        "console",
                        lambda msg: errors.append(msg.text)
                        if msg.type == "error" and "Failed to load resource" not in msg.text
                        else None,
                    )
                    page.goto(base + "/", wait_until="networkidle", timeout=30000)
                    page.wait_for_selector("#auth-root [data-form]", state="visible", timeout=15000)
                    overflow = page.evaluate(
                        "() => document.documentElement.scrollWidth - window.innerWidth"
                    )
                    if overflow > 1:
                        errors.append(f"登录页 390px 横向溢出 {overflow}px")
                    # 切英文：按钮应可点，布局仍不溢出
                    page.locator('[data-auth-lang="en-US"]').click()
                    page.wait_for_timeout(250)
                    overflow_en = page.evaluate(
                        "() => document.documentElement.scrollWidth - window.innerWidth"
                    )
                    if overflow_en > 1:
                        errors.append(f"英文登录页 390px 横向溢出 {overflow_en}px")
                    if not page.locator("#auth-root [data-form]").is_visible():
                        errors.append("切英文后登录表单不可见")
                    if errors:
                        failed += 1
                        print(f"FAIL [{engine_name}] {'; '.join(errors[:3])}")
                    else:
                        passed += 1
                        print(f"OK   [{engine_name}] 登录页渲染 / 390px 布局 / 英文切换通过")
                except Exception as exc:  # noqa: BLE001
                    failed += 1
                    print(f"FAIL [{engine_name}] 浏览器断言异常：{exc}")
                finally:
                    browser.close()
        print(f"\n跨浏览器结果：通过 {passed}，跳过 {skipped}，失败 {failed}")
        return 1 if failed else 0
    finally:
        try:
            proc.terminate()
            proc.wait(timeout=8)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        log_fh.close()
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
