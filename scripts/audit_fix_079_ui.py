# -*- coding: utf-8 -*-
"""0.6.79 前端竞态/交互修复回归（浏览器端到端，隔离临时库）。

  A. 聊天通知：没有任何历史消息的新账号，第一条新消息也能弹出提醒并推进游标
  B. 新手教程：双击高亮目标只进入下一步（不会连跳两步）
  C. 快传：双击「生成链接」只创建一条 drop
  D. 聊天会话切换：A 会话慢响应晚到不会覆盖当前 B 会话的消息流（会话代数守卫）
  E. 后台页签：系统设置慢响应晚到不会覆盖已切到的邮箱页

    ./.venv/Scripts/python.exe scripts/audit_fix_079_ui.py
"""
from __future__ import annotations

import json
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
CHROME = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
TMP = Path(tempfile.mkdtemp(prefix="cloudnetp-audit079ui-")).resolve()
DB = TMP / "ui.db"
os.environ.update(
    DATABASE_URL=f"sqlite:///{DB.as_posix()}",
    STORAGE_DIR=str(TMP / "storage"),
    DB_FALLBACK_ENABLED="0",
    DB_PROBE_INTERVAL="0",
    DB_MIRROR_INTERVAL="0",
    SECRET_KEY="audit079-ui-secret",
)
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
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def wait_up(base, proc, log_path):
    for _ in range(120):
        if proc.poll() is not None:
            return False
        try:
            with urllib.request.urlopen(base + "/api/version", timeout=2) as r:
                if r.status == 200:
                    return True
        except Exception:
            pass
        time.sleep(0.4)
    print(log_path.read_text(encoding="utf-8", errors="replace")[-1500:])
    return False


