# -*- coding: utf-8 -*-
"""存储增长 UI：任务中心 / 存储扩容 / 后台扩容申请与任务中心。

    ./.venv/Scripts/python.exe scripts/quota_growth_ui.py
"""

from __future__ import annotations

import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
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
            return exc.code, json.loads(raw.decode("utf-8"))
        except Exception:
            return exc.code, raw.decode("utf-8", errors="replace")


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="cloudnetp-growthui-")).resolve()
    db_path = tmp / "ui.db"

    os.environ.update(
        {
            "DATABASE_URL": f"sqlite:///{db_path.as_posix()}",
            "STORAGE_DIR": str(tmp / "storage"),
            "DB_FALLBACK_ENABLED": "0",
            "DB_PROBE_INTERVAL": "0",
            "DB_MIRROR_INTERVAL": "0",
            "SECRET_KEY": "ui-growth-secret",
            "MAIL_ENABLED": "false",
            "RELOAD": "false",
        }
    )

    from app.config import settings
    from app.db import SessionLocal, engine, ensure_schema
    from app.models import AdminAccount, User, utcnow
    from app.security import create_admin_token, create_token, hash_password

    ensure_schema(engine)
    with SessionLocal() as db:
        boss = User(
            username="uiboss",
            password_hash=hash_password(PW),
            quota_bytes=10 * GB,
            role=1,
            is_super=True,
            token_version=1,
            created_at=utcnow(),
        )
        alice = User(
            username="uialice",
            password_hash=hash_password(PW),
            quota_bytes=5 * GB,
            token_version=1,
            created_at=utcnow(),
        )
        db.add_all([boss, alice])
        db.flush()
        admin = AdminAccount(
            username="uibossadmin",
            password_hash=hash_password(PW),
            is_super=True,
            legacy_user_id=boss.id,
            token_version=1,
            created_at=utcnow(),
            updated_at=utcnow(),
        )
        db.add(admin)
        # 只有 tasks.view、没有 tasks.manage 的普通管理员（F5 只读界面回归）
        viewer = AdminAccount(
            username="uiviewer",
            password_hash=hash_password(PW),
            is_super=False,
            permission_overrides={"tasks.manage": False},
            token_version=1,
            created_at=utcnow(),
            updated_at=utcnow(),
        )
        db.add(viewer)
        db.commit()
        boss_id, alice_id = boss.id, alice.id
        boss_token = create_token(boss.id, boss.token_version)
        alice_token = create_token(alice.id, alice.token_version)
        viewer_token = create_admin_token(viewer.id, viewer.token_version)
        boss_cookie = f"cloudnetp_session={boss_token}"
        alice_cookie = f"cloudnetp_session={alice_token}"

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
        [str(VENV_PY), "main.py"],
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
        st, data = http(base, "POST", "/api/admin/tasks", boss_cookie, {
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
        st, data = http(base, "POST", "/api/admin/tasks", boss_cookie, {
            "title": "提交个人介绍",
            "description": "填写说明后等待管理员审核",
            "taskType": "manual",
            "condition": {},
            "rewardBytes": 1 * GB,
            "rewardExpireDays": 0,
            "repeatType": "once",
            "enabled": True,
            "sortOrder": 2,
        })
        check("创建人工审核任务", st == 201, str(st))

        with sync_playwright() as p:
            try:
                browser = p.chromium.launch(channel="chrome", headless=True)
            except Exception:
                browser = p.chromium.launch(executable_path=CHROME, headless=True)

            def new_page(
                token: str,
                width: int,
                height: int,
                device_scale_factor: int = 2,
                cookie_name: str = "cloudnetp_session",
                init_script: str = "",
            ):
                ctx = browser.new_context(
                    viewport={"width": width, "height": height},
                    device_scale_factor=device_scale_factor,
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

            print("\n[A] 用户任务中心")
            ctx_u, page, user_errors = new_page(alice_token, 1280, 1000)
            page.goto(base + "/#/tasks", wait_until="domcontentloaded")
            page.wait_for_selector(".tasks-page", timeout=20000)
            page.wait_for_selector("[data-task-card]", timeout=20000)
            check("侧栏有任务中心入口", page.locator('#nav [data-route="tasks"]').count() == 1)
            check("侧栏存储卡有任务 / 扩容链接", page.locator(".nav__storage-links a").count() == 2, str(page.locator(".nav__storage-links").inner_text()))
            check("显示两个任务卡片", page.locator("[data-task-card]").count() == 2)
            check("任务中心显示配额 5.0 GB", "5.0 GB" in page.locator(".nav__storage").inner_text(), page.locator(".nav__storage").inner_text().replace("\n", " "))
            check("页面标题正确", "任务中心" in page.title())

            card = page.locator("[data-task-card]", has_text="每日签到")
            card.locator('[data-task-act="complete"]').click()
            page.wait_for_function(
                """() => {
                    const c = [...document.querySelectorAll('[data-task-card]')].find((x) => x.textContent.includes('每日签到'));
                    return c && c.textContent.includes('已完成');
                }""",
                timeout=15000,
            )
            check("签到后卡片变为已完成", "已完成" in card.inner_text())
            page.wait_for_function(
                "() => document.querySelector('.nav__storage')?.textContent.includes('6.0 GB')",
                timeout=15000,
            )
            check("侧栏配额随奖励刷新为 6.0 GB", "6.0 GB" in page.locator(".nav__storage").inner_text())

            manual = page.locator("[data-task-card]", has_text="提交个人介绍")
            manual.locator("[data-proof]").fill("我按要求完成了个人介绍说明")
            manual.locator('[data-task-act="submit"]').click()
            page.wait_for_function(
                """() => {
                    const c = [...document.querySelectorAll('[data-task-card]')].find((x) => x.textContent.includes('提交个人介绍'));
                    return c && c.textContent.includes('待审核');
                }""",
                timeout=15000,
            )
            check("人工任务提交后显示待审核", "待审核" in manual.inner_text())
            page.screenshot(path=str(OUT / "growth_user_tasks.png"))

            print("\n[B] 用户存储扩容申请")
            page.goto(base + "/#/quota", wait_until="domcontentloaded")
            page.wait_for_selector("[data-quota-form]:not([hidden])", timeout=20000)
            check("扩容页面标题正确", "存储扩容" in page.title())
            # F4：0.5 GB 不能放行到后端 422，前端直接给中文提示
            page.fill("[data-gb]", "0.5")
            page.fill("[data-reason]", "测试不足 1GB 的校验提示")
            page.click("[data-submit]")
            page.wait_for_selector(".toast--error", timeout=8000)
            toast_text = page.locator("#toast-host").inner_text()
            check("F4 0.5GB 被前端拦截并提示中文", "单次至少增加 1 GB" in toast_text, toast_text[:80])
            check("F4 拦截后表单仍在且未提交", page.locator("[data-quota-form]").is_visible())
            page.fill("[data-gb]", "2")
            page.fill("[data-reason]", "备份工作资料需要更多空间")
            check("字数统计更新", page.locator("[data-count]").inner_text().startswith("12 / 500"), page.locator("[data-count]").inner_text())
            page.click("[data-submit]")
            page.wait_for_function(
                """() => {
                    const f = document.querySelector('[data-quota-form]');
                    return f && f.hidden && document.querySelector('[data-list]')?.textContent.includes('待审核');
                }""",
                timeout=15000,
            )
            check("提交后显示待审核且表单收起", page.locator('[data-quota-form]').is_hidden())
            check("待审核提示文案出现", "已有一条申请正在审核中" in page.locator("[data-note]").inner_text())
            check("申请列表显示申请理由", "备份工作资料需要更多空间" in page.locator("[data-list]").inner_text())
            page.screenshot(path=str(OUT / "growth_user_quota.png"))

            print("\n[C] 后台：扩容申请审批")
            ctx_a, apage, admin_errors = new_page(boss_token, 1440, 1000, 1)
            apage.goto(base + "/#/admin", wait_until="domcontentloaded")
            apage.wait_for_selector(".admin-nav", timeout=20000)
            apage.locator('[data-tab="quota"]').click()
            apage.wait_for_function(
                "() => document.querySelector('.admin-body')?.textContent.includes('备份工作资料需要更多空间')",
                timeout=15000,
            )
            check("后台扩容申请页签可用", apage.locator('.admin-nav [data-tab="quota"]').count() == 1)
            check("列表显示申请人和理由", "uialice" in apage.locator(".admin-body").inner_text())
            apage.locator("[data-quota-approve]").click()
            apage.wait_for_selector("#dialog-host .dialog", timeout=10000)
            # F4：后台批准额度 <1GB 校验失败要留在弹窗内提示，而不是直接关闭
            apage.fill('#dialog-host [name="gb"]', "0.5")
            apage.click('#dialog-host [data-act="ok"]')
            apage.wait_for_selector('#dialog-host [data-field="gb"] [data-error]:not([hidden])', timeout=8000)
            dialog_error = apage.locator('#dialog-host [data-field="gb"] [data-error]').inner_text()
            check(
                "F4 后台批准额度 <1GB 留在弹窗内中文提示",
                apage.locator("#dialog-host .dialog").count() == 1 and "批准额度至少为 1 GB" in dialog_error,
                dialog_error[:80],
            )
            apage.fill('#dialog-host [name="gb"]', "1.5")
            apage.fill('#dialog-host [name="reply"]', "先批 1.5GB")
            apage.click('#dialog-host [data-act="ok"]')
            apage.wait_for_function(
                "() => !document.querySelector('#dialog-host .dialog')",
                timeout=10000,
            )
            apage.locator('[data-filter="all"]').click()
            apage.wait_for_function(
                "() => document.querySelector('.admin-body .feedback-list')?.textContent.includes('1.5 GB')",
                timeout=15000,
            )
            list_text = apage.locator(".admin-body .feedback-list").inner_text()
            check("审批通过后状态已通过", "已通过" in list_text, list_text[:120])
            check("页面显示批准增加 1.5 GB", "批准增加：1.5 GB" in list_text, list_text[:160])

            print("\n[D] 后台：任务中心新建与提交审核")
            apage.locator('[data-tab="tasks"]').click()
            apage.wait_for_selector("[data-task-new]", timeout=15000)
            apage.locator("[data-task-new]").click()
            apage.wait_for_selector("[data-task-editor]:not([hidden])", timeout=10000)
            apage.fill('[data-task-field="title"]', "后台新建一键任务")
            apage.fill('[data-task-field="description"]', "测试后台任务表单")
            apage.fill('[data-task-field="rewardGb"]', "1")
            apage.locator("[data-task-save]").click()
            apage.wait_for_function(
                "() => document.querySelector('.admin-body')?.textContent.includes('后台新建一键任务')",
                timeout=15000,
            )
            check("后台新建任务出现在列表", "后台新建一键任务" in apage.locator(".admin-body").inner_text())
            st, tasks = http(base, "GET", "/api/admin/tasks", boss_cookie)
            created = [t for t in tasks.get("items", []) if t.get("title") == "后台新建一键任务"]
            check("新任务已落库且类型 simple", len(created) == 1 and created[0].get("taskType") == "simple", str(created)[:100])

            apage.locator('[data-task-view="submissions"]').click()
            apage.wait_for_function(
                "() => document.querySelector('.admin-body')?.textContent.includes('提交个人介绍')",
                timeout=15000,
            )
            check("提交审核列表显示用户提交", "我按要求完成了个人介绍说明" in apage.locator(".admin-body").inner_text())
            apage.locator("[data-sub-approve]").click()
            apage.wait_for_selector("#dialog-host .dialog", timeout=10000)
            apage.fill('#dialog-host [name="reply"]', "审核通过")
            apage.click('#dialog-host [data-act="ok"]')
            apage.wait_for_function("() => !document.querySelector('#dialog-host .dialog')", timeout=10000)
            apage.wait_for_function(
                "() => !document.querySelector('.admin-body')?.textContent.includes('我按要求完成了个人介绍说明')",
                timeout=15000,
            )
            check("审核通过后待审核列表清空", "我按要求完成了个人介绍说明" not in apage.locator(".admin-body").inner_text())
            apage.screenshot(path=str(OUT / "growth_admin_tasks.png"))

            print("\n[E] 用户侧结果确认")
            page.goto(base + "/#/tasks", wait_until="domcontentloaded")
            page.wait_for_selector("[data-task-card]", timeout=20000)
            page.wait_for_function(
                """() => {
                    const c = [...document.querySelectorAll('[data-task-card]')].find((x) => x.textContent.includes('提交个人介绍'));
                    return c && c.textContent.includes('已完成');
                }""",
                timeout=15000,
            )
            check("人工任务审核通过后显示已完成", "已完成" in page.locator("[data-task-card]", has_text="提交个人介绍").inner_text())
            summary_text = page.locator("[data-summary]").inner_text().replace("\n", " ")
            check("任务奖励汇总显示基础+奖励", "基础配额 6.5 GB" in summary_text and "任务奖励 2.0 GB" in summary_text, summary_text)
            st, me = http(base, "GET", "/api/me", alice_cookie)
            u = me.get("user", {})
            check("用户有效配额 = 5 + 1.5 + 2GB", u.get("quotaBytes") == int(5 * GB + 1.5 * GB + 2 * GB), str(u.get("quotaBytes")))
            check("用户基础配额 = 5 + 1.5GB", u.get("baseQuotaBytes") == int(5 * GB + 1.5 * GB), str(u.get("baseQuotaBytes")))
            check("用户任务奖励 = 2GB", u.get("bonusQuotaBytes") == 2 * GB, str(u.get("bonusQuotaBytes")))
            page.screenshot(path=str(OUT / "growth_user_tasks_after.png"))

            print("\n[F] 消息中心")
            page.goto(base + "/#/notices", wait_until="domcontentloaded")
            page.wait_for_selector(".notice-body", timeout=20000)
            page.wait_for_function(
                "() => document.querySelector('.notice-body')?.textContent.includes('扩容申请')",
                timeout=15000,
            )
            body = page.locator(".notice-body").inner_text()
            check("收到扩容申请通过通知", "存储扩容申请已通过" in body or "扩容申请" in body)
            check("收到任务奖励通知", "任务" in body)

            print("\n[G] 390px 不横向溢出")
            ctx_m, mpage, mobile_errors = new_page(alice_token, 390, 844, 2)
            mpage.goto(base + "/#/tasks", wait_until="domcontentloaded")
            mpage.wait_for_selector(".tasks-page", timeout=20000)
            overflow = mpage.evaluate("() => document.documentElement.scrollWidth - document.documentElement.clientWidth")
            check("移动端任务中心不溢出", overflow <= 1, str(overflow))
            mpage.screenshot(path=str(OUT / "growth_mobile_tasks.png"))
            ctx_m.close()

            ctx_am, ampage, admin_mobile_errors = new_page(boss_token, 390, 844, 1)
            ampage.goto(base + "/#/admin", wait_until="domcontentloaded")
            ampage.wait_for_selector(".admin-nav", timeout=20000)
            ampage.locator('[data-tab="tasks"]').click()
            ampage.wait_for_selector("[data-task-new]", timeout=15000)
            overflow_a = ampage.evaluate("() => document.documentElement.scrollWidth - document.documentElement.clientWidth")
            check("移动端后台任务中心不溢出", overflow_a <= 1, str(overflow_a))
            ctx_am.close()

            print("\n[I] F1/F2/F3/F5/F6/F7 前端修复回归")
            # ---- API 准备：字节任务 x2、未来截止任务、待审核任务示例 ----
            st, _ = http(base, "POST", "/api/admin/tasks", boss_cookie, {
                "title": "字节上传任务A", "description": "切换 metric 回归", "taskType": "upload",
                "condition": {"metric": "bytes", "target": 100 * 1024 * 1024},
                "rewardBytes": 1 * GB, "rewardExpireDays": 0, "repeatType": "once",
                "enabled": True, "sortOrder": 10,
            })
            check("创建字节上传任务A", st == 201, str(st))
            st, _ = http(base, "POST", "/api/admin/tasks", boss_cookie, {
                "title": "字节上传任务B", "description": "切换任务类型回归", "taskType": "upload",
                "condition": {"metric": "bytes", "target": 100 * 1024 * 1024},
                "rewardBytes": 1 * GB, "rewardExpireDays": 0, "repeatType": "once",
                "enabled": True, "sortOrder": 11,
            })
            check("创建字节上传任务B", st == 201, str(st))
            ends_at = (datetime.now(timezone.utc) + timedelta(days=1)).replace(microsecond=0).isoformat().replace("+00:00", "Z")
            st, _ = http(base, "POST", "/api/admin/tasks", boss_cookie, {
                "title": "未来截止任务", "description": "截止时间是明天", "taskType": "simple",
                "condition": {}, "rewardBytes": 1 * GB, "rewardExpireDays": 0, "repeatType": "once",
                "enabled": True, "sortOrder": 12, "endsAt": ends_at,
            })
            check("创建未来截止任务", st == 201, str(st))
            st, _ = http(base, "POST", "/api/admin/tasks", boss_cookie, {
                "title": "待审核任务示例", "description": "用于 F7 跳转", "taskType": "manual",
                "condition": {}, "rewardBytes": 1 * GB, "rewardExpireDays": 0, "repeatType": "once",
                "enabled": True, "sortOrder": 13,
            })
            check("创建待审核任务示例", st == 201, str(st))
            st, tasks_now = http(base, "GET", "/api/admin/tasks", boss_cookie)
            example_task = next((t for t in tasks_now.get("items", []) if t.get("title") == "待审核任务示例"), None)
            check("示例任务已创建", st == 200 and example_task is not None, str(st))
            st, _ = http(base, "POST", f"/api/tasks/{example_task['id']}/submit", alice_cookie, {"proofText": "等待审核的任务提交示例"})
            check("示例任务提交 pending", st == 201, str(st))

            # F1：formatTime 未来时间不再显示「刚刚」
            time_info = page.evaluate(
                """async () => {
                    const { formatTime } = await import('/static/js/api.js');
                    const pad = (n) => String(n).padStart(2, '0');
                    const future = new Date(Date.now() + 86400_000);
                    const past = new Date(Date.now() - 120_000);
                    return {
                        futureText: formatTime(future.toISOString()),
                        futureExpected: `${future.getFullYear()}-${pad(future.getMonth() + 1)}-${pad(future.getDate())} ${pad(future.getHours())}:${pad(future.getMinutes())}`,
                        pastText: formatTime(past.toISOString()),
                    };
                }"""
            )
            check(
                "F1 未来时间显示具体日期时间",
                time_info["futureText"] == time_info["futureExpected"] and "刚刚" not in time_info["futureText"],
                str(time_info["futureText"]),
            )
            check("F1 过去时间仍显示相对时间", "分钟前" in time_info["pastText"], time_info["pastText"])

            # F2：任务编辑器条件字段联动
            apage.goto(base + "/#/admin/tasks", wait_until="domcontentloaded")
            apage.wait_for_selector(".admin-nav", timeout=20000)
            apage.wait_for_function(
                "() => document.querySelector('.admin-body')?.textContent.includes('字节上传任务A')",
                timeout=15000,
            )
            row_a = apage.locator("[data-task]", has_text="字节上传任务A")
            row_a.locator("[data-task-edit]").click()
            apage.wait_for_selector("[data-task-editor]:not([hidden])", timeout=10000)
            upload_group = apage.locator('[data-cond-group="upload"]')
            check(
                "F2 编辑字节任务显示原目标 100MB",
                upload_group.locator('[data-cond="metric"]').input_value() == "bytes"
                and upload_group.locator('[data-cond="targetNum"]').input_value() == "100",
                str(upload_group.locator('[data-cond="targetNum"]').input_value()),
            )
            upload_group.locator('[data-cond="metric"]').select_option("count")
            metric_val = upload_group.locator('[data-cond="targetNum"]').input_value()
            check(
                "F2 切 metric 后不再残留 100/104857600",
                metric_val not in ("100", "104857600") and float(metric_val) > 0,
                metric_val,
            )
            apage.locator("[data-task-save]").click()
            apage.wait_for_function(
                "() => !document.querySelector('[data-task-editor]:not([hidden])')", timeout=10000
            )
            st, tasks_after = http(base, "GET", "/api/admin/tasks", boss_cookie)
            task_a = next((t for t in tasks_after.get("items", []) if t.get("title") == "字节上传任务A"), None)
            check(
                "F2 保存后 metric=count 且目标为默认个数",
                task_a is not None and (task_a.get("condition") or {}).get("metric") == "count"
                and (task_a.get("condition") or {}).get("target") == 10,
                str(task_a and task_a.get("condition")),
            )

            row_b = apage.locator("[data-task]", has_text="字节上传任务B")
            row_b.locator("[data-task-edit]").click()
            apage.wait_for_selector("[data-task-editor]:not([hidden])", timeout=10000)
            apage.locator('[data-task-field="taskType"]').select_option("share")
            apage.wait_for_selector('[data-cond-group="share"]:not([hidden])', timeout=8000)
            share_val = apage.locator('[data-cond-group="share"] [data-cond="targetNum"]').input_value()
            check("F2 切任务类型到 share 目标次数重置为 1", share_val == "1" and share_val != "104857600", share_val)
            apage.locator("[data-task-save]").click()
            apage.wait_for_function(
                "() => !document.querySelector('[data-task-editor]:not([hidden])')", timeout=10000
            )
            st, tasks_after2 = http(base, "GET", "/api/admin/tasks", boss_cookie)
            task_b = next((t for t in tasks_after2.get("items", []) if t.get("title") == "字节上传任务B"), None)
            check(
                "F2 保存后 taskType=share 且 condition 正确",
                task_b is not None and task_b.get("taskType") == "share"
                and (task_b.get("condition") or {}) == {"action": "create", "target": 1},
                str(task_b and (task_b.get("taskType"), task_b.get("condition"))),
            )

            # F7：深链 + 通知磁贴直达「提交审核」
            ctx_f7, page_f7, f7_errors = new_page(boss_token, 1280, 1000, 1)
            page_f7.goto(base + "/#/admin/tasks/submissions", wait_until="domcontentloaded")
            page_f7.wait_for_selector(".admin-nav", timeout=20000)
            page_f7.wait_for_function(
                "() => document.querySelector('[data-task-view=\"submissions\"]')?.classList.contains('is-active')",
                timeout=15000,
            )
            check("F7 深链 #/admin/tasks/submissions 直达提交审核", True)
            page_f7.wait_for_function(
                "() => document.querySelector('.admin-body')?.textContent.includes('等待审核的任务提交示例')",
                timeout=15000,
            )
            check("F7 深链能看到待审核提交", True)
            page_f7.goto(base + "/#/admin", wait_until="domcontentloaded")
            page_f7.wait_for_selector("#notice-btn", timeout=15000)
            page_f7.locator("#notice-btn").click()
            page_f7.wait_for_selector(".notice-body", timeout=15000)
            page_f7.wait_for_selector(".notice-tile", timeout=10000)
            tile = page_f7.locator(".notice-tile", has_text="待审核任务")
            check("F7 待审核任务磁贴存在", tile.count() == 1, str(tile.count()))
            check(
                "F7 磁贴指向提交审核子视图",
                tile.get_attribute("data-pending-link") == "#/admin/tasks/submissions",
                str(tile.get_attribute("data-pending-link")),
            )
            tile.click()
            page_f7.wait_for_function(
                "() => document.querySelector('[data-task-view=\"submissions\"]')?.classList.contains('is-active')",
                timeout=15000,
            )
            page_f7.wait_for_function(
                "() => document.querySelector('.admin-body')?.textContent.includes('等待审核的任务提交示例')",
                timeout=15000,
            )
            check("F7 点击磁贴进入提交审核视图", True)
            ctx_f7.close()

            # F5：仅 tasks.view 的管理员只看到只读列表
            ctx_l, lpage, viewer_errors = new_page(
                viewer_token, 1280, 1000, 1, cookie_name="cloudnetp_admin_session"
            )
            lpage.goto(base + "/#/admin/tasks", wait_until="domcontentloaded")
            lpage.wait_for_selector(".admin-nav", timeout=20000)
            lpage.wait_for_function(
                "() => document.querySelector('.admin-body')?.textContent.includes('字节上传任务A')",
                timeout=15000,
            )
            check("F5 只读管理员能看到任务列表", lpage.locator("[data-task]").count() > 0, str(lpage.locator("[data-task]").count()))
            check("F5 无 tasks.manage 隐藏新建按钮", lpage.locator("[data-task-new]").count() == 0, str(lpage.locator("[data-task-new]").count()))
            check(
                "F5 无 tasks.manage 隐藏编辑/停用/删除",
                lpage.locator("[data-task-edit]").count() == 0
                and lpage.locator("[data-task-toggle]").count() == 0
                and lpage.locator("[data-task-del]").count() == 0,
                str(lpage.locator("[data-task-edit]").count()),
            )
            lpage.locator('[data-task-view="submissions"]').click()
            lpage.wait_for_function(
                "() => document.querySelector('.admin-body')?.textContent.includes('等待审核的任务提交示例')",
                timeout=15000,
            )
            check("F5 只读管理员可见提交审核列表", True)
            check(
                "F5 无 tasks.manage 隐藏通过/驳回按钮",
                lpage.locator("[data-sub-approve]").count() == 0 and lpage.locator("[data-sub-reject]").count() == 0,
                str(lpage.locator("[data-sub-approve]").count()),
            )
            ctx_l.close()

            # F6：关闭自助扩容后任务中心不再显示「申请扩容」
            st, _ = http(base, "PATCH", "/api/admin/settings", boss_cookie, {"quotaRequestEnabled": False})
            check("F6 关闭自助扩容保存 200", st == 200, str(st))
            ctx_q, qpage, quota_errors = new_page(alice_token, 1280, 1000)
            qpage.goto(base + "/#/tasks", wait_until="domcontentloaded")
            qpage.wait_for_selector(".tasks-page", timeout=20000)
            qpage.wait_for_selector("[data-task-card]", timeout=20000)
            qpage.wait_for_timeout(300)
            check(
                "F6 关闭自助扩容后任务中心不显示申请扩容",
                qpage.locator('.view-head a[href="#/quota"]').count() == 0,
                str(qpage.locator('.view-head a[href="#/quota"]').count()),
            )
            check(
                "F6 侧栏也不显示申请扩容入口",
                qpage.locator('.nav__storage-links a[href="#/quota"]').count() == 0,
                str(qpage.locator('.nav__storage-links a[href="#/quota"]').count()),
            )
            st, _ = http(base, "PATCH", "/api/admin/settings", boss_cookie, {"quotaRequestEnabled": True})
            check("F6 重新开启保存 200", st == 200, str(st))
            qpage.reload(wait_until="domcontentloaded")
            qpage.wait_for_selector(".tasks-page", timeout=20000)
            qpage.wait_for_selector("[data-task-card]", timeout=20000)
            check(
                "F6 重新开启后恢复申请扩容入口",
                qpage.locator('.view-head a[href="#/quota"]').count() == 1,
                str(qpage.locator('.view-head a[href="#/quota"]').count()),
            )
            # F1（界面侧）：未来截止时间在任务卡上显示具体日期而不是「刚刚」
            future_card = qpage.locator("[data-task-card]", has_text="未来截止任务")
            future_text = future_card.inner_text()
            check(
                "F1 任务卡截止时间显示具体日期",
                "截止：" in future_text and "刚刚" not in future_text and re.search(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}", future_text),
                future_text.replace("\n", " ")[:120],
            )
            ctx_q.close()

            # F3：英文界面任务条件与待办磁贴
            en_init = "try { localStorage.setItem('cloudnetp.lang', 'en-US'); } catch (e) {}"
            ctx_en, en_page, en_errors = new_page(boss_token, 1280, 1000, 1, init_script=en_init)
            en_page.goto(base + "/#/admin/tasks", wait_until="domcontentloaded")
            en_page.wait_for_selector(".admin-nav", timeout=20000)
            en_page.wait_for_selector("[data-task-new]", timeout=15000)
            en_page.locator("[data-task-new]").click()
            en_page.wait_for_selector("[data-task-editor]:not([hidden])", timeout=10000)
            en_page.locator('[data-task-field="taskType"]').select_option("upload")
            en_page.wait_for_selector('[data-cond-group="upload"]:not([hidden])', timeout=8000)
            metric_labels = en_page.locator('[data-cond="metric"] option').all_text_contents()
            check(
                "F3 英文上传条件下拉已翻译",
                metric_labels == ["Upload file count", "Total upload size (MB)"],
                str(metric_labels),
            )
            en_page.locator('[data-task-field="taskType"]').select_option("share")
            en_page.wait_for_selector('[data-cond-group="share"]:not([hidden])', timeout=8000)
            share_labels = en_page.locator('[data-cond-group="share"] [data-cond="action"] option').all_text_contents()
            check(
                "F3 英文分享条件下拉已翻译",
                share_labels == ["Create share", "Save others' shares"],
                str(share_labels),
            )
            en_page.locator("[data-task-cancel]").click()
            en_page.wait_for_function(
                "() => !document.querySelector('[data-task-editor]:not([hidden])')", timeout=8000
            )
            en_page.locator("#notice-btn").click()
            en_page.wait_for_selector(".notice-body", timeout=15000)
            en_page.wait_for_selector(".notice-tile", timeout=10000)
            notice_text = en_page.locator(".notice-body").inner_text()
            check(
                "F3 英文待办磁贴已翻译",
                "Task submissions to review" in notice_text and "Quota requests to review" in notice_text,
                notice_text[:120],
            )
            ctx_en.close()

            print("\n[H] 控制台")
            real = [
                e
                for e in user_errors + admin_errors + mobile_errors + admin_mobile_errors
                + f7_errors + viewer_errors + quota_errors + en_errors
                if "favicon" not in e.lower()
            ]
            check("无 JS 异常", not real, str(real[:3]))

            ctx_u.close()
            ctx_a.close()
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
