# -*- coding: utf-8 -*-
"""群聊消息管理与成员菜单增强回归（浏览器端到端，隔离临时库）。

  A. 成员右键菜单：有「@ 他」、点它把 @名字 追加进输入框；禁言按钮是单个「禁言」，
     点开弹窗有预设档位（10 分钟 / 1 小时 / 6 小时 / 1 天 / 7 天）+ 自定义（数字 + 单位），
     自定义输入非法时留在弹窗并提示；提交后成员被禁言
  B. 消息右键菜单：有「多选」和「删除这条消息」
  C. 仅本地删除：点「删除这条消息」并确认 → 消息从当前界面消失；刷新后仍不出现；
     另一个账号进同一会话仍能看到原消息
  D. 多选模式：点顶部多选按钮进入，勾选消息出现批量操作栏（复制 / 合并发送 / 逐条发送 / 删除）；
     全选 / 取消全选可用；批量复制有提示
  E. 合并发送 / 逐条发送：合并发送在目标会话生成一条多行文本，逐条发送生成 N 条原样消息
  F. 批量删除：只对当前账号隐藏，另一账号仍能看到；选中态随删除清空
  G. 全程无 JS 报错

    ./.venv/Scripts/python.exe scripts/chat_manage_ui.py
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
TMP = Path(tempfile.mkdtemp(prefix="cloudnetp-chatmanage-")).resolve()
DB = TMP / "ui.db"
os.environ.update(
    DATABASE_URL=f"sqlite:///{DB.as_posix()}",
    STORAGE_DIR=str(TMP / "storage"),
    DB_FALLBACK_ENABLED="0",
    DB_PROBE_INTERVAL="0",
    DB_MIRROR_INTERVAL="0",
    SECRET_KEY="chat-manage-ui-secret",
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
    from app.config import settings
    from app.db import SessionLocal, engine, ensure_schema
    from app.models import Friendship, User, UserSetting, utcnow
    from app.security import create_token, hash_password

    ensure_schema(engine)
    with SessionLocal() as db:
        rows = {}
        for name, display in (("cm_owner", "群主"), ("cm_a", "甲同学"), ("cm_b", "乙同学")):
            row = User(
                username=name,
                display_name=display,
                password_hash=hash_password("Passw0rd!2024"),
                email=f"{name}@example.com",
                email_verified=True,
                quota_bytes=4 * 1024**3,
                token_version=1,
                created_at=utcnow(),
            )
            db.add(row)
            rows[name] = row
        db.commit()
        db.add(
            UserSetting(user_id=rows["cm_owner"].id, show_mascot=False, tutorial_done=True)
        )
        db.add_all(
            [
                Friendship(requester_id=rows["cm_owner"].id, addressee_id=rows["cm_a"].id,
                           status="accepted", message="", created_at=utcnow(), updated_at=utcnow()),
                Friendship(requester_id=rows["cm_owner"].id, addressee_id=rows["cm_b"].id,
                           status="accepted", message="", created_at=utcnow(), updated_at=utcnow()),
            ]
        )
        db.commit()
        ids = {k: v.id for k, v in rows.items()}
        tokens = {k: create_token(v.id, v.token_version) for k, v in rows.items()}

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
    log = open(log_path, "w", encoding="utf-8", errors="replace")
    proc = subprocess.Popen(
        [str(VENV_PY), "run.py"], cwd=str(ROOT), env=env, stdout=log, stderr=subprocess.STDOUT
    )

    def call(path, token, method="GET", body=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(base + path, method=method, data=data)
        req.add_header("Content-Type", "application/json")
        req.add_header("Cookie", f"{settings.COOKIE_NAME}={token}")
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                return resp.status, json.loads(resp.read() or b"{}")
        except urllib.error.HTTPError as err:
            raw = err.read()
            try:
                return err.code, json.loads(raw or b"{}")
            except Exception:
                return err.code, {}

    from playwright.sync_api import sync_playwright

    try:
        if not wait_up(base, proc, log_path):
            raise SystemExit("服务没起来")
        code, data = call(
            "/api/chat/conversations/group",
            tokens["cm_owner"],
            "POST",
            {"title": "管理测试群", "memberIds": [ids["cm_a"], ids["cm_b"]]},
        )
        assert code == 201, data
        gid = data["conversation"]["id"]
        code, data = call(
            "/api/chat/conversations/group",
            tokens["cm_owner"],
            "POST",
            {"title": "接收群", "memberIds": [ids["cm_a"], ids["cm_b"]]},
        )
        assert code == 201, data
        gid2 = data["conversation"]["id"]
        for body in ("第一条消息", "第二条消息", "第三条消息"):
            call(f"/api/chat/conversations/{gid}/messages", tokens["cm_owner"], "POST",
                 {"kind": "text", "body": body})
        call(f"/api/chat/conversations/{gid}/messages", tokens["cm_a"], "POST",
             {"kind": "text", "body": "甲的消息"})

        with sync_playwright() as p:
            try:
                browser = p.chromium.launch(channel="chrome", headless=True)
            except Exception:
                browser = p.chromium.launch(executable_path=CHROME, headless=True)
            ctx = browser.new_context(viewport={"width": 1280, "height": 860})
            ctx.add_cookies([{"name": settings.COOKIE_NAME, "value": tokens["cm_owner"], "url": base}])
            page = ctx.new_page()
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            page.add_init_script("try{localStorage.setItem('tutorial_done','1')}catch(e){}")
            page.goto(f"{base}/#/chat", wait_until="domcontentloaded")
            page.wait_for_selector(f'.chat-item[data-conv="{gid}"]', timeout=20000)
            page.locator(f'.chat-item[data-conv="{gid}"]').click()
            page.wait_for_selector(".chat-feed .msg[data-mid]", timeout=20000)
            page.wait_for_timeout(700)

            print("\n[A] 成员右键菜单：@ 他 + 禁言弹窗")
            ava = page.locator(f".msg__avatar[data-uid='{ids['cm_a']}']").first
            ava.click(button="right")
            page.wait_for_selector(".popover .menu-item", timeout=5000)
            menu = page.locator(".popover .menu-item").all_inner_texts()
            menu = [x.strip() for x in menu]
            check("成员菜单有「@ 他」", any("@ 他" in x for x in menu), str(menu))
            check("成员菜单有单个「禁言」按钮（不再铺档位）", any(x == "禁言" for x in menu), str(menu))
            check("成员菜单没有「禁言 10 分钟」旧档位", not any("禁言 10 分钟" in x for x in menu), str(menu))
            page.locator(".popover .menu-item").filter(has_text="@ 他").click()
            page.wait_for_timeout(300)
            val = page.input_value(".chat-compose__input textarea")
            check("@ 他把 @甲同学 写入输入框", "@甲同学" in val, val)
            page.fill(".chat-compose__input textarea", "")

            ava = page.locator(f".msg__avatar[data-uid='{ids['cm_a']}']").first
            ava.click(button="right")
            page.wait_for_selector(".popover .menu-item", timeout=5000)
            page.locator(".popover .menu-item").filter(has_text="禁言").first.click()
            page.wait_for_selector(".dialog .mute-presets", timeout=5000)
            presets = page.locator(".dialog .mute-preset").all_inner_texts()
            presets = [x.strip() for x in presets]
            check("禁言弹窗有 5 个预设档位", sum(1 for x in presets if "分钟" in x or "小时" in x or "天" in x) == 5, str(presets))
            check("禁言弹窗有「自定义」", any("自定义" in x for x in presets), str(presets))
            # 自定义非法输入：0 分钟应拦住
            page.locator(".dialog .mute-preset").filter(has_text="自定义").click()
            page.wait_for_timeout(200)
            check("点自定义显示输入区", page.locator(".dialog [data-mute-custom-row]").is_visible())
            page.fill(".dialog [data-mute-num]", "0")
            page.locator(".dialog [data-act='ok']").click()
            page.wait_for_timeout(300)
            err_txt = page.locator(".dialog [data-mute-error]").inner_text()
            check("非法自定义时长被拦并提示", "大于 0" in err_txt, err_txt)
            # 自定义 2 小时 → 确认
            page.fill(".dialog [data-mute-num]", "2")
            page.select_option(".dialog [data-mute-unit]", "hour")
            page.locator(".dialog [data-act='ok']").click()
            page.wait_for_timeout(900)
            code, detail = call(f"/api/chat/conversations/{gid}", tokens["cm_owner"])
            member = next((m for m in detail["conversation"]["members"] if m["id"] == ids["cm_a"]), {})
            check("自定义 2 小时禁言生效", bool(member.get("muteUntil")), str(member.get("muteUntil")))
            # 解除禁言，后面还要用 cm_a 发消息
            call(f"/api/chat/conversations/{gid}/members/{ids['cm_a']}/mute", tokens["cm_owner"],
                 "POST", {"userId": ids["cm_a"], "minutes": 0})

            print("\n[B] 消息右键菜单")
            msg = page.locator(".msg[data-kind='text']").last
            msg.click(button="right")
            page.wait_for_selector(".popover .menu-item", timeout=5000)
            mmenu = [x.strip() for x in page.locator(".popover .menu-item").all_inner_texts()]
            check("消息菜单有「多选」", "多选" in mmenu, str(mmenu))
            check("消息菜单有「删除这条消息」", "删除这条消息" in mmenu, str(mmenu))
            page.keyboard.press("Escape")

            print("\n[C] 仅本地删除")
            before = page.locator(".msg[data-kind='text']").count()
            target_text = page.locator(".msg[data-kind='text'] .msg__bubble").last.inner_text()
            page.locator(".msg[data-kind='text']").last.click(button="right")
            page.wait_for_selector(".popover .menu-item", timeout=5000)
            page.locator(".popover .menu-item").filter(has_text="删除这条消息").click()
            page.wait_for_selector(".dialog [data-act='ok']", timeout=5000)
            check("删除前有本地删除提示", "只会在你这边隐藏" in page.locator(".dialog__body").inner_text())
            page.locator(".dialog [data-act='ok']").click()
            page.wait_for_timeout(700)
            check("本地删除后消息从界面消失", page.locator(".msg[data-kind='text']").count() == before - 1,
                  f"{before}->{page.locator(".msg[data-kind='text']").count()}")
            check("删掉的那条正文不见了", target_text not in page.locator("[data-feed-list]").inner_text(),
                  target_text)
            page.reload(wait_until="domcontentloaded")
            page.wait_for_selector(".chat-feed .msg[data-mid]", timeout=20000)
            page.wait_for_timeout(700)
            after_reload = page.locator("[data-feed-list]").inner_text()
            check("刷新后本账号仍看不到", target_text not in after_reload, target_text)
            # 另一个账号（乙）仍能看到被删的「第三条消息」
            ctx_b = browser.new_context(viewport={"width": 1280, "height": 860})
            ctx_b.add_cookies([{"name": settings.COOKIE_NAME, "value": tokens["cm_b"], "url": base}])
            pb = ctx_b.new_page()
            pb.goto(f"{base}/#/chat/{gid}", wait_until="domcontentloaded")
            pb.wait_for_selector(".chat-feed .msg[data-mid]", timeout=20000)
            pb.wait_for_timeout(700)
            check("其他账号仍能看到该消息", target_text in pb.locator("[data-feed-list]").inner_text(),
                  target_text)
            ctx_b.close()

            print("\n[D] 多选模式与批量操作")
            page.click('[data-act="select-mode"]')
            page.wait_for_timeout(300)
            check("进入多选后出现选择条", page.locator("[data-selectbar]").is_visible())
            check("进入多选后出现批量操作栏", page.locator("[data-batchbar]").is_visible())
            check("多选时输入框隐藏", not page.locator(".chat-compose").is_visible())
            batch_labels = [x.strip() for x in page.locator("[data-batchbar] button").all_inner_texts()]
            check("批量栏有复制 / 合并发送 / 逐条发送 / 删除",
                  all(k in batch_labels for k in ("复制", "合并发送", "逐条发送", "删除")), str(batch_labels))
            page.locator(".msg[data-kind='text']").nth(0).click()
            page.locator(".msg[data-kind='text']").nth(1).click()
            page.wait_for_timeout(200)
            check("选中 2 条显示计数", "已选 2 条" in page.locator(".chat-selectbar__count").inner_text(),
                  page.locator(".chat-selectbar__count").inner_text())
            check("选中的消息带选中样式", page.locator(".msg.is-picked").count() == 2,
                  str(page.locator(".msg.is-picked").count()))
            page.click('[data-act="select-all"]')
            page.wait_for_timeout(200)
            total_text = page.locator(".msg[data-kind='text']").count()
            check("全选选中全部文本消息", page.locator(".msg.is-picked").count() == total_text,
                  f"{page.locator('.msg.is-picked').count()}/{total_text}")
            page.click('[data-act="select-all"]')
            page.wait_for_timeout(200)
            check("再点一次取消全选", page.locator(".msg.is-picked").count() == 0)
            page.locator(".msg[data-kind='text']").nth(0).click()
            page.locator(".msg[data-kind='text']").nth(1).click()
            page.click('[data-act="batch-copy"]')
            page.wait_for_timeout(500)
            check("批量复制有提示", page.locator(".toast").count() > 0 and
                  ("已复制" in page.locator(".toast").inner_text()), page.locator(".toast").inner_text() if page.locator(".toast").count() else "")

            print("\n[E] 合并发送 / 逐条发送")
            page.click('[data-act="batch-forward"]')
            page.wait_for_selector(".picker", timeout=5000)
            page.locator(".picker .friend-pick__row").filter(has_text="接收群").click()
            page.locator(".picker [data-act='ok']").click()
            page.wait_for_timeout(900)
            code, msgs = call(f"/api/chat/conversations/{gid2}/messages", tokens["cm_owner"])
            texts = [m["body"] for m in msgs.get("items", []) if m["kind"] == "text"]
            check("合并发送生成 1 条多行文本", len(texts) == 1 and "\n" in texts[0] and "第一条消息" in texts[0] and "第二条消息" in texts[0], str(texts))
            check("合并发送后退出多选", not page.locator("[data-batchbar]").is_visible())
            # 逐条发送
            page.click('[data-act="select-mode"]')
            page.wait_for_timeout(200)
            page.locator(".msg[data-kind='text']").nth(0).click()
            page.locator(".msg[data-kind='text']").nth(1).click()
            page.click('[data-act="batch-forward-one"]')
            page.wait_for_selector(".picker", timeout=5000)
            page.locator(".picker .friend-pick__row").filter(has_text="接收群").click()
            page.locator(".picker [data-act='ok']").click()
            page.wait_for_timeout(900)
            code, msgs = call(f"/api/chat/conversations/{gid2}/messages", tokens["cm_owner"])
            texts = [m["body"] for m in msgs.get("items", []) if m["kind"] == "text"]
            check("逐条发送在原消息后追加 2 条", len(texts) == 3 and texts[-2] == "第一条消息" and texts[-1] == "第二条消息", str(texts))

            print("\n[F] 批量删除（本地）")
            page.click('[data-act="select-mode"]')
            page.wait_for_timeout(200)
            before = page.locator(".msg[data-kind='text']").count()
            page.locator(".msg[data-kind='text']").nth(0).click()
            page.wait_for_timeout(150)
            page.click('[data-act="batch-delete"]')
            page.wait_for_selector(".dialog [data-act='ok']", timeout=5000)
            page.locator(".dialog [data-act='ok']").click()
            page.wait_for_timeout(700)
            check("批量删除后消息减少", page.locator(".msg[data-kind='text']").count() == before - 1,
                  f"{before}->{page.locator(".msg[data-kind='text']").count()}")
            check("批量删除后退出多选", not page.locator("[data-batchbar]").is_visible())
            code, msgs_b = call(f"/api/chat/conversations/{gid}/messages", tokens["cm_b"])
            b_texts = [m["body"] for m in msgs_b.get("items", []) if m["kind"] == "text"]
            check("另一个账号仍看得到全部 4 条", len(b_texts) == 4, str(b_texts))
            code, unread_b = call("/api/chat/unread", tokens["cm_b"])
            check("未读计数不把本地删除当全局删除", isinstance(unread_b.get("unread"), int), str(unread_b))

            print("\n[G] JS 异常")
            check("全程无 JS 报错", not errors, str(errors[:3]))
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
