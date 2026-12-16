# -*- coding: utf-8 -*-
"""云奈改文件后，我的文件 / 回收站页面「静默局部刷新」回归。

修复前：AI 工具改文件会派发 files:changed，文件页监听后走 load() 全量重绘：
  - 盖一层 .files-loading 遮罩并压暗列表，看起来像整页刷新
  - 清空当前选中、重置滚动
  - refreshUser() 触发 user:refresh → renderNav() 把整个导航侧栏重建一遍
而且切到回收站后，旧文件页的 files:changed 监听没解绑，监听还会响应当前页面。

回归断言：
  [A] 我的文件页派发 files:changed：不出现加载遮罩、body 节点不换、选中保留、
      侧栏节点不重建（只改数字），标题仍是「我的文件」
  [B] 回收站页派发 files:changed：标题与页头不被旧文件页监听串掉，仍然正常
  [C] 从我的文件切到回收站后派发事件：不会触发旧文件页的 /api/nodes 请求

    ./.venv/Scripts/python.exe scripts/ai_refresh_ui.py
"""
from __future__ import annotations

import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PY = ROOT / ".venv" / "Scripts" / "python.exe"
TMP = Path(tempfile.mkdtemp(prefix="cloudnetp-ai-refresh-"))
DB = TMP / "t.db"
sys.path.insert(0, str(ROOT))
urllib.request.install_opener(urllib.request.build_opener(urllib.request.ProxyHandler({})))

PASS = FAIL = 0


def check(label, ok, extra=""):
    global PASS, FAIL
    if ok:
        PASS += 1
        print(f"  OK   {label} {extra}")
    else:
        FAIL += 1
        print(f"  FAIL {label} {extra}")


def free_port() -> int:
    for _ in range(60):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            p = int(s.getsockname()[1])
        if p not in {6000, 6667, 10080} and p > 1024:
            return p
    return 18441


