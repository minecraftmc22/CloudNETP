# -*- coding: utf-8 -*-
"""0.6.80 前端竞态/交互回归（浏览器端到端，隔离临时库）。

  A. 文件列表：目录 A 慢响应 + 目录 B 快响应，B 渲染后遮罩立即收起、旧响应不覆盖
  B. 上传队列：秒传 init 响应在途时点暂停，不会把已秒传节点删掉
  C. 聊天轮询与发送交错：同一条新消息不会重复插入消息流
  D. 聊天图片上传：上传期间切到另一个会话，图片不会发错联系人，且提示未发送

    ./.venv/Scripts/python.exe scripts/audit_fix_080_ui.py
"""
from __future__ import annotations

import hashlib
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
TMP = Path(tempfile.mkdtemp(prefix="cloudnetp-audit080ui-")).resolve()
DB = TMP / "ui.db"
os.environ.update(
    DATABASE_URL=f"sqlite:///{DB.as_posix()}",
    STORAGE_DIR=str(TMP / "storage"),
    DB_FALLBACK_ENABLED="0",
    DB_PROBE_INTERVAL="0",
    DB_MIRROR_INTERVAL="0",
    SECRET_KEY="audit080-ui-secret",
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
    from app import chat_service as cs, storage
    from app.config import settings
    from app.db import SessionLocal, engine, ensure_schema
    from app.models import Blob, Friendship, Node, User, UserSetting, utcnow
    from app.security import create_token, hash_password

    ensure_schema(engine)
    with SessionLocal() as db:
        rows = {}
        for name, display in (
            ("ui_files", "文件页"),
            ("ui_upload", "上传页"),
            ("ui_chat_a", "甲"),
            ("ui_chat_b", "乙"),
            ("ui_chat_c", "丙"),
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
            )
            db.add(row)
            rows[name] = row
        db.flush()
        ids = {k: v.id for k, v in rows.items()}
        for key, row in rows.items():
            db.add(UserSetting(user_id=row.id, show_mascot=False, tutorial_done=None))
        for pair in (
            (rows["ui_chat_a"], rows["ui_chat_b"]),
            (rows["ui_chat_a"], rows["ui_chat_c"]),
        ):
            db.add(
                Friendship(
                    requester_id=pair[0].id,
                    addressee_id=pair[1].id,
                    status="accepted",
                    message="",
                    created_at=utcnow(),
                    updated_at=utcnow(),
                )
            )
        db.flush()
        # 文件页测试目录
        slow = Node(user_id=ids["ui_files"], parent_id=None, type="folder", name="慢目录", size=0, created_at=utcnow())
        fast = Node(user_id=ids["ui_files"], parent_id=None, type="folder", name="快目录", size=0, created_at=utcnow())
        db.add_all([slow, fast])
        db.flush()
        db.add_all([
            Node(user_id=ids["ui_files"], parent_id=slow.id, type="file", name="slowfile.txt", size=3, created_at=utcnow()),
            Node(user_id=ids["ui_files"], parent_id=fast.id, type="file", name="fastfile.txt", size=3, created_at=utcnow()),
        ])
        # 秒传种子 blob（只写物理文件，没有 Blob 行时 init.instant 会按 blob_exists 走秒传）
        instant_bytes = b"instant-pause-keep-content-080"
        instant_sha = hashlib.sha256(instant_bytes).hexdigest()
        blob_path = storage.blob_path(instant_sha)
        blob_path.parent.mkdir(parents=True, exist_ok=True)
        blob_path.write_bytes(instant_bytes)
        db.add(Blob(sha256=instant_sha, size=len(instant_bytes), ref_count=0))
        conv_ab = cs.get_or_create_direct(db, rows["ui_chat_a"], rows["ui_chat_b"].id)
        conv_ac = cs.get_or_create_direct(db, rows["ui_chat_a"], rows["ui_chat_c"].id)
        db.commit()
        tokens = {k: create_token(v.id, v.token_version) for k, v in rows.items()}
        slow_id, fast_id = slow.id, fast.id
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

    def new_page(browser, user, init_script=""):
        ctx = browser.new_context(viewport={"width": 1280, "height": 900})
        ctx.add_cookies([{"name": settings.COOKIE_NAME, "value": tokens[user], "url": base}])
        page = ctx.new_page()
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.add_init_script(
            "try{localStorage.setItem('tutorial_done','1')}catch(e){};"
            + init_script
        )
        return ctx, page, errors

    upload_file = TMP / "instant-pause-keep.bin"
    upload_file.write_bytes(b"instant-pause-keep-content-080")
    image_file = TMP / "switch-pic.png"
    # 1x1 PNG
    image_file.write_bytes(
        bytes.fromhex(
            "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
            "0000000d49444154789c63f8cfc0f01f00050001ff8993d53d0000000049454e44ae426082"
        )
    )

    try:
        if not wait_up(base, proc, log_path):
            raise SystemExit("服务没起来：" + str(log_path))
        from playwright.sync_api import sync_playwright

        with sync_playwright() as p:
            try:
                browser = p.chromium.launch(channel="chrome", headless=True)
            except Exception:
                browser = p.chromium.launch(executable_path=CHROME, headless=True)

            # ---------------- A. 文件列表加载遮罩 ----------------
            print("\n[A] 文件列表：慢请求 A + 快请求 B")
            inject = (
                "window.__slowFolder = "
                + str(slow_id)
                + ";\n"
                + """
                (() => {
                  const orig = window.fetch.bind(window);
                  window.fetch = (...args) => {
                    const url = typeof args[0] === 'string' ? args[0] : (args[0] && args[0].url) || '';
                    if (url.includes('/api/nodes?') && url.includes('parentId=' + window.__slowFolder)) {
                      return new Promise((resolve, reject) => {
                        setTimeout(() => orig(...args).then(resolve, reject), 1000);
                      });
                    }
                    return orig(...args);
                  };
                })();
                """
            )
            ctx, page, errors = new_page(browser, "ui_files", inject)
            page.goto(f"{base}/#/files", wait_until="domcontentloaded")
            page.wait_for_selector(f'[data-id="{slow_id}"]', timeout=20000)
            page.evaluate(
                f"""() => {{
                  const a = document.querySelector('[data-id="{slow_id}"]');
                  const b = document.querySelector('[data-id="{fast_id}"]');
                  a.dispatchEvent(new MouseEvent('dblclick', {{ bubbles: true }}));
                  b.dispatchEvent(new MouseEvent('dblclick', {{ bubbles: true }}));
                }}"""
            )
            page.wait_for_function(
                "() => document.querySelector('[data-loading]')?.hidden === true && document.body.innerText.includes('fastfile.txt')",
                timeout=12000,
            )
            loading_hidden = page.evaluate("() => document.querySelector('[data-loading]')?.hidden")
            check("快目录 B 返回后遮罩立即收起且显示快目录内容", loading_hidden is True)
            page.wait_for_timeout(1200)
            text = page.locator("[data-body]").inner_text()
            check("慢目录 A 晚到没有覆盖当前目录", "fastfile.txt" in text and "slowfile.txt" not in text, text[:80])
            check("文件页无 JS 报错", not errors, str(errors[:2]))
            ctx.close()

            # ---------------- B. 上传秒传 init 暂停 ----------------
            print("\n[B] 上传秒传 init 在途暂停不删节点")
            inject = """
                (() => {
                  const orig = window.fetch.bind(window);
                  window.fetch = (...args) => {
                    const url = typeof args[0] === 'string' ? args[0] : (args[0] && args[0].url) || '';
                    if (url.endsWith('/api/uploads/init')) {
                      return new Promise((resolve, reject) => {
                        setTimeout(() => orig(...args).then(resolve, reject), 700);
                      });
                    }
                    return orig(...args);
                  };
                })();
            """
            ctx, page, errors = new_page(browser, "ui_upload", inject)
            page.goto(f"{base}/#/files", wait_until="domcontentloaded")
            page.wait_for_selector("[data-file-input]", state="attached", timeout=20000)
            page.set_input_files("[data-file-input]", str(upload_file))
            page.wait_for_selector("[data-pause]", timeout=5000)
            page.locator("[data-pause]").first.click()
            page.wait_for_timeout(1600)
            _, listing = call("/api/nodes", tok=tokens["ui_upload"])
            names = [x["name"] for x in listing.get("items") or []]
            check("暂停秒传 init 后节点仍保留（未被当成取消删除）", upload_file.name in names, str(names))
            check("上传页无 JS 报错", not errors, str(errors[:2]))
            ctx.close()

            # ---------------- C. 聊天轮询/发送重复插入 ----------------
            print("\n[C] 聊天轮询与发送交错去重")
            inject = """
                (() => {
                  // 0.6.81 起聊天默认走 WebSocket；本用例专门回归断线时的 HTTP 轮询去重，
                  // 显式禁用 WebSocket 强制走轮询兜底分支。
                  window.WebSocket = undefined;
                  const orig = window.fetch.bind(window);
                  window.__pollStarted = false;
                  window.fetch = (...args) => {
                    const url = typeof args[0] === 'string' ? args[0] : (args[0] && args[0].url) || '';
                    if (url.includes('/messages?after=')) {
                      window.__pollStarted = true;
                      return new Promise((resolve, reject) => {
                        setTimeout(() => orig(...args).then(resolve, reject), 500);
                      });
                    }
                    return orig(...args);
                  };
                })();
            """
            ctx, page, errors = new_page(browser, "ui_chat_a", inject)
            page.goto(f"{base}/#/chat/{conv_ab_id}", wait_until="domcontentloaded")
            page.wait_for_selector(".chat-compose__input textarea[data-input]", timeout=20000)
            page.wait_for_function("() => window.__pollStarted === true", timeout=12000)
            page.fill(".chat-compose__input textarea[data-input]", "dedupe-msg-080")
            page.keyboard.press("Enter")
            page.wait_for_timeout(1500)
            bubbles = page.locator(".msg__bubble").all_inner_texts()
            count = sum(1 for b in bubbles if "dedupe-msg-080" in b)
            check("轮询与发送交错时消息只出现一次", count == 1, f"count={count} bubbles={bubbles[:4]}")
            check("聊天去重页无 JS 报错", not errors, str(errors[:2]))
            ctx.close()

            # ---------------- D. 图片上传期间切换会话 ----------------
            print("\n[D] 图片上传期间切换会话不发错人")
            inject = """
                (() => {
                  const orig = window.fetch.bind(window);
                  window.fetch = (...args) => {
                    const url = typeof args[0] === 'string' ? args[0] : (args[0] && args[0].url) || '';
                    if (url.includes('/api/chat/images')) {
                      return new Promise((resolve, reject) => {
                        setTimeout(() => orig(...args).then(resolve, reject), 700);
                      });
                    }
                    return orig(...args);
                  };
                })();
            """
            ctx, page, errors = new_page(browser, "ui_chat_a", inject)
            page.goto(f"{base}/#/chat/{conv_ab_id}", wait_until="domcontentloaded")
            page.wait_for_selector(f'.chat-item[data-conv="{conv_ac_id}"]', timeout=20000)
            page.wait_for_selector("[data-image-input]", state="attached", timeout=10000)
            page.set_input_files("[data-image-input]", str(image_file))
            page.wait_for_timeout(120)
            page.locator(f'.chat-item[data-conv="{conv_ac_id}"]').click()
            page.wait_for_timeout(1600)
            toast_text = " ".join(page.locator(".toast").all_inner_texts()) if page.locator(".toast").count() else ""
            check("切换会话后图片上传完成给出未发送提示", "会话已切换" in toast_text, toast_text[:80])
            _, msgs_ab = call(f"/api/chat/conversations/{conv_ab_id}/messages", tok=tokens["ui_chat_a"])
            _, msgs_ac = call(f"/api/chat/conversations/{conv_ac_id}/messages", tok=tokens["ui_chat_c"])
            imgs_ab = [m for m in msgs_ab.get("items", []) if m.get("kind") == "image"]
            imgs_ac = [m for m in msgs_ac.get("items", []) if m.get("kind") == "image"]
            check("图片不会发到切换后的错误联系人", len(imgs_ac) == 0, str(len(imgs_ac)))
            check("图片也不会误发到原会话", len(imgs_ab) == 0, str(len(imgs_ab)))
            check("图片切换页无 JS 报错", not errors, str(errors[:2]))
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
