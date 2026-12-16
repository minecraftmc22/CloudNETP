# -*- coding: utf-8 -*-
"""自定义后台安全入口回归（分离部署）。

临时库 + 双端口实例（run.py）：
  1. 设置入口后，后台根路径 / 与旧路径 404，/<entry> 200 且带 ADMIN 标记
  2. /<entry>/ 带尾斜杠也能打开；/admin 等旧别名 404
  3. 前台 /api/me 只给管理员返回 adminEntry / adminEntryUrl，普通用户为 null
  4. 超管可通过 /api/admin/security 修改入口，旧路径立即失效
  5. 绑定后台域名后 entryUrl / adminEntryUrl 拼出完整地址，非法地址被拒绝
  6. 普通管理员只能看不能改；.env 覆盖时 save / save_public 被拒绝
  7. 入口路径支持多段：只有完整路径可用，前缀与更深路径都 404；非法段被拒绝

    ./.venv/Scripts/python.exe scripts/admin_entry_smoke.py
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
PY = ROOT / ".venv" / "Scripts" / "python.exe"
urllib.request.install_opener(urllib.request.build_opener(urllib.request.ProxyHandler({})))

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


def wait_up(base: str, proc: subprocess.Popen, log_path: Path) -> bool:
    for _ in range(120):
        if proc.poll() is not None:
            return False
        try:
            with urllib.request.urlopen(f"{base}/api/version", timeout=2) as resp:
                if resp.status == 200:
                    return True
        except Exception:
            time.sleep(0.5)
    print(log_path.read_text(encoding="utf-8", errors="replace")[-2000:])
    return False


def call(url: str, cookie: str = "", method: str = "GET", body: dict | None = None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, method=method, data=data)
    req.add_header("Content-Type", "application/json")
    if cookie:
        req.add_header("Cookie", cookie)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="cloudnetp-entry-")).resolve()
    db_path = tmp / "ui.db"
    shutil.copy(ROOT / "dev.db", db_path)
    os.environ["DATABASE_URL"] = f"sqlite:///{db_path.as_posix()}"
    os.environ["STORAGE_DIR"] = str(tmp / "storage")
    os.environ["DB_FALLBACK_ENABLED"] = "0"
    os.environ["DB_PROBE_INTERVAL"] = "0"
    os.environ["DB_MIRROR_INTERVAL"] = "0"

    sys.path.insert(0, str(ROOT))
    from app import admin_entry
    from app.config import settings
    from app.db import SessionLocal, engine, ensure_schema
    from app.models import User, utcnow
    from app.security import create_token, hash_password

    ensure_schema(engine)
    pw = "Passw0rd!2024"
    with SessionLocal() as s:
        boss = User(
            username="entryboss",
            password_hash=hash_password(pw),
            role=1,
            is_super=True,
            created_at=utcnow(),
        )
        admin2 = User(
            username="entryadmin2",
            password_hash=hash_password(pw),
            role=1,
            is_super=False,
            created_at=utcnow(),
        )
        normal = User(username="entryuser", password_hash=hash_password(pw), created_at=utcnow())
        s.add_all([boss, admin2, normal])
        s.commit()
        boss_id, boss_ver = boss.id, boss.token_version
        admin2_id, admin2_ver = admin2.id, admin2.token_version
        normal_id, normal_ver = normal.id, normal.token_version
        admin_entry.save(s, "manage-test9")
        s.commit()

    admin_cookie = f"{settings.COOKIE_NAME}={create_token(boss_id, boss_ver)}"
    admin2_cookie = f"{settings.COOKIE_NAME}={create_token(admin2_id, admin2_ver)}"
    user_cookie = f"{settings.COOKIE_NAME}={create_token(normal_id, normal_ver)}"

    print("\n[A0] 入口路径清洗")
    for raw, want in [
        ("alpha/beta/gamma", "alpha/beta/gamma"),
        ("/alpha/beta/", "alpha/beta"),
        ("alpha\\beta", "alpha/beta"),
        ("alpha//beta", ""),
        ("alpha/../beta", ""),
        ("api/panel", ""),
        ("a" * 33, ""),
        ("/".join(["a"] * 7), ""),
        ("https://admin.example.com/alpha/beta", "alpha/beta"),
        ("https://admin.example.com/", ""),
        ("http://admin.example.com:8443/a/b", "a/b"),
        ("ftp://admin.example.com/a", ""),
    ]:
        got = admin_entry.normalize(raw)
        check(f"清洗 {raw[:28]!r}", got == want, f"{got!r} != {want!r}")
    check(
        "parse 拆出域名",
        admin_entry.parse("https://admin.example.com/a/b")
        == ("a/b", "https://admin.example.com"),
    )

    front_port, admin_port = free_port(), free_port()
    front = f"http://127.0.0.1:{front_port}"
    back = f"http://127.0.0.1:{admin_port}"
    env = os.environ.copy()
    env.update(
        {
            "PORT": str(front_port),
            "ADMIN_PORT": str(admin_port),
            "HOST": "127.0.0.1",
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
        [str(PY), "run.py"], cwd=str(ROOT), env=env, stdout=log_file, stderr=subprocess.STDOUT
    )

    try:
        if not (wait_up(front, proc, log_path) and wait_up(back, proc, log_path)):
            print(log_path.read_text(encoding="utf-8", errors="replace")[-2500:])
            return 1
        check("双端口已启动", True, f"{front} / {back}")

        print("\n[A] 入口路由")
        code, body = call(f"{back}/")
        check("后台根路径 404", code == 404, str(code))
        code, html = call(f"{back}/manage-test9")
        check("自定义入口 200", code == 200, str(code))
        check("入口页带 ADMIN 标记", "__CLOUDNETP_ADMIN__" in html)
        code, _ = call(f"{back}/manage-test9/")
        check("带尾斜杠也能打开", code == 200, str(code))
        code, _ = call(f"{back}/admin")
        check("旧 /admin 别名 404", code == 404, str(code))
        code, _ = call(f"{back}/robots.txt")
        check("后台 robots.txt 404", code == 404, str(code))
        code, _ = call(f"{back}/api/version")
        check("后台 API 仍可用", code == 200, str(code))
        for path in ("/api/nodes", "/api/trash", "/api/lyrics/providers"):
            code, _ = call(f"{back}{path}", admin_cookie)
            check(f"后台端口不提供 {path}", code == 404, str(code))

        print("\n[B] 前台 /api/me")
        code, body = call(f"{front}/api/me", admin_cookie)
        me = json.loads(body or "{}").get("user") or {}
        check("管理员拿到 adminEntry", me.get("adminEntry") == "manage-test9", str(me.get("adminEntry")))
        check("未绑域名时 adminEntryUrl 为空", not me.get("adminEntryUrl"), str(me.get("adminEntryUrl")))
        code, body = call(f"{front}/api/me", user_cookie)
        me = json.loads(body or "{}").get("user") or {}
        check("普通用户 adminEntry 为 null", me.get("adminEntry") is None, str(me.get("adminEntry")))
        check("普通用户 adminEntryUrl 为 null", me.get("adminEntryUrl") is None, str(me.get("adminEntryUrl")))

        print("\n[C] 修改入口")
        code, body = call(f"{back}/api/admin/security", admin_cookie)
        check("超管可读安全入口", code == 200, str(code))
        data = json.loads(body or "{}").get("entry") or {}
        check("回显当前路径", data.get("path") == "manage-test9", str(data.get("path")))
        check("未绑域名时 publicUrl 为空", data.get("publicUrl") == "", str(data.get("publicUrl")))
        check("超管可改域名", data.get("canEditPublic") is True, str(data.get("canEditPublic")))
        code, _ = call(
            f"{back}/api/admin/security", admin2_cookie, "PUT", {"path": "manage-other"}
        )
        check("普通管理员不能改", code == 403, str(code))
        code, _ = call(
            f"{back}/api/admin/security", admin2_cookie, "PUT", {"publicUrl": "https://x.example.com"}
        )
        check("普通管理员不能改域名", code == 403, str(code))
        code, body = call(
            f"{back}/api/admin/security", admin_cookie, "PUT", {"path": "manage-new7"}
        )
        check("超管修改成功", code == 200, f"{code} {body[:80]}")
        code, _ = call(f"{back}/manage-test9")
        check("旧入口立即 404", code == 404, str(code))
        code, _ = call(f"{back}/manage-new7")
        check("新入口立即可用", code == 200, str(code))

        print("\n[C1] 多段入口")
        code, body = call(
            f"{back}/api/admin/security",
            admin_cookie,
            "PUT",
            {"path": "alpha/beta"},
        )
        entry = json.loads(body or "{}").get("entry") or {}
        check("多段路径保存成功", code == 200 and entry.get("path") == "alpha/beta", f"{code} {entry.get('path')}")
        code, html = call(f"{back}/alpha/beta")
        check("完整路径 200", code == 200 and "__CLOUDNETP_ADMIN__" in html, str(code))
        code, _ = call(f"{back}/alpha/beta/")
        check("带尾斜杠 200", code == 200, str(code))
        code, _ = call(f"{back}/alpha")
        check("前缀路径 404", code == 404, str(code))
        code, _ = call(f"{back}/alpha/beta/extra")
        check("更深路径 404", code == 404, str(code))
        code, _ = call(f"{back}/")
        check("设置入口后根路径 404", code == 404, str(code))
        code, body = call(f"{front}/api/me", admin_cookie)
        me = json.loads(body or "{}").get("user") or {}
        check("前台载荷带多段入口", me.get("adminEntry") == "alpha/beta", str(me.get("adminEntry")))
        for bad_path in ("api/panel", "alpha//beta", "alpha/../beta"):
            code, body = call(
                f"{back}/api/admin/security", admin_cookie, "PUT", {"path": bad_path}
            )
            check(f"非法路径被拒 {bad_path!r}", code == 400, f"{code} {body[:60]}")
        # 还原成单段，后面的域名拼接用例沿用 manage-new7
        code, body = call(
            f"{back}/api/admin/security", admin_cookie, "PUT", {"path": "manage-new7"}
        )
        check("还原单段入口", code == 200, str(code))

        print("\n[C3] 直接粘贴完整后台地址 / 管理端口隔离")
        code, body = call(
            f"{back}/api/admin/security",
            admin_cookie,
            "PUT",
            {"path": "https://admin.example.com/alpha/beta"},
        )
        entry = json.loads(body or "{}").get("entry") or {}
        check(
            "完整地址自动拆成路径",
            code == 200 and entry.get("path") == "alpha/beta",
            f"{code} {entry.get('path')}",
        )
        check(
            "完整地址自动带出域名",
            entry.get("publicUrl") == "https://admin.example.com",
            str(entry.get("publicUrl")),
        )
        check(
            "完整入口 URL 正确",
            entry.get("entryUrl") == "https://admin.example.com/alpha/beta/",
            str(entry.get("entryUrl")),
        )
        code, html = call(f"{back}/alpha/beta")
        check("完整地址的路径能打开后台", code == 200 and "__CLOUDNETP_ADMIN__" in html, str(code))
        code, _ = call(f"{back}/alpha")
        check("前缀路径 404", code == 404, str(code))
        code, _ = call(f"{back}/")
        check("根路径 404", code == 404, str(code))
        code, _ = call(f"{back}/pickup")
        check("管理端口不提供取件页", code == 404, str(code))
        code, _ = call(f"{back}/s/abcdef")
        check("管理端口不提供分享页", code == 404, str(code))
        code, _ = call(f"{back}/api/nodes", admin_cookie)
        check("管理端口不提供个人文件 API", code == 404, str(code))
        code, _ = call(f"{back}/api/ai/config", admin_cookie)
        check("管理端口不提供个人 AI API", code == 404, str(code))
        code, _ = call(f"{back}/api/me", admin_cookie)
        check("管理端口保留 /api/me", code == 200, str(code))
        # 还原成单段，后面的域名拼接用例沿用 manage-new7
        code, _ = call(
            f"{back}/api/admin/security", admin_cookie, "PUT", {"path": "manage-new7"}
        )
        check("还原单段入口", code == 200, str(code))

        print("\n[C2] 绑定后台域名")
        code, body = call(
            f"{back}/api/admin/security",
            admin_cookie,
            "PUT",
            {"publicUrl": "https://admin.example.com/"},
        )
        entry = json.loads(body or "{}").get("entry") or {}
        check("保存域名去掉尾斜杠", code == 200 and entry.get("publicUrl") == "https://admin.example.com", f"{code} {entry.get('publicUrl')}")
        check(
            "entryUrl 拼出域名+路径",
            entry.get("entryUrl") == "https://admin.example.com/manage-new7/",
            str(entry.get("entryUrl")),
        )
        code, body = call(f"{front}/api/me", admin_cookie)
        me = json.loads(body or "{}").get("user") or {}
        check(
            "前台 adminEntryUrl 带上域名",
            me.get("adminEntryUrl") == "https://admin.example.com/manage-new7/",
            str(me.get("adminEntryUrl")),
        )
        code, body = call(
            f"{back}/api/admin/security", admin_cookie, "PUT", {"publicUrl": "ftp://admin.example.com"}
        )
        check("非法协议被拒绝", code == 400, str(code))
        code, body = call(
            f"{back}/api/admin/security",
            admin_cookie,
            "PUT",
            {"publicUrl": "https://admin.example.com/?a=1"},
        )
        check("带查询串被拒绝", code == 400, str(code))
        code, body = call(
            f"{back}/api/admin/security", admin_cookie, "PUT", {"publicUrl": ""}
        )
        entry = json.loads(body or "{}").get("entry") or {}
        check("清空域名恢复空", code == 200 and entry.get("publicUrl") == "", f"{code} {entry.get('publicUrl')}")
        code, body = call(f"{front}/api/me", admin_cookie)
        me = json.loads(body or "{}").get("user") or {}
        check("清空后 adminEntryUrl 为空", me.get("adminEntryUrl") == "", str(me.get("adminEntryUrl")))

        print("\n[D] .env 硬覆盖")
        old = settings.ADMIN_ENTRY_PATH
        settings.ADMIN_ENTRY_PATH = "envpath"
        with SessionLocal() as s:
            check("env 覆盖优先", admin_entry.resolve(s) == "envpath", admin_entry.resolve(s))
            try:
                admin_entry.save(s, "whatever")
                blocked = False
            except ValueError:
                blocked = True
            check("env 固定时拒绝保存", blocked)
        settings.ADMIN_ENTRY_PATH = "bad path!"
        with SessionLocal() as s:
            check(
                "非法 env 不再回退根路径",
                admin_entry.resolve(s) == admin_entry.INVALID_ENTRY,
                admin_entry.resolve(s),
            )
            snap = admin_entry.snapshot(s, can_edit=True)
            check("非法 env 标记 invalid 且不拼入口", snap.get("invalid") is True and snap.get("entryUrl") == "")
        settings.ADMIN_ENTRY_PATH = old

        old_public = settings.ADMIN_PUBLIC_URL
        settings.ADMIN_PUBLIC_URL = "https://env-admin.example.com"
        with SessionLocal() as s:
            check(
                "env 域名覆盖优先",
                admin_entry.public_url(s) == "https://env-admin.example.com",
                admin_entry.public_url(s),
            )
            check(
                "env 域名参与 entryUrl",
                admin_entry.entry_url(s) == "https://env-admin.example.com/manage-new7/",
                admin_entry.entry_url(s),
            )
            try:
                admin_entry.save_public(s, "https://other.example.com")
                blocked = False
            except ValueError:
                blocked = True
            check("env 固定时拒绝保存域名", blocked)
            snap = admin_entry.snapshot(s, can_edit=True)
            check("env 域名 locked", snap.get("publicLocked") is True and snap.get("canEditPublic") is False)
        settings.ADMIN_PUBLIC_URL = old_public

    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        log_file.close()
        shutil.rmtree(tmp, ignore_errors=True)

    print(f"\n===== {PASS} 通过 / {FAIL} 失败 =====")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
