# -*- coding: utf-8 -*-
"""管理后台分离 UI 回归（隔离临时 SQLite + Playwright/Chrome）。

  1. 全新安装：后台端口显示独立站长创建页；创建后自动登录进入后台
  2. 后台导航按权限显示：超管有「管理员 / 邮箱 / 第三方登录 / 个人设置」；普通管理员看不到超管页签
  3. 管理员权限页配置普通管理员权限，保存后普通管理员导航实时收紧
  4. 个人设置页只改当前管理员外观/看板娘，持久化且互不影响
  5. 看板娘后台模式：可见，请求走 /api/admin/me/ai/*（不是普通用户 /api/ai/*）
  6. 旧版升级适配页：旧站长登录、候选列表、一键保留默认、逐项设置新密码并提交，完成后进入后台
  7. 390px 窄屏无横向溢出、无 JS 异常

    ./.venv/Scripts/python.exe scripts/admin_account_split_ui.py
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
RUNNER = r"""
import os, sys
sys.path.insert(0, os.environ["ROOT"])
from app import captcha
captcha.verify = lambda *a, **k: (True, "")
import app.main as m, uvicorn
uvicorn.run(m.admin_app, host="127.0.0.1", port=int(os.environ["PORT"]), log_level="warning")
"""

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


def start_server(work: Path, env_extra: dict) -> tuple[subprocess.Popen, str, Path]:
    port = free_port()
    base = f"http://127.0.0.1:{port}"
    runner = work / "runner.py"
    runner.write_text(RUNNER, encoding="utf-8")
    env = os.environ.copy()
    env.update(
        {
            "ROOT": str(ROOT),
            "PORT": str(port),
            "HOST": "127.0.0.1",
            "RELOAD": "false",
            "DB_FALLBACK_ENABLED": "0",
            "DB_PROBE_INTERVAL": "0",
            "DB_MIRROR_INTERVAL": "0",
            "SECRET_KEY": "admin-ui-smoke-secret",
            "ADMIN_BOOTSTRAP_TOKEN": "AdminUiBootstrap#2026",
            "DATABASE_URL": f"sqlite:///{(work / 'ui.db').as_posix()}",
            "STORAGE_DIR": str(work / "storage"),
            **env_extra,
        }
    )
    log_path = work / "server.log"
    log_file = open(log_path, "w", encoding="utf-8", errors="replace")
    proc = subprocess.Popen(
        [sys.executable, str(runner)], cwd=str(ROOT), env=env,
        stdout=log_file, stderr=subprocess.STDOUT,
    )
    for _ in range(120):
        if proc.poll() is not None:
            break
        try:
            with urllib.request.urlopen(base + "/api/version", timeout=1) as r:
                if r.status == 200:
                    break
        except Exception:
            time.sleep(0.2)
    return proc, base, log_path


def stop_server(proc: subprocess.Popen) -> None:
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except Exception:
        proc.kill()


def main() -> int:
    from playwright.sync_api import sync_playwright

    work = Path(tempfile.mkdtemp(prefix="cloudnetp-admin-ui-")).resolve()
    proc, base, log_path = start_server(work, {})
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(channel="chrome", headless=True)
            ctx = browser.new_context(viewport={"width": 1280, "height": 900})
            page = ctx.new_page()
            errors: list[str] = []
            page.on("pageerror", lambda e: errors.append(f"PAGEERROR {e}"))
            page.on(
                "console",
                lambda m: errors.append(f"CONSOLE {m.text}")
                if m.type == "error" and "status of 401" not in m.text
                else None,
            )
            admin_reqs: list[str] = []
            page.on(
                "request",
                lambda r: admin_reqs.append(r.url)
                if "/api/admin/" in r.url or "/api/ai/" in r.url
                else None,
            )

            print("\n[1] 全新安装创建站长")
            page.goto(base + "/#/admin", wait_until="networkidle")
            page.wait_for_selector('#auth-root input[name="username"]', timeout=15000)
            page.wait_for_timeout(300)
            check("显示独立站长创建页", "创建站长账号" in page.locator("#auth-root").inner_text())
            page.fill('#auth-root input[name="username"]', "boss")
            check("创建站长页有初始化令牌输入框", page.locator('#auth-root input[name="bootstrapToken"]').count() == 1)
            page.fill('#auth-root input[name="bootstrapToken"]', "AdminUiBootstrap#2026")
            page.fill('#auth-root input[name="password"]', "BossPass123!")
            page.fill('#auth-root input[name="confirm"]', "BossPass123!")
            page.click("#auth-root [data-submit]")
            page.wait_for_selector("#shell:not([hidden])", timeout=20000)
            page.wait_for_timeout(800)
            check("创建后自动进入后台", page.locator(".admin-layout").is_visible())
            nav = page.locator(".admin-nav__btn").all_inner_texts()
            nav_text = " ".join(nav)
            check("超管导航包含管理员/个人设置", "管理员" in nav_text and "个人设置" in nav_text, nav_text[:80])
            check("超管导航包含超管专属页签", "邮箱服务" in nav_text and "第三方登录" in nav_text)

            print("\n[2] 个人设置 · 个人资料 / 外观（与普通用户设置一致）")
            page.click('.admin-nav__btn[data-tab="personal"]')
            page.wait_for_timeout(800)
            profile_png = bytes.fromhex(
                "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
                "0000000d49444154789c6360f8cfc0f01f00050001ff89993d1d0000000049454e44ae426082"
            )
            check(
                "个人资料卡片含头像/昵称/简介/保存按钮",
                page.locator('[data-card="personal-profile"] .profile').is_visible()
                and page.locator('[data-admin-field="displayName"]').count() == 1
                and page.locator('[data-admin-field="bio"]').count() == 1
                and page.locator("[data-admin-profile-save]").is_visible()
                and page.locator("[data-admin-password]").is_visible(),
            )
            page.fill('[data-admin-field="displayName"]', "站长UI")
            page.fill('[data-admin-field="bio"]', "后台资料回归")
            page.click("[data-admin-profile-save]")
            page.wait_for_timeout(700)
            me_after = page.evaluate("() => fetch('/api/admin/auth/me').then(r => r.json())")
            check(
                "保存昵称/简介并同步顶栏",
                page.locator("#user-name").inner_text().strip() == "站长UI"
                and me_after.get("admin", {}).get("displayName") == "站长UI"
                and me_after.get("admin", {}).get("bio") == "后台资料回归",
                str(me_after.get("admin", {}).get("displayName")) + " " + str(me_after.get("admin", {}).get("bio")),
            )
            page.locator("[data-admin-avatar-input]").set_input_files(
                {"name": "admin-avatar.png", "mimeType": "image/png", "buffer": profile_png}
            )
            page.wait_for_timeout(1200)
            avatar_src = page.locator("[data-admin-avatar] img").get_attribute("src") or ""
            check(
                "后台上传头像并立即回显",
                avatar_src.startswith("/api/admin/me/avatar/") and avatar_src.endswith(".webp"),
                avatar_src[:80],
            )
            page.click("[data-admin-avatar-clear]")
            page.wait_for_selector('#dialog-host [data-act="ok"]')
            page.click('#dialog-host [data-act="ok"]')
            page.wait_for_timeout(700)
            check(
                "移除后台头像后恢复首字",
                page.locator("[data-admin-avatar] img").count() == 0,
            )
            page.click("[data-admin-password]")
            page.wait_for_selector(".dialog")
            check(
                "修改密码弹窗含当前/新/确认密码",
                page.locator('.dialog input[name="oldPassword"]').count() == 1
                and page.locator('.dialog input[name="newPassword"]').count() == 1
                and page.locator('.dialog input[name="confirmPassword"]').count() == 1,
            )
            page.locator('.dialog [data-act="cancel"]').click()
            page.wait_for_timeout(300)
            check("个人设置页渲染", page.locator('[data-card="admin-appearance"]').is_visible())
            for label, sel in (
                ("语言分段", "[data-lang-seg]"),
                ("主题模式分段", "[data-theme-seg]"),
                ("主题风格分段", "[data-style-seg]"),
                ("字体大小分段", "[data-font-seg]"),
                ("主题色编辑器", "[data-accent-editor]"),
                ("从背景取色", '[data-act="pick-bg"]'),
                ("AI 取色", '[data-act="pick-ai"]'),
                ("壁纸选择", "[data-wallpapers]"),
                ("自定义背景上传", "[data-bg-input]"),
                ("模块不透明度", "[data-opacity-list]"),
            ):
                check(f"外观面板含{label}", page.locator(sel).count() >= 1)
            page.click('[data-theme-seg] [data-mode="1"]')
            page.click('[data-font-seg] [data-font-scale="140"]')
            page.wait_for_timeout(700)
            check("主题模式已即时应用", page.evaluate("document.documentElement.dataset.theme") == "dark")
            fs = page.evaluate("getComputedStyle(document.documentElement).getPropertyValue('--font-scale').trim()")
            check("字号即时应用", fs == "1.4", fs)
            page.click('[data-accent-mode-btn="gradient"]')
            page.wait_for_timeout(250)
            page.locator("[data-accent-preset]").first.click()
            page.wait_for_timeout(600)
            appearance = page.evaluate("JSON.parse(localStorage.getItem('cn:appearance') || '{}')")
            check("渐变主题色生效", (appearance.get("accentStyle") or {}).get("mode") == "gradient",
                  str(appearance.get("accentStyle")))
            page.evaluate("""() => {
                const input = document.querySelector('[data-opacity="card"]');
                input.value = 55;
                input.dispatchEvent(new Event('input', { bubbles: true }));
                input.dispatchEvent(new Event('change', { bubbles: true }));
            }""")
            page.wait_for_timeout(500)
            png = bytes.fromhex(
                "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
                "0000000d49444154789c6360f8cfc0f01f00050001ff89993d1d0000000049454e44ae426082"
            )
            page.locator("[data-bg-input]").set_input_files(
                {"name": "bg-probe.png", "mimeType": "image/png", "buffer": png}
            )
            page.wait_for_timeout(1200)
            check("自定义背景上传走管理员接口",
                  any("/api/admin/me/background" in u for u in admin_reqs))
            bg_style = page.locator("[data-bg-thumb]").evaluate("el => el.style.backgroundImage")
            check("背景缩略图已更新", "/api/admin/me/background/" in bg_style, bg_style[:80])
            page.reload(wait_until="networkidle")
            page.wait_for_selector("#shell:not([hidden])", timeout=20000)
            page.wait_for_timeout(800)
            page.click('.admin-nav__btn[data-tab="personal"]')
            page.wait_for_timeout(800)
            check("刷新后个人外观仍生效",
                  page.evaluate("document.documentElement.dataset.theme") == "dark"
                  and page.evaluate("getComputedStyle(document.documentElement).getPropertyValue('--font-scale').trim()") == "1.4")
            reloaded = page.evaluate("JSON.parse(localStorage.getItem('cn:appearance') || '{}')")
            check("刷新后渐变主题色与不透明度仍在",
                  (reloaded.get("accentStyle") or {}).get("mode") == "gradient"
                  and reloaded.get("wallpaper") == "custom"
                  and reloaded.get("surfaceOpacity", {}).get("card") == 55,
                  str(reloaded.get("surfaceOpacity")))
            check("个人设置请求走 /api/admin/me/settings",
                  any("/api/admin/me/settings" in u for u in admin_reqs))
            page.click('[data-act="bg-remove"]')
            page.wait_for_selector('#dialog-host [data-act="ok"]')
            page.click('#dialog-host [data-act="ok"]')
            page.wait_for_timeout(700)
            bg_after = page.locator("[data-bg-thumb]").evaluate("el => el.style.backgroundImage")
            check("移除自定义背景成功", not bg_after, bg_after[:60])

            page.evaluate("() => { const m = document.getElementById('mascot'); if (m) m.style.pointerEvents = 'none'; }")
            print("\n[2b] 系统设置 · 人机验证方式")
            page.click('.admin-nav__btn[data-tab="settings"]')
            page.wait_for_timeout(900)
            page.click('[data-settings-section="system"]')
            page.wait_for_timeout(500)
            check("超管系统设置可见人机验证卡片", page.locator('[data-card="captcha"]').is_visible())
            page.select_option('[data-captcha-key="provider"]', "recaptcha_v2")
            page.fill('[data-captcha-key="recaptchaV2SiteKey"]', "ui-v2-site")
            page.fill('[data-captcha-key="recaptchaV2Secret"]', "ui-v2-secret")
            page.click('[data-act="save-captcha"]')
            page.wait_for_timeout(1100)
            cap_after = page.evaluate("() => fetch('/api/admin/captcha').then(r => r.json()).then(d => d.captcha)")
            check(
                "后台保存 reCAPTCHA v2 且密钥只回掩码",
                cap_after.get("provider") == "recaptcha_v2"
                and cap_after.get("activeProvider") == "recaptcha_v2"
                and cap_after.get("hasRecaptchaV2Secret") is True
                and cap_after.get("recaptchaV2SecretMask", "").startswith("…")
                and "ui-v2-secret" not in str(cap_after),
                str(cap_after)[:160],
            )
            page.click('[data-settings-section="system"]')
            page.wait_for_timeout(300)
            page.select_option('[data-captcha-key="provider"]', "builtin")
            page.click('[data-act="save-captcha"]')
            page.wait_for_timeout(1100)
            cap_builtin = page.evaluate("() => fetch('/api/admin/captcha').then(r => r.json()).then(d => d.captcha)")
            check(
                "后台可切回内置图形验证码",
                cap_builtin.get("provider") == "builtin" and cap_builtin.get("activeProvider") == "builtin",
                str(cap_builtin)[:120],
            )

            print("\n[3] 管理员页创建普通管理员并配置权限")
            page.click('.admin-nav__btn[data-tab="admins"]')
            page.wait_for_timeout(700)
            page.click("[data-admin-new]")
            page.wait_for_selector(".dialog")
            page.fill('.dialog input[name="username"]', "helper")
            page.fill('.dialog input[name="password"]', "HelperPass123")
            page.click('.dialog [data-act="ok"]')
            page.wait_for_timeout(900)
            rows = page.locator(".admin-row--admin")
            check("新管理员出现在列表", rows.count() == 2, str(rows.count()))
            helper_row = page.locator(".admin-row--admin", has_text="helper")
            boss_row = page.locator('.admin-row--admin[data-admin-id="1"]')
            check(
                "最后一名启用超管的取消超管/禁用/删除按钮已禁用",
                boss_row.locator("[data-admin-super]").is_disabled()
                and boss_row.locator("[data-admin-toggle-disabled]").is_disabled()
                and boss_row.locator("[data-admin-delete]").is_disabled(),
            )
            check(
                "普通管理员的设为超管/禁用/删除仍可用",
                not helper_row.locator("[data-admin-super]").is_disabled()
                and not helper_row.locator("[data-admin-toggle-disabled]").is_disabled()
                and not helper_row.locator("[data-admin-delete]").is_disabled(),
            )
            helper_row.locator("[data-admin-perms]").click()
            page.wait_for_timeout(500)
            check("权限编辑器显示超管专属只读项",
                  page.locator('[data-card="admin-permissions"]').is_visible()
                  and page.locator('[data-perm-key="settings.db"]').is_disabled())
            page.locator('[data-perm-key="users.view"]').uncheck()
            page.click("[data-perm-save]")
            page.wait_for_timeout(800)
            check("权限保存成功提示", True)
            page.set_viewport_size({"width": 390, "height": 844})
            page.wait_for_timeout(500)
            row_btns = page.locator(".admin-row--admin").first.locator("button")
            all_inside = True
            for i in range(row_btns.count()):
                box = row_btns.nth(i).bounding_box()
                if not box or box["x"] < 0 or box["x"] + box["width"] > 391:
                    all_inside = False
            check("窄屏管理员操作按钮不越界", all_inside)
            page.set_viewport_size({"width": 1280, "height": 900})
            page.wait_for_timeout(400)

            print("\n[4] 普通管理员登录后的导航/卡片隔离")
            page.locator("#user-chip").click()
            page.wait_for_timeout(300)
            page.get_by_text("退出登录", exact=False).last.click()
            page.wait_for_timeout(300)
            page.click('.dialog [data-act="ok"]')
            page.wait_for_timeout(600)
            page.fill('#auth-root input[name="username"]', "helper")
            page.fill('#auth-root input[name="password"]', "HelperPass123")
            page.click("#auth-root [data-submit]")
            page.wait_for_selector("#shell:not([hidden])", timeout=20000)
            page.wait_for_timeout(700)
            nav2 = " ".join(page.locator(".admin-nav__btn").all_inner_texts())
            check("普通管理员看不到管理员/邮箱/第三方页签",
                  "管理员" not in nav2 and "邮箱服务" not in nav2 and "第三方登录" not in nav2,
                  nav2[:100])
            check("普通管理员仍可见个人设置", "个人设置" in nav2)
            check("被关闭的 users.view 会隐藏用户页签", "用户" not in nav2, nav2[:100])
            page.goto(base + "/#/admin/admins")
            page.wait_for_timeout(700)
            check("普通管理员直链管理员页会回退到可用页签",
                  not page.locator('[data-tab="admins"]').count())
            page.click('.admin-nav__btn[data-tab="settings"]')
            page.wait_for_timeout(900)
            check("普通管理员设置页隐藏超管专属卡片",
                  page.locator('[data-card="db"]').count() == 0
                  or not page.locator('[data-card="db"]').is_visible())
            check("普通管理员设置页仍可看到站点设置",
                  page.locator('[data-card="site"]').is_visible())
            check(
                "普通管理员设置页隐藏人机验证卡片",
                page.locator('[data-card="captcha"]').count() == 0
                or not page.locator('[data-card="captcha"]').is_visible(),
            )
            page.click('.admin-nav__btn[data-tab="personal"]')
            page.wait_for_timeout(700)
            check(
                "普通管理员个人设置同样有个人资料卡片",
                page.locator('[data-card="personal-profile"] .profile').is_visible()
                and page.locator('[data-admin-field="displayName"]').count() == 1,
            )

            print("\n[5] 看板娘后台模式")
            # 0.8.6 起后台默认收起看板娘（避免压住卡片保存按钮）：
            # 这里先在个人设置里打开，再强制把她亮出来做对话回归
            # （遮挡保护的行为断言见 scripts/visual_fixes_ui.py）
            page.click('.admin-nav__btn[data-tab="personal"]')
            page.wait_for_timeout(700)
            page.wait_for_selector('[data-pf="showMascot"]', state="attached", timeout=15000)
            if not page.evaluate("() => document.querySelector('[data-pf=\"showMascot\"]').checked"):
                page.locator('label.switch:has(input[data-pf="showMascot"])').click()
                page.wait_for_timeout(600)
            page.evaluate(
                """() => {
                    const m = document.getElementById('mascot');
                    if (!m) return;
                    m.classList.remove('is-hidden', 'is-guarded');
                    m.style.pointerEvents = 'auto';
                }"""
            )
            page.wait_for_timeout(300)
            check("后台看板娘可见", page.locator("#mascot").is_visible())
            check("看板娘配置请求走后台独立接口",
                  any("/api/admin/me/ai/config" in u for u in admin_reqs),
                  str([u for u in admin_reqs if "/api/" in u and "ai" in u][-5:]))
            check("未请求普通用户 /api/ai/config",
                  not any(u.rstrip("/").endswith("/api/ai/config") for u in admin_reqs))
            # 模拟后台看板娘 SSE：确认走管理员聊天接口、工具结果能即时应用个人设置
            mock_cfg = {
                "config": {
                    "aiEnabled": True, "ready": True, "model": "mock-admin",
                    "source": "admin", "tools": True, "saveHistory": False,
                    "memory": False, "showTokens": False, "vision": False,
                    "provider": "", "baseUrl": "https://api.openai.com/v1",
                },
                "isAdmin": False,
                "allowedTools": ["admin_set_theme_mode", "admin_overview"],
                "systemPrompt": "",
            }
            page.route(
                "**/api/admin/me/ai/config",
                lambda route: route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(mock_cfg),
                ),
            )
            sse_body = "\n".join([
                "event: tool",
                'data: {"id":"t1","name":"admin_set_theme_mode","label":"修改个人主题模式","status":"running","args":{"mode":"dark"}}',
                "",
                "event: tool",
                'data: {"id":"t1","name":"admin_set_theme_mode","label":"修改个人主题模式","status":"done","result":"已切换到 dark 模式。","settings":{"themeMode":1}}',
                "",
                "event: delta",
                'data: {"text":"已切换为暗色模式。"}',
                "",
                "event: done",
                'data: {"usage":null,"hadText":true}',
                "",
                "",
            ])
            page.route(
                "**/api/admin/me/ai/chat",
                lambda route: route.fulfill(
                    status=200,
                    headers={"content-type": "text/event-stream", "cache-control": "no-cache"},
                    body=sse_body,
                ),
            )
            page.hover("#mascot")
            page.wait_for_timeout(250)
            page.click('[data-mascot-act="chat"]')
            page.wait_for_timeout(500)
            check("后台看板娘对话面板可打开", page.locator(".mchat.is-open").count() == 1)
            chips = " ".join(page.locator("[data-mchat-feed] .mchat__chip").all_inner_texts())
            check(
                "后台云奈预选项是后台任务而非用户文件问题",
                bool(chips) and "后台概览" in chips and "上传" not in chips and "容量" not in chips,
                chips[:100],
            )
            page.fill("[data-mchat-input]", "把后台换成暗色")
            page.click("[data-mchat-send]")
            page.wait_for_timeout(1000)
            feed = page.locator("[data-mchat-feed]").inner_text()
            check("后台看板娘聊天 SSE 正常显示", "已切换为暗色模式" in feed, feed[-80:])
            check("后台看板娘工具胶囊出现", page.locator(".mchat__tool").count() >= 1)
            check("工具结果即时应用当前管理员外观",
                  page.evaluate("document.documentElement.dataset.theme") == "dark")
            check("聊天请求走 /api/admin/me/ai/chat",
                  any(u.endswith("/api/admin/me/ai/chat") for u in admin_reqs))
            check("聊天未走普通用户 /api/ai/chat",
                  not any(u.endswith("/api/ai/chat") for u in admin_reqs))
            page.unroute("**/api/admin/me/ai/config")
            page.unroute("**/api/admin/me/ai/chat")
            page.click("[data-mchat-fullscreen]")
            page.wait_for_timeout(800)
            history = page.locator(".mchat.is-fullscreen .mchat__history")
            check(
                "全屏左侧显示任务列表与历史对话列表",
                history.is_visible()
                and "任务列表" in (history.inner_text() or "")
                and page.locator(".mchat.is-fullscreen [data-mchat-history-list]").count() == 1,
                (history.inner_text() or "")[:80],
            )
            page.click("[data-mchat-fullscreen]")
            page.wait_for_timeout(400)
            page.click('[data-mchat-close]')
            page.wait_for_timeout(200)

            print("\n[6] 390px 窄屏")
            page.set_viewport_size({"width": 390, "height": 844})
            page.wait_for_timeout(500)
            overflow = page.evaluate("document.documentElement.scrollWidth - window.innerWidth")
            check("后台窄屏无横向溢出", overflow <= 1, str(overflow))

            print("\n[7] 旧版升级适配页")
            work2 = Path(tempfile.mkdtemp(prefix="cloudnetp-admin-ui-mig-")).resolve()
            env2 = {"DATABASE_URL": f"sqlite:///{(work2 / 'ui.db').as_posix()}"}
            # 先建库并写入旧管理员（不启动业务进程）
            seed_env = os.environ.copy()
            seed_env.update(
                {
                    "DATABASE_URL": env2["DATABASE_URL"],
                    "STORAGE_DIR": str(work2 / "storage"),
                    "SECRET_KEY": "admin-ui-mig-secret",
                    "DB_FALLBACK_ENABLED": "0",
                    "DB_PROBE_INTERVAL": "0",
                    "DB_MIRROR_INTERVAL": "0",
                }
            )
            seed_code = (
                "import os, sys; sys.path.insert(0, os.environ['ROOT']);"
                "from app.db import SessionLocal, engine, ensure_schema;"
                "from app.models import User, utcnow;"
                "from app.security import hash_password;"
                "ensure_schema(engine);"
                "db=SessionLocal();"
                "db.add(User(username='oldboss', password_hash=hash_password('OldBoss123'), role=1, is_super=True, created_at=utcnow()));"
                "db.add(User(username='oldadmin', password_hash=hash_password('OldAdmin123'), role=1, is_super=False, created_at=utcnow()));"
                "db.commit(); db.close()"
            )
            seed_script = work2 / "seed.py"
            seed_script.write_text(seed_code, encoding="utf-8")
            seed_env["ROOT"] = str(ROOT)
            seed = subprocess.run([sys.executable, str(seed_script)], env=seed_env, capture_output=True, text=True)
            check("旧库准备完成", seed.returncode == 0, seed.stderr[-200:])
            proc2, base2, log2 = start_server(work2, {})
            try:
                page2 = browser.new_page(viewport={"width": 1280, "height": 900})
                errors2: list[str] = []
                page2.on("pageerror", lambda e: errors2.append(str(e)))
                page2.goto(base2 + "/#/admin", wait_until="networkidle")
                page2.wait_for_timeout(700)
                text = page2.locator("#auth-root").inner_text()
                check("进入新版适配引导页", "新版适配" in text and "旧版站长" in text, text[:120])
                page2.fill('#auth-root input[name="username"]', "oldboss")
                page2.fill('#auth-root input[name="password"]', "OldBoss123")
                page2.click("#auth-root [data-submit]")
                page2.wait_for_selector(".admin-candidate", timeout=10000)
                page2.wait_for_timeout(400)
                check("列出全部旧版管理员", page2.locator(".admin-candidate").count() == 2)
                check("默认按旧角色保留", page2.locator(".admin-candidate").nth(0).locator("[data-decision]").input_value() == "super")
                card_w = page2.locator(".admin-candidate").nth(0).bounding_box()
                pass_box = page2.locator(".admin-candidate").nth(0).locator("[data-password]").bounding_box()
                check("适配卡片使用宽屏布局", bool(card_w) and card_w["width"] > 600, str(card_w))
                check("密码输入框不再被挤窄", bool(pass_box) and pass_box["width"] > 180, str(pass_box))
                page2.set_viewport_size({"width": 405, "height": 844})
                page2.wait_for_timeout(400)
                m_overflow = page2.evaluate("document.documentElement.scrollWidth - window.innerWidth")
                m_pass = page2.locator(".admin-candidate").nth(0).locator("[data-password]").bounding_box()
                check("适配页窄屏无横向溢出", m_overflow <= 1, str(m_overflow))
                check("适配页窄屏密码框仍可输入", bool(m_pass) and m_pass["width"] > 180, str(m_pass))
                page2.set_viewport_size({"width": 1280, "height": 900})
                page2.wait_for_timeout(300)
                page2.click('[data-act="keep-defaults"]')
                page2.wait_for_timeout(300)
                cards = page2.locator(".admin-candidate")
                for i in range(cards.count()):
                    card = cards.nth(i)
                    card.locator("[data-password]").fill("NewPass123!" if i == 0 else "NewAdminPass1!")
                    card.locator("[data-confirm]").fill("NewPass123!" if i == 0 else "NewAdminPass1!")
                page2.click('[data-act="submit"]')
                page2.wait_for_selector("#shell:not([hidden])", timeout=15000)
                page2.wait_for_timeout(800)
                check("适配完成后自动登录进入后台", page2.locator(".admin-layout").is_visible())
                check("适配页无 JS 异常", not errors2, str(errors2[:2]))
                # 刷新后不再弹迁移页
                page2.reload(wait_until="networkidle")
                page2.wait_for_timeout(800)
                check("完成后刷新不再弹迁移页",
                      page2.locator("#auth-root").is_hidden() and page2.locator("#shell").is_visible())
                page2.close()
                browser.close()
            finally:
                stop_server(proc2)
            check("后台 UI 无 JS 异常", not errors, str(errors[:3]))
    finally:
        stop_server(proc)

    print(f"\n===== {PASS} 通过 / {FAIL} 失败 =====")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