def main() -> int:
    os.environ.update(
        DATABASE_URL=f"sqlite:///{DB.as_posix()}",
        STORAGE_DIR=str(TMP / "storage"),
        DB_FALLBACK_ENABLED="0",
        DB_PROBE_INTERVAL="0",
        DB_MIRROR_INTERVAL="0",
        SECRET_KEY="ai-refresh-ui",
    )
    from app.db import SessionLocal, engine, ensure_schema
    from app.models import Node, User, UserSetting, utcnow
    from app.security import create_token, hash_password

    ensure_schema(engine)
    with SessionLocal() as db:
        user = User(
            username="refreshui",
            password_hash=hash_password("Passw0rd!2024"),
            display_name="刷新测试",
            created_at=utcnow(),
        )
        db.add(user)
        db.commit()
        db.refresh(user)
        db.add(UserSetting(user_id=user.id, tutorial_done=True))
        db.commit()
        db.add(
            Node(
                user_id=user.id,
                parent_id=None,
                type="folder",
                name="资料",
                created_at=utcnow(),
                updated_at=utcnow(),
            )
        )
        db.commit()
        uid = user.id
    token = create_token(uid, 1)

    port = free_port()
    base = f"http://127.0.0.1:{port}"
    env = {
        **os.environ,
        "PORT": str(port),
        "HOST": "127.0.0.1",
        "RELOAD": "false",
        "DB_FALLBACK_ENABLED": "0",
        "DB_PROBE_INTERVAL": "0",
        "DB_MIRROR_INTERVAL": "0",
        "SECRET_KEY": "ai-refresh-ui",
    }
    log_path = TMP / "server.log"
    log = open(log_path, "w", encoding="utf-8", errors="replace")
    proc = subprocess.Popen(
        [str(PY), "run.py"], cwd=str(ROOT), env=env, stdout=log, stderr=subprocess.STDOUT
    )
    try:
        for _ in range(160):
            try:
                with urllib.request.urlopen(base + "/api/version", timeout=2) as r:
                    if r.status == 200:
                        break
            except Exception:
                if proc.poll() is not None:
                    break
                time.sleep(0.25)
        else:
            print(log_path.read_text(encoding="utf-8", errors="replace")[-1500:])
            return 1

        from playwright.sync_api import sync_playwright

        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            ctx = browser.new_context(viewport={"width": 1280, "height": 900})
            ctx.add_cookies(
                [{"name": "cloudnetp_session", "value": token, "url": base}]
            )
            page = ctx.new_page()
            errors: list[str] = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.add_init_script(
                "document.addEventListener('DOMContentLoaded', () => {"
                "  const s = document.createElement('style');"
                "  s.textContent = '#mascot{display:none!important}';"
                "  document.head.appendChild(s);"
                "});"
            )

            print("\n[A] 我的文件：files:changed 必须静默刷新")
            page.goto(base + "/#/files", wait_until="domcontentloaded")
            page.wait_for_selector("[data-body]", timeout=15000)
            page.wait_for_timeout(1000)
            page.evaluate(
                """() => {
                  const rootEl = document.getElementById('view-root');
                  const body = rootEl.querySelector('[data-body]');
                  window.__bodyRef = body;
                  window.__nav = document.getElementById('nav');
                  window.__navItem = window.__nav.querySelector('.nav-item');
                  window.__navStorage = window.__nav.querySelector('.nav__storage');
                  window.__loadingSeen = false;
                  new MutationObserver(() => {
                    const overlay = document.querySelector('.files-loading');
                    if (overlay && !overlay.hidden) window.__loadingSeen = true;
                  }).observe(rootEl, { childList: true, subtree: true, attributes: true });
                  const item = rootEl.querySelector('.tile, .frow');
                  if (item) item.dispatchEvent(new MouseEvent('click', { bubbles: true }));
                }"""
            )
            page.wait_for_timeout(200)
            before = page.evaluate(
                "() => ({ selected: document.querySelectorAll('.is-selected').length })"
            )
            page.evaluate(
                "window.dispatchEvent(new CustomEvent('files:changed', { detail: { tool: 'create_folder' } }))"
            )
            page.wait_for_timeout(1400)
            after = page.evaluate(
                """() => {
                  const nav = document.getElementById('nav');
                  return {
                    bodySame: document.querySelector('[data-body]') === window.__bodyRef,
                    loadingSeen: window.__loadingSeen,
                    selected: document.querySelectorAll('.is-selected').length,
                    navItemSame: nav.querySelector('.nav-item') === window.__navItem,
                    navStorageSame: nav.querySelector('.nav__storage') === window.__navStorage,
                    title: document.querySelector('[data-title]')?.textContent?.trim() || '',
                  };
                }"""
            )
            check("不盖加载遮罩", not after["loadingSeen"], str(after["loadingSeen"]))
            check("列表容器不换（不是整页重绘）", after["bodySame"], str(after["bodySame"]))
            check(
                "选中项保留",
                after["selected"] == before["selected"] and before["selected"] >= 1,
                f'{before["selected"]} -> {after["selected"]}',
            )
            check("侧栏导航节点不重建", after["navItemSame"] and after["navStorageSame"], str(after))
            check("标题仍是我的文件", after["title"] == "我的文件", after["title"])

            print("\n[B] 回收站：files:changed 不得被旧文件页监听众串改")
            page.goto(base + "/#/trash", wait_until="domcontentloaded")
            page.wait_for_selector("[data-body]", timeout=15000)
            page.wait_for_timeout(800)
            page.evaluate(
                """() => {
                  window.__trashBody = document.querySelector('[data-body]');
                  window.__trashHead = document.querySelector('.view-head');
                }"""
            )
            page.evaluate(
                "window.dispatchEvent(new CustomEvent('files:changed', { detail: { tool: 'delete_item' } }))"
            )
            page.wait_for_timeout(1400)
            trash = page.evaluate(
                """() => ({
                  bodySame: document.querySelector('[data-body]') === window.__trashBody,
                  headSame: document.querySelector('.view-head') === window.__trashHead,
                  title: document.querySelector('[data-title]')?.textContent?.trim() || '',
                  mutatedToMyFiles: !!document.querySelector('[data-crumb]'),
                })"""
            )
            check("回收站页头没被重建", trash["headSame"], str(trash))
            check("回收站标题没被串成「我的文件」", trash["title"] == "回收站", trash["title"])
            check("没有出现文件页面包屑", not trash["mutatedToMyFiles"], str(trash))

            print("\n[C] 从我的文件切走：旧监听必须解绑，不再请求 /api/nodes")
            node_requests: list[str] = []

            def on_request(req):
                if "/api/nodes?" in req.url or req.url.endswith("/api/nodes"):
                    node_requests.append(req.url)

            page.on("request", on_request)
            page.goto(base + "/#/files", wait_until="domcontentloaded")
            page.wait_for_selector("[data-body]", timeout=15000)
            page.wait_for_timeout(800)
            page.goto(base + "/#/trash", wait_until="domcontentloaded")
            page.wait_for_selector("[data-body]", timeout=15000)
            page.wait_for_timeout(600)
            node_requests.clear()
            page.evaluate(
                "window.dispatchEvent(new CustomEvent('files:changed', { detail: { tool: 'delete_item' } }))"
            )
            page.wait_for_timeout(1400)
            check("回收站页派发事件不再请求 /api/nodes", not node_requests, str(node_requests[:2]))

            print("\n[D] 页面无 JS 报错")
            check("无前端报错", not errors, errors[:2])
            browser.close()
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        log.close()

    print(f"\n结果：{PASS} 项通过，{FAIL} 项失败")
    return 0 if not FAIL else 1


if __name__ == "__main__":
    raise SystemExit(main())
