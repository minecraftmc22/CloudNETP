# -*- coding: utf-8 -*-
"""0.8.6 视觉/布局修复回归：移动端头部 / 底部导航 / 公开分享页 / 看板娘遮挡。

覆盖巡检问题清单（H1-H3、M1-M4、L2-L6）的关键断言：

    ./.venv/Scripts/python.exe scripts/visual_fixes_ui.py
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
sys.path.insert(0, str(ROOT))
urllib.request.install_opener(urllib.request.build_opener(urllib.request.ProxyHandler({})))

VENV_PY = ROOT / ".venv" / "Scripts" / "python.exe"
CHROME = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
OUT = Path(tempfile.gettempdir()) / "cloudnetp_shots"
OUT.mkdir(exist_ok=True)
GB = 1024 ** 3
PW = "Test123456"

PASSED = 0
FAILED = 0


def check(label: str, ok: bool, extra: str = "") -> None:
    global PASSED, FAILED
    if ok:
        PASSED += 1
        print(f"  OK   {label} {extra}")
    else:
        FAILED += 1
        print(f"  FAIL {label} {extra}")


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def wait_up(base: str, proc: subprocess.Popen, log_path: Path) -> bool:
    for _ in range(90):
        if proc.poll() is not None:
            break
        try:
            with urllib.request.urlopen(f"{base}/api/meta", timeout=2) as resp:
                if resp.status == 200:
                    return True
        except Exception:
            pass
        time.sleep(0.5)
    print(log_path.read_text(encoding="utf-8", errors="replace")[-2000:])
    return False


def http(base: str, method: str, path: str, cookie: str, body=None):
    data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(base + path, data=data, method=method)
    if cookie:
        req.add_header("Cookie", cookie)
    if body is not None:
        req.add_header("Content-Type", "application/json")
    req.add_header("Origin", base)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw = resp.read()
            try:
                return resp.status, json.loads(raw.decode("utf-8"))
            except Exception:
                return resp.status, raw.decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            return exc.code, json.loads(raw.decode("utf-8", errors="replace"))
        except Exception:
            return exc.code, raw.decode("utf-8", errors="replace")


# 采样一点上的可见顶层元素，判断目标控件是否真的被不透明元素压住
TOPMOST_JS = """(args) => {
  const el = document.querySelector(args.sel);
  if (!el) return { found: false };
  el.scrollIntoView({ block: 'center' });
  const r = el.getBoundingClientRect();
  const x = r.left + r.width / 2;
  const y = r.top + r.height / 2;
  let topVisible = null;
  for (const n of document.elementsFromPoint(x, y)) {
    const cs = getComputedStyle(n);
    if (Number(cs.opacity) < 0.15) continue;
    topVisible = n;
    break;
  }
  return {
    found: true,
    covered: !(topVisible === el || (topVisible && el.contains(topVisible))),
    top: topVisible ? String(topVisible.className || topVisible.tagName).slice(0, 60) : "",
  };
}"""


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="cloudnetp-visualui-")).resolve()
    db_path = tmp / "ui.db"

    os.environ.update(
        {
            "DATABASE_URL": f"sqlite:///{db_path.as_posix()}",
            "STORAGE_DIR": str(tmp / "storage"),
            "DB_FALLBACK_ENABLED": "0",
            "DB_PROBE_INTERVAL": "0",
            "DB_MIRROR_INTERVAL": "0",
            "SECRET_KEY": "ui-visual-secret",
            "MAIL_ENABLED": "false",
            "RELOAD": "false",
        }
    )

    from app.config import settings
    from app.db import SessionLocal, engine, ensure_schema
    from app.models import AdminAccount, Blob, Node, Share, User, UserSetting, utcnow
    from app.security import create_admin_token, create_token, hash_password

    ensure_schema(engine)
    with SessionLocal() as db:
        boss = User(
            username="visboss",
            password_hash=hash_password(PW),
            quota_bytes=10 * GB,
            role=1,
            is_super=True,
            token_version=1,
            created_at=utcnow(),
        )
        alice = User(
            username="visalice",
            password_hash=hash_password(PW),
            quota_bytes=5 * GB,
            token_version=1,
            created_at=utcnow(),
        )
        carol = User(
            username="viscarol",
            password_hash=hash_password(PW),
            quota_bytes=5 * GB,
            token_version=1,
            created_at=utcnow(),
        )
        db.add_all([boss, alice, carol])
        db.flush()
        # alice：暗色 + 特大号字号 + 看板娘开启 —— 移动端 390 视觉用例的口径
        db.add(
            UserSetting(
                user_id=alice.id,
                theme_mode=1,
                wallpaper="black",
                font_scale=180,
                font_scale_custom=True,
                show_mascot=True,
            )
        )
        db.add(UserSetting(user_id=carol.id))
        db.add(
            AdminAccount(
                username="visbossadmin",
                password_hash=hash_password(PW),
                is_super=True,
                legacy_user_id=boss.id,
                token_version=1,
                created_at=utcnow(),
                updated_at=utcnow(),
            )
        )
        # 公开分享页用：mime 是图片但盘上没有 blob 文件 → 预览图加载失败（L4）
        broken_sha = "f" * 64
        db.add(Blob(sha256=broken_sha, size=2048, ref_count=1))
        node = Node(
            user_id=alice.id,
            parent_id=None,
            type="file",
            name="旅行照片-京都清水寺-2026.jpg",
            size=2048,
            mime="image/png",
            blob_sha256=broken_sha,
            created_at=utcnow(),
            updated_at=utcnow(),
        )
        db.add(node)
        db.flush()
        db.add(
            Share(
                user_id=alice.id,
                node_id=node.id,
                token="V" * 43,
                created_at=utcnow(),
            )
        )
        db.commit()
        boss_id = boss.id
        alice_id, carol_id = alice.id, carol.id
        boss_token = create_token(boss.id, boss.token_version)
        alice_token = create_token(alice.id, alice.token_version)
        carol_token = create_token(carol.id, carol.token_version)
        boss_cookie = f"cloudnetp_session={boss_token}"
        alice_cookie = f"cloudnetp_session={alice_token}"
        carol_cookie = f"cloudnetp_session={carol_token}"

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
        [str(VENV_PY), "run.py"],
        cwd=str(ROOT),
        env=env,
        stdout=log_file,
        stderr=subprocess.STDOUT,
    )

    from playwright.sync_api import sync_playwright

    try:
        if not wait_up(base, proc, log_path):
            raise SystemExit("服务没起来")

        print("\n[0] 准备数据（API）")
        st, _ = http(base, "POST", "/api/admin/tasks", boss_cookie, {
            "title": "每日签到",
            "description": "每天来签到一次即可领取空间",
            "taskType": "checkin",
            "condition": {},
            "rewardBytes": 1 * GB,
            "rewardExpireDays": 0,
            "repeatType": "daily",
            "enabled": True,
            "sortOrder": 1,
        })
        check("创建签到任务", st == 201, str(st))

        with sync_playwright() as p:
            try:
                browser = p.chromium.launch(channel="chrome", headless=True)
            except Exception:
                browser = p.chromium.launch(executable_path=CHROME, headless=True)

            def new_page(token, width, height, dsf=2, cookie_name="cloudnetp_session", init_script=""):
                ctx = browser.new_context(
                    viewport={"width": width, "height": height}, device_scale_factor=dsf
                )
                ctx.add_cookies([{"name": cookie_name, "value": token, "url": base}])
                if init_script:
                    ctx.add_init_script(init_script)
                page = ctx.new_page()
                errs: list[str] = []
                page.on("pageerror", lambda exc: errs.append(str(exc)))
                page.on(
                    "console",
                    lambda msg: errs.append(msg.text)
                    if msg.type == "error" and not msg.text.startswith("Failed to load resource")
                    else None,
                )
                return ctx, page, errs

            print("\n[A] 390 + 180% zh：底部导航与视图副标题（M1 / M2）")
            ctx_a, page, err_a = new_page(alice_token, 390, 844)
            page.goto(base + "/#/tasks", wait_until="domcontentloaded")
            page.wait_for_selector(".tasks-page", timeout=20000)
            labels = page.evaluate(
                """() => [...document.querySelectorAll('.nav .nav-item__label')]
                    .filter((l) => l.closest('.nav-item').offsetParent !== null)
                    .map((l) => ({ text: l.textContent.trim(), clipped: l.scrollWidth > l.clientWidth + 1 }))"""
            )
            check("390+180% 底部导航标签无裁切", labels and all(not x["clipped"] for x in labels), json.dumps(labels, ensure_ascii=False))
            sub = page.evaluate(
                """() => {
                    const head = document.querySelector('.view-head');
                    const s = head?.querySelector('.view-sub');
                    if (!head || !s) return null;
                    return { w: s.clientWidth, headW: head.clientWidth, h: s.clientHeight, text: s.textContent.trim() };
                }"""
            )
            check(
                "390+180% 任务副标题独占整行且可读",
                sub and sub["w"] >= sub["headW"] * 0.85 and sub["h"] >= 30 and "完成任务" in sub["text"],
                json.dumps(sub, ensure_ascii=False),
            )
            page.screenshot(path=str(OUT / "visual_mobile_tasks_390_f180.png"))
            ctx_a.close()

            print("\n[B] 390 + 180% en：底部导航短词（M1）")
            en_init = "try { localStorage.setItem('cloudnetp.lang', 'en-US'); } catch (e) {}"
            ctx_b, page_b, err_b = new_page(alice_token, 390, 844, init_script=en_init)
            page_b.goto(base + "/#/tasks", wait_until="domcontentloaded")
            page_b.wait_for_selector(".tasks-page", timeout=20000)
            labels_b = page_b.evaluate(
                """() => [...document.querySelectorAll('.nav .nav-item__label')]
                    .filter((l) => l.closest('.nav-item').offsetParent !== null)
                    .map((l) => ({ text: l.textContent.trim(), clipped: l.scrollWidth > l.clientWidth + 1 }))"""
            )
            check(
                "390+180% en 底部导航无裁切且快传用短词",
                labels_b
                and all(not x["clipped"] for x in labels_b)
                and any(x["text"] == "Quick" for x in labels_b),
                json.dumps(labels_b, ensure_ascii=False),
            )
            ctx_b.close()

            print("\n[C] 390 消息中心：未读角标与头部拆行（M3 / L2）")
            st, _ = http(base, "POST", "/api/quota/requests", carol_cookie, {
                "increaseBytes": 2 * GB,
                "reason": "备份毕业设计全部版本与素材，空间不足",
            })
            check("carol 提交扩容申请", st in (200, 201), str(st))
            st, reqs = http(base, "GET", "/api/admin/quota-requests?status=pending", boss_cookie)
            rid = (reqs.get("items") or [{}])[0].get("id")
            st, _ = http(base, "POST", f"/api/admin/quota-requests/{rid}/review", boss_cookie, {
                "approve": True, "approvedBytes": 2 * GB, "reply": "先批 2GB",
            })
            check("管理员批准扩容申请", st == 200, str(st))

            ctx_c, page_c, err_c = new_page(carol_token, 390, 844)
            page_c.goto(base + "/#/notices", wait_until="domcontentloaded")
            page_c.wait_for_selector(".notice-body", timeout=20000)
            page_c.wait_for_selector(".notice-item.is-unread", timeout=20000)
            dot = page_c.evaluate(
                """() => {
                    const item = document.querySelector('.notice-item.is-unread');
                    return {
                        titleAfter: getComputedStyle(item.querySelector('.notice-item__title'), '::after').content,
                        iconAfter: getComputedStyle(item.querySelector('.notice-item__icon'), '::after').content,
                    };
                }"""
            )
            check(
                "未读圆点改在图标角标上（标题不再 inline 掉行）",
                dot["titleAfter"] in ("none", "normal", "") and dot["iconAfter"] not in ("none", "normal", ""),
                json.dumps(dot),
            )
            head_c = page_c.evaluate(
                """() => {
                    const head = document.querySelector('.view-head');
                    const title = head.querySelector('.view-title').getBoundingClientRect();
                    const btn = head.querySelector('[data-act="read-all"]');
                    const icons = [...head.querySelectorAll('.icon-btn')].map((b) => b.getBoundingClientRect());
                    const sub = head.querySelector('.view-sub');
                    const br = btn?.getBoundingClientRect();
                    return {
                        sameRow: br ? Math.abs(br.top - title.top) < 10 : null,
                        btnClipped: btn ? btn.scrollWidth > btn.clientWidth + 1 : null,
                        iconsSameRow: icons.every((b) => Math.abs(b.top - title.top) < 10),
                        subBelow: sub ? sub.getBoundingClientRect().top >= title.bottom - 4 : null,
                    };
                }"""
            )
            check(
                "390 消息中心标题 + 操作同一行、副标题换行铺满",
                head_c["sameRow"] is True
                and head_c["iconsSameRow"] is True
                and head_c["btnClipped"] is False
                and head_c["subBelow"] is True,
                json.dumps(head_c),
            )
            page_c.screenshot(path=str(OUT / "visual_mobile_notices_390.png"))
            ctx_c.close()

            print("\n[D] 后台 1440：任务计数单份 / 编辑器条件占位 / 看板娘默认收起（H2 / H3 / M4）")
            ctx_d, page_d, err_d = new_page(boss_token, 1440, 900, 1)
            page_d.goto(base + "/#/admin/tasks", wait_until="domcontentloaded")
            page_d.wait_for_selector(".admin-nav", timeout=20000)
            page_d.wait_for_selector("[data-task]", timeout=20000)
            counts = page_d.evaluate(
                """() => ({
                    countEls: document.querySelectorAll('.admin-body .admin-count').length,
                    dataCount: document.querySelectorAll('.admin-body [data-count]').length,
                    text: document.querySelector('.admin-body .admin-count')?.textContent.trim(),
                })"""
            )
            check(
                "后台「共 N 个任务」只渲染一处",
                counts["countEls"] == 1 and counts["dataCount"] == 0 and "共 1 个任务" in (counts["text"] or ""),
                json.dumps(counts, ensure_ascii=False),
            )
            check("后台看板娘默认收起（is-hidden）", page_d.evaluate("() => document.getElementById('mascot').classList.contains('is-hidden')"))

            page_d.locator("[data-task-new]").click()
            page_d.wait_for_selector("[data-task-editor]:not([hidden])", timeout=10000)
            zone = page_d.evaluate(
                """() => {
                    const z = document.querySelector('[data-cond-zone]');
                    const bodyText = document.querySelector('.admin-body')?.textContent || "";
                    return {
                        present: !!z,
                        h: z?.clientHeight,
                        hint: !!document.querySelector('[data-cond-none]'),
                        leakedComment: bodyText.includes("条件分组统一放在") || bodyText.includes("视觉修复 M4"),
                        leakedHint: bodyText.includes("这类任务没有额外完成条件"),
                    };
                }"""
            )
            check(
                "任务编辑器保留条件占位且不显示注释/说明文字",
                zone["present"] and not zone["hint"] and not zone["leakedComment"] and not zone["leakedHint"],
                json.dumps(zone, ensure_ascii=False),
            )

            def body_height() -> int:
                return page_d.evaluate("() => document.querySelector('.admin-body').clientHeight")

            h_simple = body_height()
            page_d.locator('[data-task-field="taskType"]').select_option("upload")
            page_d.wait_for_selector('[data-cond-group="upload"]:not([hidden])', timeout=5000)
            h_upload = body_height()
            hint_gone = page_d.evaluate("() => !document.querySelector('[data-cond-none]')")
            check("切到上传类型后无旧说明元素残留", hint_gone is True)
            page_d.locator('[data-task-field="taskType"]').select_option("simple")
            page_d.wait_for_timeout(120)
            h_back = body_height()
            check(
                "切任务类型不再 ~80px 高度跳动",
                abs(h_upload - h_simple) <= 24 and abs(h_back - h_simple) <= 4,
                f"simple={h_simple} upload={h_upload} back={h_back}",
            )

            top = page_d.evaluate(TOPMOST_JS, {"sel": "[data-task-save]"})
            check(
                "看板娘默认收起后编辑器保存按钮无遮挡",
                top["found"] and not top["covered"],
                json.dumps(top, ensure_ascii=False),
            )

            page_d.locator('[data-tab="personal"]').click()
            page_d.wait_for_selector('[data-pf="showMascot"]', timeout=15000, state="attached")
            default_off = page_d.evaluate("() => !document.querySelector('[data-pf=\"showMascot\"]').checked")
            check("管理员个人设置「显示看板娘」默认关", default_off)
            # 自绘 switch：input 本身不可见，点它的 label
            page_d.locator('label.switch:has(input[data-pf="showMascot"])').click()
            page_d.wait_for_timeout(400)
            reopened = page_d.evaluate(
                """() => {
                    const m = document.getElementById('mascot');
                    return {
                        hidden: m.classList.contains('is-hidden'),
                        guarded: m.classList.contains('is-guarded'),
                        checked: document.querySelector('[data-pf="showMascot"]').checked,
                    };
                }"""
            )
            check(
                "重新打开看板娘：is-hidden 解除（遮挡保护仍可再收）",
                reopened["hidden"] is False and reopened["checked"] is True,
                json.dumps(reopened),
            )
            page_d.locator('label.switch:has(input[data-pf="showMascot"])').click()
            ctx_d.close()

            print("\n[E] 用户端 1280：看板娘遮挡保护（H2）")
            ctx_e, page_e, err_e = new_page(alice_token, 1280, 900, 1)
            page_e.goto(base + "/#/quota", wait_until="domcontentloaded")
            page_e.wait_for_selector("[data-quota-form]:not([hidden])", timeout=20000)
            try:
                page_e.wait_for_function(
                    "() => document.getElementById('mascot')?.classList.contains('is-guarded')", timeout=6000
                )
                guarded = True
            except Exception:
                guarded = False
            check("#/quota 提交按钮被看板娘压住时自动收起（is-guarded）", guarded)
            top_q = page_e.evaluate(TOPMOST_JS, {"sel": "[data-submit]"})
            check(
                "#/quota 提交按钮无遮挡可点",
                top_q["found"] and not top_q["covered"],
                json.dumps(top_q, ensure_ascii=False),
            )
            # 打开「选择要发送的文件」弹层：模态遮罩期间暂停遮挡保护，看板娘不被隐藏
            page_e.evaluate(
                """async () => {
                    const { pickNodes } = await import("/static/js/ui/file-browser.js");
                    pickNodes({ title: "选择要发送的文件", mode: "any" });
                }"""
            )
            page_e.wait_for_selector(".picker-backdrop", timeout=10000)
            page_e.wait_for_timeout(350)
            picker_guard = page_e.evaluate(
                "() => document.getElementById('mascot').classList.contains('is-guarded')"
            )
            check("文件选择弹层打开时看板娘不被遮挡保护隐藏", picker_guard is False, f"guarded={picker_guard}")
            page_e.locator(".picker [data-act='cancel']").click()
            page_e.wait_for_timeout(350)
            page_e.screenshot(path=str(OUT / "visual_quota_guard_1280_dark.png"))

            page_e.goto(base + "/#/files", wait_until="domcontentloaded")
            page_e.wait_for_selector(".view-root", timeout=20000)
            page_e.wait_for_timeout(600)
            files_state = page_e.evaluate(
                """() => {
                    const m = document.getElementById('mascot');
                    return { hidden: m.classList.contains('is-hidden'), guarded: m.classList.contains('is-guarded') };
                }"""
            )
            check(
                "#/files 无遮挡时看板娘正常显示（不回归拖动 / 缩放 / 对话）",
                files_state["hidden"] is False and files_state["guarded"] is False,
                json.dumps(files_state),
            )

            page_e.goto(base + "/#/settings", wait_until="domcontentloaded")
            page_e.wait_for_selector('[data-settings-tab="mascot"]', timeout=20000)
            page_e.wait_for_selector('[data-settings-pane="appearance"]:not([hidden])', timeout=20000)
            page_e.wait_for_timeout(700)
            appearance_state = page_e.evaluate(
                """() => {
                    const m = document.getElementById('mascot');
                    return {
                        hidden: m.classList.contains('is-hidden'),
                        guarded: m.classList.contains('is-guarded'),
                        opacity: Number(getComputedStyle(m).opacity),
                    };
                }"""
            )
            check(
                "打开设置-外观时看板娘保持显示（不被遮挡保护隐藏）",
                appearance_state["hidden"] is False
                and appearance_state["guarded"] is False
                and appearance_state["opacity"] > 0.9,
                json.dumps(appearance_state),
            )
            page_e.locator('[data-settings-tab="mascot"]').click()
            page_e.wait_for_selector('[data-toggle="showMascot"]', timeout=20000, state="attached")
            sw = page_e.locator('label.switch:has(input[data-toggle="showMascot"])')
            sw.click()  # 关
            page_e.wait_for_timeout(300)
            off_state = page_e.evaluate("() => document.getElementById('mascot').classList.contains('is-hidden')")
            sw.click()  # 开
            page_e.wait_for_timeout(400)
            on_state = page_e.evaluate(
                """() => {
                    const m = document.getElementById('mascot');
                    return { hidden: m.classList.contains('is-hidden') };
                }"""
            )
            check(
                "设置开关仍能收起 / 重新打开看板娘",
                off_state is True and on_state["hidden"] is False,
                f"off={off_state} on={json.dumps(on_state)}",
            )
            ctx_e.close()

            print("\n[F] 公开分享页 390：文件头与预览回退（H1 / L4）")
            ctx_f, page_f, err_f = new_page("", 390, 844)
            page_f.goto(base + "/s/" + "V" * 43, wait_until="domcontentloaded")
            page_f.wait_for_selector(".share-file", timeout=20000)
            page_f.wait_for_timeout(500)
            share_head = page_f.evaluate(
                """() => {
                    const head = document.querySelector('.share-file');
                    const main = head.querySelector('.share-file__main');
                    const actions = head.querySelector('.share-card__actions');
                    const name = head.querySelector('.share-file__name');
                    const mr = main.getBoundingClientRect();
                    const ar = actions.getBoundingClientRect();
                    return {
                        mainW: main.clientWidth,
                        wrapped: ar.top > mr.bottom - 2,
                        nameH: name.clientHeight,
                        broken: document.querySelector('.share-preview--image')?.classList.contains('is-img-broken'),
                        imgs: document.querySelectorAll('.share-preview--image img').length,
                        fallbackShown: !!document.querySelector('.share-preview--image .share-preview__fallback')?.offsetParent,
                    };
                }"""
            )
            check(
                "390 文件头按钮组换行铺满、文件名单行完整",
                share_head["wrapped"] and share_head["mainW"] >= 200 and share_head["nameH"] < 40,
                json.dumps(share_head),
            )
            check(
                "图片预览加载失败回退为文件图标（无破图）",
                share_head["broken"] is True and share_head["imgs"] == 0 and share_head["fallbackShown"] is True,
                json.dumps(share_head),
            )
            page_f.screenshot(path=str(OUT / "visual_share_390.png"))
            ctx_f.close()

            print("\n[G] 暗色看板娘气泡对比度（L5）")
            ctx_g, page_g, err_g = new_page(alice_token, 1440, 900, 1)
            page_g.goto(base + "/#/tasks", wait_until="domcontentloaded")
            page_g.wait_for_selector(".tasks-page", timeout=20000)
            contrast = page_g.evaluate(
                """() => {
                    const bubble = document.getElementById('mascot-bubble');
                    bubble.classList.add('is-on');
                    const cs = getComputedStyle(bubble);
                    const parse = (c) => (c.match(/[-\\d.]+/g) || []).map(Number);
                    const lum = ([r, g, b]) => {
                        const f = (v) => { v /= 255; return v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4; };
                        return 0.2126 * f(r) + 0.7152 * f(g) + 0.0722 * f(b);
                    };
                    const bg = parse(cs.backgroundColor);
                    const fg = parse(cs.color);
                    const a = bg.length > 3 ? bg[3] : 1;
                    // 94% 面板色合成到暗色页面底（近黑）上
                    const mixed = [0, 1, 2].map((i) => bg[i] * a + 8 * (1 - a));
                    const l1 = lum(mixed);
                    const l2 = lum(fg.slice(0, 3));
                    return {
                        ratio: (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05),
                        bg: cs.backgroundColor, fg: cs.color,
                    };
                }"""
            )
            check("暗色气泡文字对比度 ≥ 4.5", contrast["ratio"] >= 4.5, json.dumps(contrast))
            ctx_g.close()

            print("\n[H] 390 + 180% 设置页签渐隐（L6）")
            ctx_h, page_h, err_h = new_page(alice_token, 390, 844)
            page_h.goto(base + "/#/settings", wait_until="domcontentloaded")
            page_h.wait_for_selector(".settings-tabs", timeout=20000)
            page_h.wait_for_timeout(400)
            st0 = page_h.evaluate(
                """() => {
                    const el = document.querySelector('.settings-tabs');
                    return {
                        end: el.classList.contains('is-clip-end'),
                        start: el.classList.contains('is-clip-start'),
                        mask: getComputedStyle(el).maskImage || getComputedStyle(el).webkitMaskImage || 'none',
                        overflow: el.scrollWidth - el.clientWidth,
                    };
                }"""
            )
            check("设置页签溢出时右端渐隐提示", st0["end"] and not st0["start"] and st0["mask"] != "none", json.dumps(st0))
            page_h.evaluate(
                """() => { const el = document.querySelector('.settings-tabs'); el.scrollLeft = el.scrollWidth; el.dispatchEvent(new Event('scroll')); }"""
            )
            page_h.wait_for_timeout(200)
            st1 = page_h.evaluate(
                """() => { const el = document.querySelector('.settings-tabs'); return { end: el.classList.contains('is-clip-end'), start: el.classList.contains('is-clip-start') }; }"""
            )
            check("滚到最右后渐隐切到左端", (not st1["end"]) and st1["start"], json.dumps(st1))
            page_h.screenshot(path=str(OUT / "visual_settings_tabs_390_f180.png"))
            ctx_h.close()

            print("\n[I] 390 后台分类栏渐隐（L3）")
            ctx_i, page_i, err_i = new_page(boss_token, 390, 844, 1)
            page_i.goto(base + "/#/admin", wait_until="domcontentloaded")
            page_i.wait_for_selector(".admin-side", timeout=20000)
            page_i.wait_for_timeout(400)
            an0 = page_i.evaluate(
                """() => {
                    const el = document.querySelector('.admin-side');
                    return {
                        end: el.classList.contains('is-clip-end'),
                        start: el.classList.contains('is-clip-start'),
                        mask: getComputedStyle(el).maskImage || getComputedStyle(el).webkitMaskImage || 'none',
                    };
                }"""
            )
            check("后台分类栏溢出时右端渐隐提示", an0["end"] and not an0["start"] and an0["mask"] != "none", json.dumps(an0))
            page_i.evaluate(
                """() => { const el = document.querySelector('.admin-side'); el.scrollLeft = el.scrollWidth; el.dispatchEvent(new Event('scroll')); }"""
            )
            page_i.wait_for_timeout(200)
            an1 = page_i.evaluate(
                """() => { const el = document.querySelector('.admin-side'); return { end: el.classList.contains('is-clip-end'), start: el.classList.contains('is-clip-start') }; }"""
            )
            check("分类栏滚到最右后渐隐切到左端", (not an1["end"]) and an1["start"], json.dumps(an1))
            page_i.screenshot(path=str(OUT / "visual_admin_side_390.png"))
            ctx_i.close()

            print("\n[J] 控制台")
            real = [
                e for e in err_a + err_b + err_c + err_d + err_e + err_f + err_g + err_h + err_i
                if "favicon" not in e.lower()
            ]
            check("无 JS 异常", not real, str(real[:3]))

            browser.close()
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        log_file.close()

    print(f"\n===== {PASSED} 通过 / {FAILED} 失败 =====")
    if FAILED == 0:
        shutil.rmtree(tmp, ignore_errors=True)
    else:
        print("临时目录保留：" + str(tmp))
    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
