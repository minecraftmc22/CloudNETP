# -*- coding: utf-8 -*-
"""后台「修改用户资料 / 封禁头像与昵称」UI 回归。

  [A] 用户菜单里有「修改用户资料」，弹窗回显昵称 / 邮箱 / 简介
  [B] 保存后列表立即显示新昵称，接口也能读到
  [C] 封禁弹窗有「同时封禁头像 / 昵称」两个开关
  [D] 勾选后列表显示已封禁 + 头像/昵称已隐藏，昵称变成占位
  [E] 解封后原昵称与头像一起恢复
  [F] 控制台无 JS 异常

    ./.venv/Scripts/python.exe scripts/admin_profile_ui.py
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
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
urllib.request.install_opener(urllib.request.build_opener(urllib.request.ProxyHandler({})))

VENV_PY = ROOT / ".venv" / "Scripts" / "python.exe"
OUT = Path(tempfile.gettempdir()) / "cloudnetp_shots"
OUT.mkdir(exist_ok=True)
PASSWORD = "Test123456"
TARGET = "uitarget"
NEW_NAME = "UI新昵称"

passed = failed = 0


def check(label: str, ok: bool, extra: str = "") -> None:
    global passed, failed
    if ok:
        passed += 1
        print(f"  OK   {label} {extra}")
    else:
        failed += 1
        print(f"  FAIL {label} {extra}")


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def wait_up(base: str, proc: subprocess.Popen, log_path: Path) -> bool:
    for _ in range(100):
        if proc.poll() is not None:
            return False
        try:
            with urllib.request.urlopen(f"{base}/api/version", timeout=2) as resp:
                if resp.status == 200:
                    return True
        except Exception:
            pass
        time.sleep(0.4)
    print(log_path.read_text(encoding="utf-8", errors="replace")[-2000:])
    return False


def api(base: str, method: str, path: str, cookie: str):
    req = urllib.request.Request(base + path, method=method)
    req.add_header("Origin", base)
    req.add_header("Cookie", cookie)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read() or b"{}")


def main() -> int:
    from app.config import settings
    from app.security import create_token, hash_password

    tmp = Path(tempfile.mkdtemp(prefix="cloudnetp-adminprofile-")).resolve()
    db_path = tmp / "ui.db"
    src = ROOT / "dev.db"
    con = sqlite3.connect(f"file:{src.as_posix()}?mode=ro", uri=True)
    out = sqlite3.connect(str(db_path))
    try:
        con.backup(out)
    finally:
        con.close()
        out.close()

    con = sqlite3.connect(str(db_path))
    # dev.db 可能是旧结构：先让项目自己的补列逻辑把新列补齐，再做 SQL 造数
    subprocess.run(
        [str(VENV_PY), "-c", "from app.db import engine, ensure_schema; ensure_schema(engine)"],
        cwd=str(ROOT),
        env={
            **os.environ,
            "DATABASE_URL": f"sqlite:///{db_path.as_posix()}",
            "STORAGE_DIR": str(tmp / "storage"),
            "DB_FALLBACK_ENABLED": "0",
            "DB_PROBE_INTERVAL": "0",
            "DB_MIRROR_INTERVAL": "0",
        },
        check=True,
        capture_output=True,
        text=True,
    )
    con.execute("update users set banned = 0, role = 0, is_super = 0")
    admin_id, admin_ver = con.execute(
        "select id, token_version from users order by id limit 1"
    ).fetchone()
    hashed = hash_password(PASSWORD)
    con.execute(
        "update users set role = 1, is_super = 1, password_hash = ? where id = ?",
        (hashed, admin_id),
    )
    con.execute(
        "delete from users where username = ?", (TARGET,)
    )
    con.execute(
        "insert into users (username, password_hash, display_name, bio, avatar, email,"
        " email_verified, role, quota_bytes, used_bytes, banned, token_version, created_at)"
        " values (?, ?, ?, ?, ?, ?, 1, 0, ?, 0, 0, 1, datetime('now'))",
        (
            TARGET,
            hashed,
            "UI目标",
            "旧简介",
            "ui-avatar.webp",
            "ui-target@example.test",
            1024**3,
        ),
    )
    con.commit()
    target_id = con.execute("select id from users where username = ?", (TARGET,)).fetchone()[0]
    con.close()

    token = create_token(admin_id, admin_ver)
    cookie = f"{settings.COOKIE_NAME}={token}"
    port = free_port()
    base = f"http://127.0.0.1:{port}"
    env = {
        **os.environ,
        "DATABASE_URL": f"sqlite:///{db_path.as_posix()}",
        "STORAGE_DIR": str(tmp / "storage"),
        "HOST": "127.0.0.1",
        "PORT": str(port),
        "RELOAD": "false",
        "DB_PROBE_INTERVAL": "0",
        "DB_MIRROR_INTERVAL": "0",
        "DB_FALLBACK_ENABLED": "0",
        "SECRET_KEY": settings.SECRET_KEY,
    }
    log_path = tmp / "server.log"
    log_file = open(log_path, "w", encoding="utf-8", errors="replace")
    proc = subprocess.Popen(
        [str(VENV_PY), "run.py"], cwd=str(ROOT), env=env,
        stdout=log_file, stderr=subprocess.STDOUT,
    )

    from playwright.sync_api import sync_playwright

    try:
        if not wait_up(base, proc, log_path):
            raise SystemExit("服务没起来：" + str(log_path))

        with sync_playwright() as p:
            try:
                browser = p.chromium.launch(channel="chrome", headless=True)
            except Exception:
                browser = p.chromium.launch(
                    executable_path=r"C:\Program Files\Google\Chrome\Application\chrome.exe",
                    headless=True,
                )
            ctx = browser.new_context(viewport={"width": 1440, "height": 1000})
            ctx.add_cookies([{"name": "cloudnetp_session", "value": token, "url": base}])
            page = ctx.new_page()
            errors: list[str] = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            page.on(
                "console",
                lambda msg: errors.append(msg.text)
                if msg.type == "error" and "Failed to load resource" not in msg.text
                else None,
            )
            page.goto(base + "/#/admin", wait_until="domcontentloaded")
            page.wait_for_selector(".stat-grid", timeout=20000)
            page.click('[data-tab="users"]')
            page.wait_for_selector("[data-search]", timeout=10000)
            page.fill("[data-search]", TARGET)
            page.wait_for_timeout(800)
            row = page.locator(f'.admin-row[data-id="{target_id}"]')
            row.wait_for(timeout=10000)
            check("[A] 找到目标用户行", row.count() == 1, row.count())

            row.locator("[data-menu]").click()
            page.get_by_text("修改用户资料", exact=True).click()
            page.wait_for_selector('input[name="displayName"]', timeout=8000)
            check(
                "[A] 资料弹窗回显昵称",
                page.input_value('input[name="displayName"]') == "UI目标",
                page.input_value('input[name="displayName"]'),
            )
            check(
                "[A] 资料弹窗回显邮箱",
                page.input_value('input[name="email"]') == "ui-target@example.test",
                page.input_value('input[name="email"]'),
            )
            check(
                "[A] 超管能看到用户名字段",
                page.locator('input[name="username"]').count() == 1,
            )
            check(
                "[A] 资料弹窗有头像区与上传入口",
                page.locator("[data-ap-avatar-pick]").count() >= 1
                and page.locator("[data-ap-avatar-input]").count() == 1,
                str(page.locator("[data-ap-avatar-pick]").count()),
            )
            page.fill('input[name="displayName"]', NEW_NAME)
            page.fill('input[name="email"]', "ui-new@example.test")
            page.fill('textarea[name="bio"]', "新简介")
            page.click('[data-act="ok"]')
            page.wait_for_timeout(900)
            check("[B] 列表显示新昵称", NEW_NAME in row.inner_text(), row.inner_text()[:80])

            status, body = api(base, "GET", f"/api/admin/users?query={TARGET}", cookie)
            item = next((u for u in (body.get("items") or []) if u.get("id") == target_id), {})
            check(
                "[B] 接口读到新昵称 / 新邮箱",
                status == 200 and item.get("displayName") == NEW_NAME and item.get("email") == "ui-new@example.test",
                f"{item.get('displayName')} {item.get('email')}",
            )

            # 后台替用户改头像：弹窗里选图上传 → 列表头像 URL 变化 → 移除后恢复首字
            row.locator("[data-menu]").click()
            page.get_by_text("修改用户资料", exact=True).click()
            page.wait_for_selector("[data-ap-avatar-pick]", timeout=8000)
            page.set_input_files(
                "[data-ap-avatar-input]",
                str(ROOT / "static" / "assets" / "brand-avatar-256.png"),
            )
            page.wait_for_timeout(1400)
            avatar_img = row.locator(".admin-avatar img.avatar-img")
            check(
                "[B] 上传后列表显示真实头像",
                avatar_img.count() == 1,
                avatar_img.get_attribute("src") if avatar_img.count() else "none",
            )
            new_src = avatar_img.get_attribute("src") or ""
            check(
                "[B] 头像 URL 指向规格化后的文件",
                new_src.startswith("/api/admin/avatar/") and new_src.endswith(".webp") and new_src != "/api/admin/avatar/ui-avatar.webp",
                new_src,
            )
            status, body = api(base, "GET", f"/api/admin/users?query={TARGET}", cookie)
            item = next((u for u in (body.get("items") or []) if u.get("id") == target_id), {})
            check("[B] 接口回传新头像地址", item.get("avatarUrl") == new_src, f"{item.get('avatarUrl')}")

            page.locator("[data-ap-avatar-clear]").click()
            page.wait_for_timeout(200)
            check(
                "[B] 移除头像要按两下（第一下只变成确认移除）",
                page.locator("[data-ap-avatar-clear]").inner_text().strip() == "确认移除",
                page.locator("[data-ap-avatar-clear]").inner_text().strip(),
            )
            page.locator("[data-ap-avatar-clear]").click()
            page.wait_for_timeout(900)
            status, body = api(base, "GET", f"/api/admin/users?query={TARGET}", cookie)
            item = next((u for u in (body.get("items") or []) if u.get("id") == target_id), {})
            check("[B] 移除头像后 avatarUrl 为空", status == 200 and item.get("avatarUrl") is None, str(item.get("avatarUrl")))
            page.click('[data-act="cancel"]')
            page.wait_for_timeout(400)

            row.locator("[data-menu]").click()
            page.get_by_text("封禁账号", exact=True).click()
            page.wait_for_selector('input[name="avatarBanned"]', timeout=8000)
            check(
                "[C] 封禁弹窗有两个资料开关",
                page.locator('input[name="avatarBanned"]').count() == 1
                and page.locator('input[name="nameBanned"]').count() == 1,
            )
            page.check('input[name="avatarBanned"]')
            page.check('input[name="nameBanned"]')
            page.fill('input[name="reason"]', "UI 资料封禁回归")
            page.select_option('select[name="days"]', "1")
            page.click('[data-act="ok"]')
            page.wait_for_timeout(900)
            row_text = row.inner_text()
            check("[D] 显示已封禁", "已封禁" in row_text, row_text[:100])
            check("[D] 显示头像/昵称已隐藏", "头像已隐藏" in row_text and "昵称已隐藏" in row_text, row_text[:100])
            check("[D] 昵称变成占位", "已封禁用户" in row_text, row_text[:100])

            row.locator("[data-menu]").click()
            page.get_by_text("解封账号", exact=True).click()
            page.wait_for_selector(".dialog", timeout=8000)
            page.click('[data-act="ok"]')
            page.wait_for_timeout(900)
            row_text = row.inner_text()
            check("[E] 解封后恢复昵称", NEW_NAME in row_text and "已封禁用户" not in row_text, row_text[:100])
            check("[E] 解封后不再标记隐藏", "头像已隐藏" not in row_text and "昵称已隐藏" not in row_text, row_text[:100])

            page.screenshot(path=str(OUT / "admin_profile_ui.png"))
            real = [e for e in errors if "favicon" not in e.lower()]
            check("[F] 无 JS 异常", not real, str(real[:3]))
            browser.close()
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        log_file.close()

    print(f"\n结果：{passed} 通过，{failed} 失败")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())