def main():
    from app import chat_service as cs
    from app.config import settings
    from app.db import SessionLocal, engine, ensure_schema
    from app.models import AdminAccount, AdminSettings, Friendship, User, UserSetting, utcnow
    from app.security import create_admin_token, create_token, hash_password

    ensure_schema(engine)
    with SessionLocal() as db:
        rows = {}
        for name, display, extra in (
            ("ui_notify", "通知员", {}),
            ("ui_sender", "发送者", {}),
            ("ui_tutor", "新同学", {}),
            ("ui_quick", "快传员", {}),
            ("ui_chat_a", "甲", {}),
            ("ui_chat_b", "乙", {}),
            ("ui_chat_c", "丙", {}),
            ("ui_admin", "管理员", {}),
        ):
            row = User(
                username=name,
                display_name=display,
                password_hash=hash_password("Passw0rd!2024"),
                email=f"{name}@example.test",
                email_verified=True,
                quota_bytes=4 * 1024**3,
                token_version=1,
                created_at=utcnow(),
                **extra,
            )
            db.add(row)
            rows[name] = row
        db.flush()
        admin_acc = AdminAccount(
            username="ui_admin",
            display_name="管理员",
            password_hash=hash_password("Passw0rd!2024"),
            is_super=True,
            disabled=False,
            permission_overrides={},
            token_version=1,
            created_at=utcnow(),
            updated_at=utcnow(),
        )
        db.add(admin_acc)
        db.flush()
        db.add(AdminSettings(admin_id=admin_acc.id, accent_style={}, mascot={}, ai_memories=[]))
        ids = {k: v.id for k, v in rows.items()}
        for a, b in (
            (rows["ui_notify"], rows["ui_sender"]),
            (rows["ui_chat_a"], rows["ui_chat_b"]),
            (rows["ui_chat_a"], rows["ui_chat_c"]),
        ):
            db.add(
                Friendship(
                    requester_id=a.id,
                    addressee_id=b.id,
                    status="accepted",
                    message="",
                    created_at=utcnow(),
                    updated_at=utcnow(),
                )
            )
        # 默认老用户（tutorial_done=None）不弹教程；只有 ui_tutor 是刚注册的新用户
        for key, row in rows.items():
            done = False if key == "ui_tutor" else None
            db.add(
                UserSetting(
                    user_id=row.id,
                    show_mascot=False,
                    tutorial_done=done,
                    quick_terms_at=utcnow() if key == "ui_quick" else None,
                )
            )
        db.flush()
        conv_ab = cs.get_or_create_direct(db, rows["ui_chat_a"], rows["ui_chat_b"].id)
        conv_ac = cs.get_or_create_direct(db, rows["ui_chat_a"], rows["ui_chat_c"].id)
        cs.send_message(db, rows["ui_chat_b"], conv_ab.id, body="这是乙会话的旧消息")
        cs.send_message(db, rows["ui_chat_c"], conv_ac.id, body="这是丙会话的新消息")
        db.commit()
        tokens = {k: create_token(v.id, v.token_version) for k, v in rows.items()}
        admin_token = create_admin_token(admin_acc.id, admin_acc.token_version)
        conv_ab_id, conv_ac_id = conv_ab.id, conv_ac.id

    port = free_port()
    base = f"http://127.0.0.1:{port}"
    env = {
        **os.environ,
        "HOST": "127.0.0.1",
        "PORT": str(port),
        "RELOAD": "false",
        "SECRET_KEY": settings.SECRET_KEY,
    }
    log_path = TMP / "server.log"
    log = open(log_path, "w", encoding="utf-8")
    proc = subprocess.Popen(
        [str(VENV_PY), "run.py"], cwd=str(ROOT), env=env, stdout=log, stderr=subprocess.STDOUT
    )

    def call(path, method="GET", body=None, tok=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(base + path, data=data, method=method)
        req.add_header("Content-Type", "application/json")
        if tok:
            req.add_header("Cookie", f"{settings.COOKIE_NAME}={tok}")
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.status, json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")

    def new_page(browser, user, *, init_script=""):
        ctx = browser.new_context(viewport={"width": 1280, "height": 900})
        cookies = [{"name": settings.COOKIE_NAME, "value": tokens[user], "url": base}]
        if user == "ui_admin":
            cookies.append({"name": "cloudnetp_admin_session", "value": admin_token, "url": base})
        ctx.add_cookies(cookies)
        page = ctx.new_page()
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.add_init_script(
            "try{localStorage.removeItem('cn:alertSeen')}catch(e){};"
            "Object.defineProperty(Document.prototype, 'hasFocus', {value: () => true, configurable: true});"
            + init_script
        )
        return ctx, page, errors

    try:
        if not wait_up(base, proc, log_path):
            raise SystemExit("服务没起来：" + str(log_path))
        from playwright.sync_api import sync_playwright

        with sync_playwright() as p:
            try:
                browser = p.chromium.launch(channel="chrome", headless=True)
            except Exception:
                browser = p.chromium.launch(executable_path=CHROME, headless=True)

            # ---------------- A. 第一条聊天通知 ----------------
            print("\n[A] 第一条聊天通知")
            st, data = call(
                "/api/chat/conversations/direct",
                "POST",
                {"userId": ids["ui_notify"]},
                tok=tokens["ui_sender"],
            )
            direct_id = data["conversation"]["id"]
            ctx, page, errors = new_page(browser, "ui_notify")
            page.goto(f"{base}/#/files", wait_until="domcontentloaded")
            page.wait_for_selector("#view-root", timeout=20000)
            # 等首轮 silent tick 把游标记成 0
            page.wait_for_function(
                "() => localStorage.getItem('cn:alertSeen') === '0'", timeout=15000
            )
            check("新账号首轮静默启动写入游标 0", page.evaluate("() => localStorage.getItem('cn:alertSeen')") == "0")
            st, sent = call(
                f"/api/chat/conversations/{direct_id}/messages",
                "POST",
                {"kind": "text", "body": "第一条新消息"},
                tok=tokens["ui_sender"],
            )
            check("发送第一条消息", st == 201, st)
            msg_id = int(sent["message"]["id"])
            page.evaluate("() => document.dispatchEvent(new Event('visibilitychange'))")
            page.wait_for_function(
                f"() => Number(localStorage.getItem('cn:alertSeen') || 0) >= {msg_id}",
                timeout=10000,
            )
            check("第一条消息触发提醒并推进游标", bool(page.locator(".notify-card").count()), page.locator(".notify-card").first.inner_text()[:60] if page.locator(".notify-card").count() else "")
            check("通知页无 JS 报错", not errors, str(errors[:2]))
            ctx.close()

            # ---------------- B. 教程双击只进下一步 ----------------
            print("\n[B] 新手教程双击")
            ctx, page, errors = new_page(browser, "ui_tutor")
            page.goto(base, wait_until="domcontentloaded")
            page.wait_for_selector(".tutorial", timeout=20000)
            page.wait_for_selector("[data-tut-cta]", timeout=5000)
            page.click("[data-tut-cta]")
            page.wait_for_selector(".tutorial__tip-title", timeout=5000)
            title2 = page.locator(".tutorial__tip-title").inner_text()
            check("进入第 2 步「我的文件」", "我的文件" in title2, title2)
            page.locator('.nav-item[data-route="files"]').dblclick()
            page.wait_for_timeout(700)
            title_after = page.locator(".tutorial__tip-title").inner_text() if page.locator(".tutorial__tip-title").count() else ""
            check("双击高亮目标只前进一步", "上传" in title_after and "快传" not in title_after, title_after)
            page.keyboard.press("Escape")
            page.wait_for_selector(".tutorial", state="detached", timeout=8000)
            check("教程页无 JS 报错", not errors, str(errors[:2]))
            ctx.close()

            # ---------------- C. 快传生成按钮双击 ----------------
            print("\n[C] 快传生成按钮双击")
            ctx, page, errors = new_page(browser, "ui_quick")
            page.goto(f"{base}/#/quick", wait_until="domcontentloaded")
            page.wait_for_selector('[data-act="new-drop"]', timeout=20000)
            page.evaluate(
                "() => { const b = document.querySelector('[data-act=\"new-drop\"]'); b.click(); b.click(); }"
            )
            page.wait_for_timeout(900)
            _, drops = call("/api/quick/drops", tok=tokens["ui_quick"])
            items = drops.get("items") or []
            check("双击只创建一条 drop", len(items) == 1, str(len(items)))
            check("快传页无 JS 报错", not errors, str(errors[:2]))
            ctx.close()

            # ---------------- D. 会话切换慢响应不串流 ----------------
            print("\n[D] 聊天会话切换守卫")
            inject = (
                "window.__slowConv = "
                + str(conv_ab_id)
                + ";\n"
                + """
                (() => {
                  const orig = window.fetch.bind(window);
                  window.fetch = (...args) => {
                    const url = typeof args[0] === 'string' ? args[0] : (args[0] && args[0].url) || '';
                    if (url.includes('/conversations/' + window.__slowConv + '/messages')) {
                      return new Promise((resolve, reject) => {
                        setTimeout(() => orig(...args).then(resolve, reject), 900);
                      });
                    }
                    return orig(...args);
                  };
                })();
                """
            )
            ctx, page, errors = new_page(browser, "ui_chat_a", init_script=inject)
            page.goto(f"{base}/#/chat", wait_until="domcontentloaded")
            page.wait_for_selector(f'.chat-item[data-conv="{conv_ab_id}"]', timeout=20000)
            page.locator(f'.chat-item[data-conv="{conv_ab_id}"]').click()
            page.wait_for_timeout(80)
            page.locator(f'.chat-item[data-conv="{conv_ac_id}"]').click()
            page.wait_for_selector(".chat-feed .msg[data-mid]", timeout=15000)
            page.wait_for_timeout(1400)
            feed_text = page.locator("[data-feed-list]").inner_text()
            check("切到当前会话后显示的是当前会话消息", "这是丙会话的新消息" in feed_text, feed_text[:80])
            check("旧会话慢响应没覆盖当前消息流", "这是乙会话的旧消息" not in feed_text, feed_text[:120])
            check("聊天切换页无 JS 报错", not errors, str(errors[:2]))
            ctx.close()

            # ---------------- E. 后台页签慢响应不覆盖 ----------------
            print("\n[E] 后台页签异步回包守卫")
            inject = """
                (() => {
                  const orig = window.fetch.bind(window);
                  window.fetch = (...args) => {
                    const url = typeof args[0] === 'string' ? args[0] : (args[0] && args[0].url) || '';
                    if (url.endsWith('/api/admin/settings')) {
                      return new Promise((resolve, reject) => {
                        setTimeout(() => orig(...args).then(resolve, reject), 900);
                      });
                    }
                    return orig(...args);
                  };
                })();
            """
            ctx, page, errors = new_page(browser, "ui_admin", init_script=inject)
            page.goto(f"{base}/#/admin", wait_until="domcontentloaded")
            page.wait_for_selector('[data-tab="settings"]', timeout=20000)
            page.click('[data-tab="settings"]')
            page.wait_for_timeout(80)
            page.click('[data-tab="mail"]')
            page.wait_for_selector('[data-card="mail"]', timeout=15000)
            page.wait_for_timeout(1200)
            check("切到邮箱页后仍显示邮箱卡片", page.locator('[data-card="mail"]').is_visible())
            check("慢响应没有把页面覆盖回设置卡片", page.locator('[data-card="site"]').count() == 0)
            check("后台页无 JS 报错", not errors, str(errors[:2]))
            ctx.close()
            browser.close()
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        log.close()
        import shutil

        shutil.rmtree(TMP, ignore_errors=True)

    print(f"\n===== {PASS} 通过 / {FAIL} 失败 =====")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
