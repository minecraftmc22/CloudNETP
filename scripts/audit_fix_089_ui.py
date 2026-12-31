# -*- coding: utf-8 -*-
"""0.8.9 前端修复 + 看板娘对话窗口拖动调整大小 回归（隔离临时实例 + 浏览器）。

覆盖：
  A. 看板娘对话窗口：桌面端有拖动把手，拖动改变宽高并持久化，最小限制，
     全屏 / 手机端隐藏把手；全屏时 Toast 层级高于面板
  B. 后台审核弹窗昵称 XSS 转义（扩容申请弹窗 title）
  C. 后台用户列表旧回包竞态（seq 守卫）
  D. 文件列表「大小」列头英文翻译；密码规则与强度英文翻译
  E. 好友页接口失败不抛 JS 异常（blocked 键名）
  F. 快传同意规范后自动加载数据
  G. 无障碍：开关控件有可读 aria-label；对话框 / 选择器焦点锁定在弹窗内

    ./.venv/Scripts/python.exe scripts/audit_fix_089_ui.py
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
TMP = Path(tempfile.mkdtemp(prefix="cloudnetp-audit089ui-")).resolve()
os.environ.update(
    DATABASE_URL=f"sqlite:///{(TMP / 'ui.db').as_posix()}",
    STORAGE_DIR=str(TMP / "storage"),
    DB_FALLBACK_ENABLED="0",
    DB_PROBE_INTERVAL="0",
    DB_MIRROR_INTERVAL="0",
    SECRET_KEY="audit089-ui-secret",
    MAIL_ENABLED="false",
    RELOAD="false",
)
sys.path.insert(0, str(ROOT))
urllib.request.install_opener(urllib.request.build_opener(urllib.request.ProxyHandler({})))

PW = "Audit089#Ui"
GB = 1024**3
PASS = FAIL = 0


def check(label: str, ok: bool, extra: object = "") -> None:
    global PASS, FAIL
    if ok:
        PASS += 1
        print(f"  OK   {label} {extra}")
    else:
        FAIL += 1
        print(f"  FAIL {label}  ({extra})")


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def wait_up(base: str, proc: subprocess.Popen, log_path: Path) -> bool:
    for _ in range(150):
        if proc.poll() is not None:
            return False
        try:
            with urllib.request.urlopen(base + "/api/version", timeout=2) as resp:
                if resp.status == 200:
                    return True
        except Exception:
            pass
        time.sleep(0.3)
    print(log_path.read_text(encoding="utf-8", errors="replace")[-2000:])
    return False


def main() -> int:
    from app.config import settings
    from app.db import SessionLocal, engine, ensure_schema
    from app.models import AdminAccount, Node, QuotaRequest, User, UserSetting, utcnow
    from app.security import create_token, hash_password

    ensure_schema(engine)
    with SessionLocal() as db:
        boss = User(
            username="audit089_boss",
            display_name="站长",
            password_hash=hash_password(PW),
            role=1,
            is_super=True,
            quota_bytes=20 * GB,
            token_version=1,
            created_at=utcnow(),
        )
        user = User(
            username="audit089_user",
            display_name="普通用户",
            password_hash=hash_password(PW),
            quota_bytes=5 * GB,
            used_bytes=GB,
            token_version=1,
            created_at=utcnow(),
        )
        evil = User(
            username="audit089_evil",
            display_name='<img src=x onerror="window.__admin_xss=1">',
            password_hash=hash_password(PW),
            quota_bytes=5 * GB,
            token_version=1,
            created_at=utcnow(),
        )
        db.add_all([boss, user, evil])
        db.flush()
        db.add(UserSetting(user_id=user.id, theme_mode=1, wallpaper="black", show_mascot=True))
        db.add(UserSetting(user_id=boss.id))
        db.add(UserSetting(user_id=evil.id))
        db.add(
            Node(
                user_id=user.id,
                parent_id=None,
                type="file",
                name="demo.txt",
                size=12,
                mime="text/plain",
                created_at=utcnow(),
                updated_at=utcnow(),
            )
        )
        admin = AdminAccount(
            username="audit089_admin",
            display_name="超级管理员",
            password_hash=hash_password(PW),
            is_super=True,
            legacy_user_id=boss.id,
            token_version=1,
            created_at=utcnow(),
            updated_at=utcnow(),
        )
        db.add(admin)
        db.add_all(
            [
                QuotaRequest(
                    user_id=evil.id,
                    requested_bytes=GB,
                    reason="xss 测试申请",
                    status="pending",
                    created_at=utcnow(),
                ),
                QuotaRequest(
                    user_id=user.id,
                    requested_bytes=GB,
                    reason="普通申请",
                    status="pending",
                    created_at=utcnow(),
                ),
            ]
        )
        db.commit()
        user_token = create_token(user.id, 1)
        boss_token = create_token(boss.id, 1)
        evil_token = create_token(evil.id, 1)

    port = free_port()
    base = f"http://127.0.0.1:{port}"
    env = dict(os.environ, HOST="127.0.0.1", PORT=str(port), ADMIN_PORT=str(port), RELOAD="false", PYTHONUTF8="1")
    log_path = TMP / "server.log"
    log_fh = log_path.open("w", encoding="utf-8", errors="replace")
    proc = subprocess.Popen([sys.executable, "run.py"], cwd=str(ROOT), env=env, stdout=log_fh, stderr=subprocess.STDOUT)

    try:
        if not wait_up(base, proc, log_path):
            raise SystemExit("服务没起来")

        from playwright.sync_api import sync_playwright

        with sync_playwright() as p:
            try:
                browser = p.chromium.launch(channel="chrome", headless=True)
            except Exception:
                browser = p.chromium.launch(
                    executable_path=r"C:\Program Files\Google\Chrome\Application\chrome.exe", headless=True
                )

            # ---------------- A: 看板娘对话窗口拖动调整大小 ----------------
            print("\n[A] 看板娘对话窗口拖动调整大小")
            ctx = browser.new_context(viewport={"width": 1440, "height": 900}, device_scale_factor=1)
            ctx.add_cookies([{"name": settings.COOKIE_NAME, "value": user_token, "url": base}])
            page = ctx.new_page()
            errors: list[str] = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            page.goto(base + "/#/files", wait_until="domcontentloaded")
            page.wait_for_selector("#mascot", timeout=20000)
            page.wait_for_timeout(800)
            page.evaluate(
                """async () => {
                  const mod = await import("/static/js/ui/mascot-chat.js");
                  mod.openMascotChat();
                }"""
            )
            page.wait_for_selector("#mascot-chat.is-open .mchat__resize", timeout=10000)
            page.wait_for_timeout(300)
            box0 = page.evaluate(
                """() => {
                  const p = document.getElementById("mascot-chat");
                  const h = p.querySelector(".mchat__resize");
                  const r = p.getBoundingClientRect();
                  const hr = h.getBoundingClientRect();
                  const cs = getComputedStyle(h);
                  return {w: r.width, h: r.height, left: r.left, right: r.right, top: r.top, bottom: r.bottom,
                          x: hr.left + hr.width / 2, y: hr.top + hr.height / 2,
                          cursor: cs.cursor, display: cs.display};
                }"""
            )
            check("A1 桌面端显示左上角拖动把手", box0["display"] != "none" and box0["cursor"] == "nwse-resize", box0)
            page.mouse.move(box0["x"], box0["y"])
            page.mouse.down()
            page.mouse.move(box0["x"] - 90, box0["y"] - 70, steps=8)
            page.mouse.up()
            page.wait_for_timeout(300)
            box1 = page.evaluate(
                """() => {
                  const p = document.getElementById("mascot-chat");
                  const r = p.getBoundingClientRect();
                  return {w: r.width, h: r.height, left: r.left, right: r.right, top: r.top, bottom: r.bottom,
                          stored: JSON.parse(localStorage.getItem("mchat.size") || "null")};
                }"""
            )
            check(
                "A2 拖动后宽高变大且落盘",
                box1["w"] >= box0["w"] + 80 and box1["h"] >= box0["h"] + 60 and box1["stored"] is not None,
                {"before": (round(box0["w"]), round(box0["h"])), "after": (round(box1["w"]), round(box1["h"])), "stored": box1["stored"]},
            )
            check(
                "A2b 左/上拖动时右/下边缘固定，面板向左上扩展",
                box1["left"] <= box0["left"] - 80
                and box1["top"] <= box0["top"] - 60
                and abs(box1["right"] - box0["right"]) <= 1.5
                and abs(box1["bottom"] - box0["bottom"]) <= 1.5,
                {
                    "before": {k: round(box0[k], 1) for k in ("left", "right", "top", "bottom")},
                    "after": {k: round(box1[k], 1) for k in ("left", "right", "top", "bottom")},
                },
            )
            # 最小尺寸限制：向右下拖回很多
            hb = page.evaluate(
                """() => { const r = document.querySelector(".mchat__resize").getBoundingClientRect(); return {x: r.left + r.width / 2, y: r.top + r.height / 2}; }"""
            )
            page.mouse.move(hb["x"], hb["y"])
            page.mouse.down()
            page.mouse.move(hb["x"] + 900, hb["y"] + 900, steps=8)
            page.mouse.up()
            page.wait_for_timeout(250)
            box_min = page.evaluate(
                """() => { const r = document.getElementById("mascot-chat").getBoundingClientRect(); return {w: r.width, h: r.height}; }"""
            )
            check(
                "A3 拖动有最小宽高限制（300x340）",
                box_min["w"] >= 299 and box_min["h"] >= 339,
                (round(box_min["w"]), round(box_min["h"])),
            )
            # 刷新后尺寸保留
            page.reload(wait_until="domcontentloaded")
            page.wait_for_selector("#mascot", timeout=15000)
            page.wait_for_timeout(500)
            page.evaluate(
                """async () => { const mod = await import("/static/js/ui/mascot-chat.js"); mod.openMascotChat(); }"""
            )
            page.wait_for_selector("#mascot-chat.is-open", timeout=10000)
            box_reload = page.evaluate(
                """() => { const p = document.getElementById("mascot-chat"); const r = p.getBoundingClientRect();
                  return {w: r.width, h: r.height, cssW: getComputedStyle(p).getPropertyValue("--mchat-w").trim()}; }"""
            )
            check(
                "A4 刷新后保持上次拖动尺寸",
                abs(box_reload["w"] - box_min["w"]) <= 2 and abs(box_reload["h"] - box_min["h"]) <= 2,
                {"reload": (round(box_reload["w"]), round(box_reload["h"])), "cssW": box_reload["cssW"]},
            )
            # 全屏时隐藏把手
            page.evaluate(
                """async () => {
                  const mod = await import("/static/js/ui/mascot-chat.js");
                  mod.toggleMascotChatFullscreen();
                }"""
            )
            page.wait_for_timeout(350)
            handle_fs = page.evaluate(
                """() => {
                  const p = document.getElementById("mascot-chat");
                  const h = p.querySelector(".mchat__resize");
                  return {fs: p.classList.contains("is-fullscreen"), display: getComputedStyle(h).display};
                }"""
            )
            check("A5 全屏模式隐藏拖动把手", handle_fs["fs"] and handle_fs["display"] == "none", handle_fs)
            # 全屏时 Toast 在最上层（z-index > 全屏面板）
            z = page.evaluate(
                """async () => {
                  const { Toast } = await import("/static/js/ui/toast.js");
                  Toast.info("层级测试");
                  await new Promise((r) => setTimeout(r, 60));
                  const host = document.querySelector(".toast-host");
                  const panel = document.getElementById("mascot-chat");
                  return {toast: Number(getComputedStyle(host).zIndex), panel: Number(getComputedStyle(panel).zIndex)};
                }"""
            )
            check("A6 全屏云奈对话时 Toast 层级更高", z["toast"] > z["panel"], z)
            page.evaluate(
                """async () => { const mod = await import("/static/js/ui/mascot-chat.js"); mod.toggleMascotChatFullscreen(); }"""
            )
            page.wait_for_timeout(200)
            # 手机端隐藏把手
            page.set_viewport_size({"width": 390, "height": 844})
            page.wait_for_timeout(350)
            handle_mobile = page.evaluate(
                """() => { const h = document.getElementById("mascot-chat").querySelector(".mchat__resize"); return getComputedStyle(h).display; }"""
            )
            check("A7 手机端隐藏拖动把手", handle_mobile == "none", handle_mobile)
            check("A8 看板娘对话无 JS 报错", not errors, str(errors[:2]))
            ctx.close()

            # ---------------- B: 后台审核弹窗 XSS 转义 ----------------
            print("\n[B] 后台审核弹窗昵称转义")
            ctx_b = browser.new_context(viewport={"width": 1440, "height": 900}, device_scale_factor=1)
            ctx_b.add_cookies([{"name": settings.COOKIE_NAME, "value": boss_token, "url": base}])
            page_b = ctx_b.new_page()
            errs_b: list[str] = []
            page_b.on("pageerror", lambda exc: errs_b.append(str(exc)))
            page_b.goto(base + "/#/admin/quota", wait_until="domcontentloaded")
            page_b.wait_for_selector(".fb-item", timeout=20000)
            page_b.wait_for_timeout(400)
            # 找到恶意用户那条申请，点「通过」打开弹窗
            card = page_b.locator(".fb-item", has_text="xss 测试申请").first
            card.locator("[data-quota-approve]").click()
            page_b.wait_for_selector(".dialog", timeout=8000)
            page_b.wait_for_timeout(300)
            xss = page_b.evaluate(
                """() => ({
                  flag: Boolean(window.__admin_xss),
                  img: document.querySelectorAll(".dialog__title img").length,
                  escaped: (document.querySelector(".dialog__title")?.textContent || "").includes("<img"),
                })"""
            )
            check("B1 昵称按文本显示不执行脚本", not xss["flag"] and xss["img"] == 0, xss)
            page_b.click('[data-act="cancel"]')
            page_b.wait_for_timeout(300)

            # ---------------- C: 后台用户列表旧回包竞态 ----------------
            print("\n[C] 后台用户列表旧回包竞态")
            page_b.goto(base + "/#/admin/users", wait_until="domcontentloaded")
            page_b.wait_for_selector(".admin-row:not(.admin-row--head)", timeout=20000)

            def slow_all(route):
                if "state=banned" in route.request.url:
                    time.sleep(1.0)
                route.continue_()

            page_b.route("**/api/admin/users*", slow_all)
            page_b.locator('[data-filter="banned"]').click()
            page_b.locator('[data-filter="active"]').click()
            page_b.wait_for_timeout(1500)
            users_state = page_b.evaluate(
                """() => ({
                  active: document.querySelector(".admin-chip.is-active")?.dataset.filter,
                  rows: [...document.querySelectorAll(".admin-row:not(.admin-row--head) .admin-user__name")].map(e => e.textContent.trim()),
                  count: document.querySelector(".admin-count")?.textContent.trim(),
                })"""
            )
            check(
                "C1 慢的 banned 回包不覆盖 active 列表",
                users_state["active"] == "active"
                and len(users_state["rows"]) == 3
                and "3 个账号" in users_state["count"],
                users_state,
            )

            # ---------------- F/G: 快传同意规范后自动加载 ----------------
            print("\n[F] 快传同意规范后自动加载")
            page_b.close()
            ctx_b.close()
            ctx_f = browser.new_context(viewport={"width": 1440, "height": 900}, device_scale_factor=1)
            ctx_f.add_cookies([{"name": settings.COOKIE_NAME, "value": user_token, "url": base}])
            page_f = ctx_f.new_page()
            errs_f: list[str] = []
            page_f.on("pageerror", lambda exc: errs_f.append(str(exc)))
            page_f.goto(base + "/#/quick", wait_until="domcontentloaded")
            page_f.wait_for_selector("[data-gate], [data-body]", timeout=20000)
            page_f.wait_for_timeout(500)
            gate = page_f.evaluate("() => !!document.querySelector('[data-accept]')")
            if gate:
                page_f.check("[data-agree]")
                page_f.click("[data-accept]")
                try:
                    page_f.wait_for_function("() => document.querySelector('[data-gate]')?.hidden === true", timeout=6000)
                except Exception:
                    pass
                page_f.wait_for_timeout(400)
                loaded = page_f.evaluate(
                    """() => {
                      const gateEl = document.querySelector("[data-gate]");
                      const body = document.querySelector("[data-body]");
                      return {
                        gateHidden: Boolean(gateEl && gateEl.hidden),
                        bodyVisible: Boolean(body && !body.hidden && body.children.length > 0),
                      };
                    }"""
                )
                check("F1 同意规范后自动加载快传数据", loaded["gateHidden"] and loaded["bodyVisible"], loaded)
            else:
                check("F1 同意规范后自动加载快传数据（无需门页）", True)
            check("F2 快传页无 JS 报错", not errs_f, str(errs_f[:2]))
            ctx_f.close()

            # ---------------- G: 无障碍（开关可读名称 / 焦点锁定） ----------------
            print("\n[G] 无障碍：开关 aria-label / 对话框焦点陷阱")
            ctx_g = browser.new_context(viewport={"width": 1440, "height": 900}, device_scale_factor=1)
            ctx_g.add_cookies([{"name": settings.COOKIE_NAME, "value": user_token, "url": base}])
            page_g = ctx_g.new_page()
            errs_g: list[str] = []
            page_g.on("pageerror", lambda exc: errs_g.append(str(exc)))
            page_g.goto(base + "/#/settings", wait_until="domcontentloaded")
            page_g.wait_for_selector("[data-settings-tabs]", timeout=20000)
            page_g.click('[data-settings-tab="mascot"]')
            page_g.wait_for_selector('.settings-pane[data-settings-pane="mascot"] .switch', timeout=10000)
            page_g.wait_for_timeout(800)
            switches = page_g.evaluate(
                """() => {
                  const inputs = [...document.querySelectorAll(".switch input[type=checkbox], .switch input[type=radio]")];
                  const missing = inputs.filter((i) => !(i.getAttribute("aria-label") || "").trim());
                  return { total: inputs.length, missing: missing.length, sample: inputs[0]?.getAttribute("aria-label") || "" };
                }"""
            )
            check("G1 设置页开关控件都有可读名称", switches["total"] > 0 and switches["missing"] == 0, switches)
            # Dialog.form 焦点锁定：Tab 不逃出弹窗，Esc 关闭
            page_g.evaluate(
                """async () => {
                  const { Dialog } = await import("/static/js/ui/dialog.js");
                  window.__trapDialog = Dialog.form({
                    title: "焦点测试",
                    message: "测试焦点锁定",
                    fields: [{ name: "note", label: "备注", type: "text", value: "" }],
                  });
                }"""
            )
            page_g.wait_for_selector(".dialog", timeout=8000)
            page_g.wait_for_timeout(250)
            stayed = True
            for _ in range(4):
                page_g.keyboard.press("Tab")
                inside = page_g.evaluate(
                    """() => {
                      const dlg = document.querySelector(".dialog");
                      return Boolean(dlg && document.activeElement && dlg.contains(document.activeElement));
                    }"""
                )
                stayed = stayed and inside
            check("G2 对话框 Tab 焦点锁定在弹窗内", stayed)
            page_g.keyboard.press("Escape")
            page_g.wait_for_timeout(400)
            closed = page_g.evaluate("() => !document.querySelector('.dialog') || document.querySelector('.dialog')?.closest('#dialog-host')?.hidden")
            check("G3 Escape 可以关闭对话框", bool(closed))
            # 文件夹选择器：有 aria-label 且 Tab 不逃出
            page_g.evaluate(
                """async () => {
                  const { pickFolder } = await import("/static/js/ui/picker.js");
                  window.__trapPicker = pickFolder({ title: "选择测试目录" });
                }"""
            )
            page_g.wait_for_selector(".picker", timeout=8000)
            page_g.wait_for_timeout(300)
            pstate = page_g.evaluate(
                """() => {
                  const p = document.querySelector(".picker");
                  return { label: p?.getAttribute("aria-label") || "", inside: Boolean(p && document.activeElement && p.contains(document.activeElement)) };
                }"""
            )
            page_g.keyboard.press("Tab")
            pstayed = page_g.evaluate(
                """() => {
                  const p = document.querySelector(".picker");
                  return Boolean(p && document.activeElement && p.contains(document.activeElement));
                }"""
            )
            check("G4 文件选择器有可读名称且焦点锁定", pstate["label"] == "选择测试目录" and pstayed, (pstate, pstayed))
            page_g.keyboard.press("Escape")
            page_g.wait_for_timeout(300)
            check("G5 无障碍测试无 JS 报错", not errs_g, str(errs_g[:2]))
            ctx_g.close()

            # ---------------- D: 英文翻译（文件列表大小 / 密码规则） ----------------
            print("\n[D] 英文界面翻译")
            ctx_d = browser.new_context(viewport={"width": 1440, "height": 900}, device_scale_factor=1)
            ctx_d.add_cookies([{"name": settings.COOKIE_NAME, "value": user_token, "url": base}])
            page_d = ctx_d.new_page()
            page_d.goto(base + "/#/files", wait_until="domcontentloaded")
            page_d.wait_for_selector(".toolbar [data-view='list']", timeout=20000)
            page_d.evaluate(
                """async () => {
                  const i18n = await import("/static/js/i18n.js");
                  i18n.setLang("en-US", { persist: true, silent: false });
                }"""
            )
            page_d.wait_for_timeout(400)
            page_d.locator('[data-view="list"]').click()
            page_d.wait_for_timeout(400)
            result_d = page_d.evaluate(
                """async () => {
                  const { passwordProblem, strengthOf } = await import("/static/js/password.js");
                  const btn = document.querySelector('.frow--head [data-sort="size"]');
                  return {
                    sizeHead: btn ? btn.textContent.trim() : "",
                    rule: passwordProblem("short"),
                    weak: strengthOf("aaaaaaaa").label,
                    strong: strengthOf("Aa1!aaaaaaa").label,
                  };
                }"""
            )
            check("D1 密码规则与强度英文翻译", result_d["rule"] == "Password must be at least 8 characters" and result_d["weak"] in ("Weak", "Fair", "Strong", "Very strong"), result_d)
            check("D2 文件列表大小列头英文", result_d["sizeHead"].startswith("Size"), result_d["sizeHead"])
            ctx_d.close()

            # ---------------- E: 好友页接口失败不抛异常 ----------------
            print("\n[E] 好友页接口失败兜底")
            ctx_e = browser.new_context(viewport={"width": 1440, "height": 900}, device_scale_factor=1)
            ctx_e.add_cookies([{"name": settings.COOKIE_NAME, "value": user_token, "url": base}])
            page_e = ctx_e.new_page()
            errs_e: list[str] = []
            page_e.on("pageerror", lambda exc: errs_e.append(str(exc)))
            page_e.route("**/api/friends", lambda route: route.fulfill(status=500, content_type="application/json", body='{"detail":"boom"}'))
            page_e.goto(base + "/#/friends", wait_until="domcontentloaded")
            page_e.wait_for_selector(".friend-body, .view-head", timeout=15000)
            page_e.wait_for_timeout(600)
            check("E1 好友接口 500 时页面不抛 JS 异常", not errs_e, str(errs_e[:2]))
            ctx_e.close()
            browser.close()

    finally:
        try:
            proc.terminate()
            proc.wait(timeout=10)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        log_fh.close()
        if FAIL or os.environ.get("AUDIT089UI_KEEP") == "1":
            print("---- server log ----")
            print(log_path.read_text(encoding="utf-8", errors="replace")[-3000:])
            print("TMP:", TMP)
        else:
            shutil.rmtree(TMP, ignore_errors=True)

    print(f"\n===== {PASS} 通过 / {FAIL} 失败 =====")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
