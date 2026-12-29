# -*- coding: utf-8 -*-
"""0.8.7 前端修复回归（隔离临时实例 + 浏览器）。

覆盖：
  A. 任务中心：看板娘压住「去分享」时自动收起，按钮可点
  B. PWA 预缓存不再漏掉新增模块；入口 HTML meta version 同步
  C. 后台扩容申请列表：慢的旧筛选回包不能覆盖新筛选结果
  D. 任务页反复进出时 meta:change 监听不叠加，且仍驱动「申请扩容」入口显隐

    ./.venv/Scripts/python.exe scripts/audit_fix_087_ui.py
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
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="cloudnetp-audit087ui-")).resolve()
os.environ.update(
    DATABASE_URL=f"sqlite:///{(TMP / 'ui.db').as_posix()}",
    STORAGE_DIR=str(TMP / "storage"),
    DB_FALLBACK_ENABLED="0",
    DB_PROBE_INTERVAL="0",
    DB_MIRROR_INTERVAL="0",
    SECRET_KEY="audit087-ui-secret",
    MAIL_ENABLED="false",
    RELOAD="false",
)
sys.path.insert(0, str(ROOT))
urllib.request.install_opener(urllib.request.build_opener(urllib.request.ProxyHandler({})))

VENV_PY = ROOT / ".venv" / "Scripts" / "python.exe"
CHROME = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
GB = 1024**3
PW = "Audit087#Ui"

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
    for _ in range(120):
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


def api(base: str, method: str, path: str, cookie: str = "", payload=None):
    data = None if payload is None else json.dumps(payload, ensure_ascii=False).encode()
    req = urllib.request.Request(base + path, data=data, method=method)
    if cookie:
        req.add_header("Cookie", cookie)
    if payload is not None:
        req.add_header("Content-Type", "application/json")
    req.add_header("Origin", base)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return resp.status, json.loads(resp.read().decode() or "{}")
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read().decode() or "{}")
        except Exception:
            return exc.code, {}


def main() -> int:
    from app.config import settings
    from app.db import SessionLocal, engine, ensure_schema
    from app.models import AdminAccount, QuotaRequest, Task, User, UserSetting, utcnow
    from app.security import create_token, hash_password

    ensure_schema(engine)
    with SessionLocal() as db:
        boss = User(
            username="audit087_boss",
            display_name="站长",
            password_hash=hash_password(PW),
            role=1,
            is_super=True,
            quota_bytes=20 * GB,
            token_version=1,
            created_at=utcnow(),
        )
        user = User(
            username="audit087_user",
            display_name="普通用户",
            password_hash=hash_password(PW),
            quota_bytes=5 * GB,
            used_bytes=GB,
            token_version=1,
            created_at=utcnow(),
        )
        db.add_all([boss, user])
        db.flush()
        db.add(UserSetting(user_id=user.id, theme_mode=1, wallpaper="black", show_mascot=True))
        db.add(UserSetting(user_id=boss.id))
        db.add(
            AdminAccount(
                username="audit087_admin",
                display_name="超级管理员",
                password_hash=hash_password(PW),
                is_super=True,
                legacy_user_id=boss.id,
                token_version=1,
                created_at=utcnow(),
                updated_at=utcnow(),
            )
        )
        db.add_all(
            [
                Task(
                    title="分享 1 次",
                    description="创建一次分享即可领取空间",
                    task_type="share",
                    condition={"action": "create", "target": 1},
                    reward_bytes=GB,
                    reward_expire_days=0,
                    repeat_type="once",
                    enabled=True,
                    sort_order=1,
                    created_by=1,
                    created_at=utcnow(),
                    updated_at=utcnow(),
                ),
                Task(
                    title="每日签到",
                    description="每天签到一次",
                    task_type="checkin",
                    condition={},
                    reward_bytes=512 * 1024**2,
                    reward_expire_days=7,
                    repeat_type="daily",
                    enabled=True,
                    sort_order=2,
                    created_by=1,
                    created_at=utcnow(),
                    updated_at=utcnow(),
                ),
            ]
        )
        for index in range(3):
            db.add(
                QuotaRequest(
                    user_id=user.id,
                    requested_bytes=2 * GB,
                    reason=f"备份资料 {index + 1}",
                    status="approved" if index < 2 else "pending",
                    created_at=utcnow(),
                )
            )
        db.commit()
        boss_token = create_token(boss.id, 1)
        user_token = create_token(user.id, 1)
        boss_cookie = f"{settings.COOKIE_NAME}={boss_token}"
        user_cookie = f"{settings.COOKIE_NAME}={user_token}"

    port = free_port()
    base = f"http://127.0.0.1:{port}"
    env = dict(os.environ, PORT=str(port), ADMIN_PORT=str(port), RELOAD="false", PYTHONUTF8="1")
    log_path = TMP / "server.log"
    log_fh = log_path.open("w", encoding="utf-8", errors="replace")
    proc = subprocess.Popen(
        [sys.executable, "run.py"],
        cwd=str(ROOT),
        env=env,
        stdout=log_fh,
        stderr=subprocess.STDOUT,
    )

    try:
        if not wait_up(base, proc, log_path):
            raise SystemExit("服务没起来")

        print("\n[B] PWA 预缓存 / 版本 meta")
        sw = (ROOT / "static" / "sw.js").read_text(encoding="utf-8")
        match = re.search(r"const PRECACHE = \[(.*?)\];", sw, re.S)
        precache = set(re.findall(r'"([^"]+)"', match.group(1) if match else ""))
        all_js = {
            "/static/" + p.relative_to(ROOT / "static").as_posix()
            for p in (ROOT / "static" / "js").rglob("*.js")
        }
        missing_js = sorted(all_js - precache)
        check("B1 Service Worker 预缓存不漏 JS 模块", not missing_js, str(missing_js[:8]))
        versions = []
        for name in ("index.html", "share.html", "quick.html", "profile.html"):
            text = (ROOT / "static" / name).read_text(encoding="utf-8")
            versions.append((name, re.search(r'name="version" content="([^"]+)"', text).group(1)))
        current_version = settings.VERSION
        check(
            f"B2 入口页 meta version 同步 {current_version}",
            all(value == current_version for _, value in versions),
            str(versions),
        )

        from playwright.sync_api import sync_playwright

        with sync_playwright() as p:
            try:
                browser = p.chromium.launch(channel="chrome", headless=True)
            except Exception:
                browser = p.chromium.launch(executable_path=CHROME, headless=True)

            print("\n[A] 任务页看板娘遮挡")
            ctx_a = browser.new_context(viewport={"width": 1440, "height": 900}, device_scale_factor=1)
            ctx_a.add_cookies([{"name": settings.COOKIE_NAME, "value": user_token, "url": base}])
            page_a = ctx_a.new_page()
            errors_a: list[str] = []
            page_a.on("pageerror", lambda exc: errors_a.append(str(exc)))
            page_a.goto(base + "/#/tasks", wait_until="domcontentloaded")
            page_a.wait_for_selector(".tasks-page", timeout=20000)
            # 先把看板娘挪到“去分享”按钮上，模拟用户拖动后的真实遮挡场景；
            # 这样测试不依赖内容高度恰好落到右下角。
            page_a.wait_for_selector(".task-progress__row .btn", timeout=10000)
            page_a.evaluate(
                """() => {
                  const m = document.getElementById('mascot');
                  const btn = document.querySelector('.task-progress__row .btn');
                  const mr = m.getBoundingClientRect();
                  const br = btn.getBoundingClientRect();
                  m.style.setProperty('--mascot-dx', `${br.right - mr.right + 8}px`);
                  m.style.setProperty('--mascot-dy', `${br.bottom - mr.bottom + 8}px`);
                  window.dispatchEvent(new CustomEvent('mascot:resize'));
                }"""
            )
            try:
                page_a.wait_for_function(
                    "() => document.getElementById('mascot')?.classList.contains('is-guarded')",
                    timeout=6000,
                )
                guarded = True
            except Exception:
                guarded = False
            check("A1 看板娘压住任务按钮时 is-guarded", guarded)
            top = page_a.evaluate(
                """() => {
                  const el = document.querySelector('.task-progress__row .btn, [data-task-act]');
                  if (!el) return { found: false };
                  el.scrollIntoView({ block: 'center' });
                  const r = el.getBoundingClientRect();
                  const x = r.left + r.width / 2, y = r.top + r.height / 2;
                  let topVisible = null;
                  for (const n of document.elementsFromPoint(x, y)) {
                    const cs = getComputedStyle(n);
                    if (Number(cs.opacity) < 0.15) continue;
                    topVisible = n;
                    break;
                  }
                  return { found: true, covered: !(topVisible === el || el.contains(topVisible)), top: String(topVisible?.className || topVisible?.tagName || '') };
                }"""
            )
            check("A2 任务按钮不再被看板娘压住", top.get("found") and not top.get("covered"), top)
            check("A3 任务页无 JS 报错", not errors_a, str(errors_a[:2]))
            page_a.screenshot(path=str(TMP / "mascot_guard_tasks.png"))
            ctx_a.close()

            print("\n[C] 后台扩容申请筛选竞态")
            ctx_c = browser.new_context(viewport={"width": 1440, "height": 900}, device_scale_factor=1)
            ctx_c.add_cookies([{"name": settings.COOKIE_NAME, "value": boss_token, "url": base}])
            page_c = ctx_c.new_page()
            errors_c: list[str] = []
            page_c.on("pageerror", lambda exc: errors_c.append(str(exc)))
            page_c.goto(base + "/#/admin/quota", wait_until="domcontentloaded")
            page_c.wait_for_selector('[data-filter="all"]', timeout=20000)
            page_c.wait_for_selector(".fb-item", timeout=20000)

            def slow_all(route):
                if "status=all" in route.request.url:
                    time.sleep(1.0)
                route.continue_()

            page_c.route("**/api/admin/quota-requests*", slow_all)
            page_c.locator('[data-filter="all"]').click()
            page_c.locator('[data-filter="approved"]').click()
            page_c.wait_for_timeout(1500)
            state = page_c.evaluate(
                """() => ({
                  active: document.querySelector('.admin-chip.is-active')?.dataset.filter,
                  count: document.querySelector('.admin-count')?.textContent.trim(),
                  items: document.querySelectorAll('.fb-item').length,
                })"""
            )
            check(
                "C1 慢的 all 回包不覆盖 approved 列表",
                state.get("active") == "approved" and state.get("count") == "2 条申请" and state.get("items") == 2,
                state,
            )
            check("C2 后台页无 JS 报错", not errors_c, str(errors_c[:2]))
            page_c.screenshot(path=str(TMP / "quota_filter_race.png"))
            ctx_c.close()

            print("\n[D] 任务页 meta:change 监听")
            ctx_d = browser.new_context(viewport={"width": 1440, "height": 900}, device_scale_factor=1)
            ctx_d.add_cookies([{"name": settings.COOKIE_NAME, "value": user_token, "url": base}])
            page_d = ctx_d.new_page()
            errors_d: list[str] = []
            page_d.on("pageerror", lambda exc: errors_d.append(str(exc)))
            # 统计 window 上还活着的 meta:change 监听（#view-root 常驻，按 root.isConnected 清理的旧写法永远不触发）
            page_d.add_init_script(
                """
                (() => {
                  const live = new Set();
                  const add = EventTarget.prototype.addEventListener;
                  const remove = EventTarget.prototype.removeEventListener;
                  EventTarget.prototype.addEventListener = function (type, fn, opts) {
                    if (this === window && type === "meta:change") {
                      live.add(fn);
                      if (opts && typeof opts === "object" && opts.signal) {
                        opts.signal.addEventListener("abort", () => live.delete(fn), { once: true });
                      }
                    }
                    return add.call(this, type, fn, opts);
                  };
                  EventTarget.prototype.removeEventListener = function (type, fn, opts) {
                    if (this === window && type === "meta:change") live.delete(fn);
                    return remove.call(this, type, fn, opts);
                  };
                  window.__metaLive = live;
                })();
                """
            )
            page_d.goto(base + "/#/tasks", wait_until="domcontentloaded")
            page_d.wait_for_selector(".tasks-page", timeout=20000)
            first_count = page_d.evaluate("window.__metaLive.size")
            counts = []
            for _ in range(5):
                page_d.evaluate("location.hash = '#/about'")
                page_d.wait_for_function("!document.querySelector('.tasks-page')", timeout=10000)
                page_d.evaluate("location.hash = '#/tasks'")
                page_d.wait_for_selector(".tasks-page", timeout=10000)
                counts.append(page_d.evaluate("window.__metaLive.size"))
            check(
                "D1 反复进出任务页 5 次，meta:change 监听不叠加",
                bool(counts) and all(count == first_count for count in counts),
                {"first": first_count, "visits": counts},
            )
            # 监听还得在干活：站点设置关掉扩容申请后，「申请扩容」入口跟着收起（同后台 refreshMeta 的写法）
            hidden = page_d.evaluate(
                """async () => {
                  const { store } = await import("/static/js/store.js");
                  const meta = { ...(store.get().meta || {}), quotaRequestEnabled: false };
                  store.set({ meta });
                  window.dispatchEvent(new CustomEvent("meta:change", { detail: { meta } }));
                  await new Promise((resolve) => requestAnimationFrame(() => resolve()));
                  return !document.querySelector("[data-quota-slot] .btn");
                }"""
            )
            check("D2 meta:change 仍然驱动「申请扩容」入口显隐", hidden)
            check("D3 任务页无 JS 报错", not errors_d, str(errors_d[:2]))
            ctx_d.close()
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
        if FAIL or os.environ.get("AUDIT087UI_KEEP") == "1":
            print("---- server log ----")
            print(log_path.read_text(encoding="utf-8", errors="replace")[-3000:])
        if os.environ.get("AUDIT087UI_KEEP") != "1":
            shutil.rmtree(TMP, ignore_errors=True)

    print(f"\n===== {PASS} 通过 / {FAIL} 失败 =====")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
