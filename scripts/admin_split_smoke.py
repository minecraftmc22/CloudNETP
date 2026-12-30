# -*- coding: utf-8 -*-
"""管理后台账号分离 / 权限 / 个人设置 / 看板娘工具权限回归（隔离临时 SQLite）。

覆盖：
  A. token 类型隔离 & 全新安装：先创建站长；未初始化访问后台接口 428；普通注册不自动成为管理员
  B. 独立管理员登录 / 普通用户会话隔离
  C. 权限目录：普通管理员默认权限、逐项覆盖即时生效、超管专属不能下放
  D. 管理员管理：多个超管、最后启用超管保护、禁用踢会话、重置密码、审计 admin_id
  E. 个人设置隔离：外观/看板娘字段白名单；AI 密钥加密落库且只回掩码；记忆/历史按管理员隔离
  F. 看板娘后台工具：按权限下发、执行前二次鉴权、越权写审计、个人工具只改本人设置
  G. 站长 handoff：普通云盘站长一次性交接；普通管理员关联云盘账号不可提权；handoff 单次消费
  H. 后台消息中心使用独立 admin_notices，与普通用户通知隔离

    ./.venv/Scripts/python.exe scripts/admin_split_smoke.py
"""

from __future__ import annotations

import http.cookiejar
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="cloudnetp-admin-split-")).resolve()
BOOTSTRAP_TOKEN = "SplitBootstrap#2026"
os.environ.update(
    DATABASE_URL=f"sqlite:///{(TMP / 'split.db').as_posix()}",
    STORAGE_DIR=str(TMP / "storage"),
    DB_FALLBACK_ENABLED="0",
    DB_PROBE_INTERVAL="0",
    DB_MIRROR_INTERVAL="0",
    SECRET_KEY="admin-split-smoke-secret",
    ADMIN_BOOTSTRAP_TOKEN=BOOTSTRAP_TOKEN,
)
sys.path.insert(0, str(ROOT))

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


class Client:
    def __init__(self, base: str):
        self.base = base
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.jar),
            urllib.request.ProxyHandler({}),
        )

    def call(self, method: str, path: str, body: dict | None = None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method)
        req.add_header("Content-Type", "application/json")
        req.add_header("Origin", self.base)
        try:
            with self.opener.open(req, timeout=15) as resp:
                raw = resp.read().decode()
                return resp.status, (json.loads(raw) if raw else None)
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode()
            try:
                return exc.code, json.loads(raw) if raw else None
            except json.JSONDecodeError:
                return exc.code, raw

    def cookie(self, name: str) -> str:
        for c in self.jar:
            if c.name == name:
                return f"{c.name}={c.value}"
        return ""


RUNNER = r"""
import os, sys
sys.path.insert(0, os.environ["ROOT"])
from app import captcha
captcha.verify = lambda *a, **k: (True, "")
import app.main as m, uvicorn
uvicorn.run(m.app, host="127.0.0.1", port=int(os.environ["PORT"]), log_level="warning")
"""


def main() -> int:
    from sqlalchemy import func, select
    from app import admin_ai, admin_auth
    from app.db import SessionLocal, engine, ensure_schema
    from app.models import AdminAccount, AdminNotice, AdminSettings, AuditLog, User, utcnow
    from app.security import (
        create_admin_token,
        create_migration_token,
        create_token,
        decode_admin_token,
        decode_migration_token,
        decode_token,
        hash_password,
    )

    ensure_schema(engine)

    port = free_port()
    base = f"http://127.0.0.1:{port}"
    runner = TMP / "runner.py"
    runner.write_text(RUNNER, encoding="utf-8")
    env = {**os.environ, "ROOT": str(ROOT), "PORT": str(port)}
    log_path = TMP / "server.log"
    log_file = open(log_path, "w", encoding="utf-8", errors="replace")
    proc = subprocess.Popen(
        [sys.executable, str(runner)], env=env, stdout=log_file, stderr=subprocess.STDOUT
    )
    try:
        for _ in range(120):
            if proc.poll() is not None:
                print(log_path.read_text(encoding="utf-8", errors="replace")[-2000:])
                return 1
            try:
                urllib.request.urlopen(base + "/api/version", timeout=1)
                break
            except Exception:
                time.sleep(0.2)

        print("\n[A] token 类型隔离 & 全新安装")
        a = Client(base)
        admin_tok = create_admin_token(1, 1)
        mig_tok = create_migration_token(1)
        check("admin token 可解出 typ=admin", (decode_admin_token(admin_tok) or {}).get("typ") == "admin")
        check("migration token 可解出 typ=migration", (decode_migration_token(mig_tok) or {}).get("typ") == "migration")
        check("普通 decode_token 拒绝 admin token", decode_token(admin_tok) is None)
        check("普通 decode_token 拒绝 migration token", decode_token(mig_tok) is None)
        user_tok = create_token(1, 1)
        check("decode_admin_token 拒绝普通用户 token", decode_admin_token(user_tok) is None)
        check("decode_migration_token 拒绝普通用户 token", decode_migration_token(user_tok) is None)

        code, body = a.call("GET", "/api/admin/migration/status")
        check("全新库提示 setupRequired", code == 200 and body.get("setupRequired") is True, str(body))
        code, body = a.call("GET", "/api/admin/overview")
        check(
            "未初始化访问后台接口 428 admin_setup_required",
            code == 428 and body.get("detail", {}).get("code") == "admin_setup_required",
            f"{code} {body}",
        )
        code, body = a.call(
            "POST", "/api/admin/migration/complete",
            {"newAdmin": {"username": "boss", "password": "BossPass123!"}},
        )
        check("缺少初始化令牌创建站长被拒 403", code == 403, f"{code} {str(body)[:120]}")
        code, body = a.call(
            "POST", "/api/admin/migration/complete",
            {"bootstrapToken": "wrong-token", "newAdmin": {"username": "boss", "password": "BossPass123!"}},
        )
        check("错误初始化令牌创建站长被拒 403", code == 403, f"{code} {str(body)[:120]}")
        code, body = a.call(
            "POST", "/api/admin/migration/complete",
            {"bootstrapToken": BOOTSTRAP_TOKEN, "newAdmin": {"username": "boss", "password": "123"}},
        )
        check("弱密码创建站长被拒", code == 400, f"{code} {body}")
        code, body = a.call(
            "POST", "/api/admin/migration/complete",
            {"bootstrapToken": BOOTSTRAP_TOKEN, "newAdmin": {"username": "boss", "password": "BossPass123!"}},
        )
        check("创建首位站长成功", code == 200 and body.get("admins", [{}])[0].get("isSuper") is True, str(body))
        code, body = a.call("POST", "/api/admin/migration/complete", {})
        check("重复初始化幂等返回 alreadyCompleted", code == 200 and body.get("alreadyCompleted") is True, str(body))

        print("\n[B] 独立管理员登录 / 普通用户隔离")
        code, body = a.call("GET", "/api/admin/overview")
        check("未登录后台 401", code == 401, f"{code} {body}")
        code, body = a.call("POST", "/api/admin/auth/login", {"username": "boss", "password": "wrong-pass"})
        check("管理员密码错误 401", code == 401, str(code))

        reg = Client(base)
        code, body = reg.call(
            "POST", "/api/auth/register",
            {"username": "alice", "password": "AlicePass123", "agree": True},
        )
        check("普通用户注册成功", code == 201, f"{code} {str(body)[:100]}")
        check(
            "普通用户注册不再自动成为管理员",
            body.get("user", {}).get("role") == 0
            and body.get("user", {}).get("isSuper") is False
            and body.get("firstAdmin") is False,
            str(body.get("firstAdmin")),
        )
        alice = Client(base)
        code, body = alice.call("POST", "/api/auth/login", {"username": "alice", "password": "AlicePass123"})
        check("普通用户可登录云盘", code == 200, str(code))
        code, me = alice.call("GET", "/api/me")
        check(
            "普通用户载荷无管理员身份",
            code == 200 and me.get("user", {}).get("role") == 0
            and me.get("user", {}).get("isSuper") is False
            and me.get("user", {}).get("adminHandoffAvailable") is False,
            str(me.get("user", {}).get("adminHandoffAvailable")),
        )
        code, body = alice.call("GET", "/api/admin/overview")
        check("普通用户云盘会话不能访问后台接口", code == 401, f"{code} {body}")

        code, body = a.call("POST", "/api/admin/auth/login",
                            {"username": "boss", "password": "BossPass123!"})
        check("站长登录成功", code == 200 and body.get("admin", {}).get("isSuper") is True, str(code))
        check("下发后台专用 Cookie", bool(a.cookie("cloudnetp_admin_session")))
        code, body = a.call("GET", "/api/admin/overview")
        check("站长会话可访问后台", code == 200, str(code))

        print("\n[C] 权限目录与普通管理员逐项覆盖")
        code, body = a.call(
            "POST", "/api/admin/admins",
            {"username": "normal", "password": "NormalPass123", "isSuper": False},
        )
        check("站长创建普通管理员", code == 200, f"{code} {body}")
        normal_id = body.get("admin", {}).get("id") if isinstance(body, dict) else None
        check(
            "普通管理员默认权限符合目录",
            body.get("admin", {}).get("permissions", {}).get("users.ban") is True
            and body.get("admin", {}).get("permissions", {}).get("settings.db") is False,
        )
        code, body = a.call(
            "PUT", f"/api/admin/admins/{normal_id}/permissions",
            {"overrides": {"settings.db": True}},
        )
        check("超管专属权限不可下放", code == 400, f"{code} {body}")
        code, body = a.call(
            "PUT", f"/api/admin/admins/{normal_id}/permissions",
            {"overrides": {"users.ban": False}},
        )
        check(
            "设置普通管理员权限覆盖",
            code == 200
            and body.get("admin", {}).get("permissions", {}).get("users.ban") is False
            and body.get("admin", {}).get("permissionOverrides", {}).get("users.ban") is False,
            str(body.get("admin", {}).get("permissionOverrides")),
        )

        n = Client(base)
        code, body = n.call(
            "POST", "/api/admin/auth/login",
            {"username": "normal", "password": "NormalPass123"},
        )
        check("普通管理员登录成功", code == 200, str(code))
        for label, path in (
            ("管理员列表", "/api/admin/admins"),
            ("数据库设置", "/api/admin/db"),
            ("安全入口", "/api/admin/security"),
            ("默认 AI 接口", "/api/admin/ai"),
            ("邮箱服务", "/api/admin/mail"),
            ("第三方登录", "/api/admin/oauth"),
            ("歌词来源", "/api/admin/lyrics"),
        ):
            code, body = n.call("GET", path)
            check(f"普通管理员不能查看{label}", code == 403, f"{code} {body}")
        code, body = n.call("GET", "/api/admin/settings")
        check("普通管理员可查看站点非凭据设置", code == 200, str(code))
        code, body = n.call("GET", "/api/admin/overview")
        check("普通管理员可看概览", code == 200, str(code))

        reg2 = Client(base)
        code, body = reg2.call(
            "POST", "/api/auth/register",
            {"username": "bobby", "password": "BobbyPass123", "agree": True},
        )
        bobby_id = body.get("user", {}).get("id") if isinstance(body, dict) else 0
        check("已准备普通用户 bobby", bool(bobby_id), str(body)[:100])
        code, body = n.call("PATCH", f"/api/admin/users/{bobby_id}", {"banned": True})
        check("覆盖 users.ban=false 后立即拒绝封禁", code == 403, f"{code} {body}")
        code, body = a.call(
            "PUT", f"/api/admin/admins/{normal_id}/permissions",
            {"overrides": {"users.ban": True}},
        )
        check("站长重新开启 users.ban", code == 200, str(code))
        code, body = n.call(
            "PATCH", f"/api/admin/users/{bobby_id}",
            {"banned": True, "banReason": "测试", "banDays": 1},
        )
        check("覆盖即时生效：普通管理员可封禁", code == 200, f"{code} {str(body)[:100]}")
        code, body = n.call("PATCH", f"/api/admin/users/{bobby_id}", {"role": 1})
        check("普通用户不能再被设为后台管理员", code == 400, f"{code} {body}")
        code, body = n.call("PATCH", f"/api/admin/users/{bobby_id}", {"isSuper": True})
        check("普通用户不能再被设为超管", code == 400, f"{code} {body}")

        print("\n[D] 管理员账号保护 / 审计 admin_id")
        code, body = a.call("PATCH", f"/api/admin/admins/{normal_id}", {"isSuper": True})
        check("允许设置多个超级管理员", code == 200 and body.get("admin", {}).get("isSuper") is True,
              f"{code} {str(body)[:100]}")
        code, body = a.call("PATCH", f"/api/admin/admins/{normal_id}", {"isSuper": False})
        check("可取消普通管理员超管身份", code == 200, f"{code} {body}")
        code, body = a.call("PATCH", "/api/admin/admins/1", {"isSuper": False})
        check("不能取消最后一个启用超管", code == 400, f"{code} {body}")
        code, body = a.call("PATCH", "/api/admin/admins/1", {"disabled": True})
        check("不能禁用当前登录/最后一个超管", code == 400, f"{code} {body}")
        code, body = a.call(
            "PATCH", "/api/admin/admins/1", {"isSuper": False, "disabled": True}
        )
        check(
            "同一个请求降级并禁用最后一个超管仍被拒",
            code == 400 and body.get("detail") in ("不能取消最后一个超级管理员", "不能禁用当前登录的管理员账号"),
            f"{code} {body}",
        )
        code, body = a.call("DELETE", "/api/admin/admins/1")
        check("不能删除当前登录的管理员账号", code == 400 and "当前登录" in str(body), f"{code} {body}")
        code, body = a.call("PATCH", f"/api/admin/admins/{normal_id}", {"isSuper": True})
        check("设置第二名启用超管", code == 200 and body["admin"]["isSuper"] is True, f"{code} {body}")
        code, body = n.call("PATCH", "/api/admin/admins/1", {"isSuper": False})
        check("另一名超管可降级站长，仍保留一名启用超管", code == 200, f"{code} {body}")
        code, body = n.call("PATCH", f"/api/admin/admins/{normal_id}", {"isSuper": False})
        check("仅剩自己一名超管时不能取消", code == 400 and "最后一个" in str(body), f"{code} {body}")
        code, body = n.call("PATCH", f"/api/admin/admins/{normal_id}", {"disabled": True})
        check("不能禁用当前登录的管理员账号", code == 400 and "当前登录" in str(body), f"{code} {body}")
        code, body = n.call("DELETE", f"/api/admin/admins/{normal_id}")
        check("不能删除当前登录的最后一名超管", code == 400 and "当前登录" in str(body), f"{code} {body}")
        code, body = n.call("PATCH", "/api/admin/admins/1", {"isSuper": True})
        check("恢复站长超管身份", code == 200 and body["admin"]["isSuper"] is True, f"{code} {body}")
        code, body = a.call("PATCH", f"/api/admin/admins/{normal_id}", {"isSuper": False})
        check("恢复普通管理员身份", code == 200 and body["admin"]["isSuper"] is False, f"{code} {body}")
        with SessionLocal() as db:
            enabled_supers = db.scalar(
                select(func.count()).select_from(AdminAccount).where(
                    AdminAccount.is_super.is_(True), AdminAccount.disabled.is_(False)
                )
            )
            check("超管保护后库内仍有至少一名启用超管", int(enabled_supers or 0) == 1, str(enabled_supers))
        code, body = a.call("PATCH", f"/api/admin/admins/{normal_id}", {"disabled": True})
        check("禁用普通管理员成功", code == 200, f"{code} {body}")
        code, body = n.call("GET", "/api/admin/auth/me")
        check(
            "被禁用管理员的现有会话立即失效",
            code == 200 and body.get("authenticated") is False,
            str(body)[:100],
        )
        code, body = n.call(
            "POST", "/api/admin/auth/login",
            {"username": "normal", "password": "NormalPass123"},
        )
        check("被禁用管理员不能登录", code == 403, f"{code} {body}")
        code, body = a.call("PUT", f"/api/admin/admins/{normal_id}/password", {"password": "weak"})
        check("管理员重置密码也校验强度", code == 400, str(code))
        code, body = a.call("PUT", f"/api/admin/admins/{normal_id}/password", {"password": "NewNormal123"})
        check("站长重置管理员密码成功", code == 200, str(code))
        code, body = a.call("PATCH", f"/api/admin/admins/{normal_id}", {"disabled": False})
        check("重新启用管理员", code == 200, str(code))
        code, body = n.call(
            "POST", "/api/admin/auth/login",
            {"username": "normal", "password": "NormalPass123"},
        )
        check("旧密码已失效", code == 401, str(code))
        code, body = n.call(
            "POST", "/api/admin/auth/login",
            {"username": "normal", "password": "NewNormal123"},
        )
        check("新密码可登录", code == 200, str(code))

        code, body = a.call("GET", "/api/admin/logs?action=admin_permission_update&pageSize=10")
        check("权限变更日志可查", code == 200 and body.get("total", 0) >= 1, str(body.get("total")))
        item = (body.get("items") or [{}])[0]
        check(
            "权限变更审计落在 admin_id 且 username 为管理员名",
            item.get("adminId") == 1 and item.get("userId") is None and item.get("username") == "boss",
            str(item),
        )

        print("\n[E] 个人设置与看板娘配置隔离")
        code, body = a.call(
            "PATCH", "/api/admin/me/settings",
            {"themeMode": 1, "accentColor": "#34d399", "fontScale": 140},
        )
        check(
            "站长保存个人外观",
            code == 200 and body["settings"]["themeMode"] == 1
            and body["settings"]["accentColor"] == "#34d399",
            str(body.get("settings", {}).get("themeMode")),
        )
        code, body = a.call("PATCH", "/api/admin/me/settings", {"siteName": "hack"})
        check("个人设置拒绝站点设置字段", code == 400, f"{code} {body}")
        code, body = a.call("GET", "/api/admin/me/settings")
        check("站长个人设置已持久化", code == 200 and body["settings"]["fontScale"] == 140)
        code, body = n.call("GET", "/api/admin/me/settings")
        check(
            "普通管理员个人设置互不影响",
            code == 200 and body["settings"]["themeMode"] == 2
            and body["settings"]["accentColor"] == "#c084fc",
            str(body.get("settings")),
        )
        code, body = n.call(
            "PATCH", "/api/admin/me/settings",
            {"themeMode": 0, "mascot": {"show": False}},
        )
        check(
            "普通管理员修改自己的看板娘显示偏好",
            code == 200 and body["settings"]["mascot"].get("show") is False,
            str(body.get("settings", {}).get("mascot")),
        )
        code, body = a.call("GET", "/api/admin/me/settings")
        check("站长看板娘偏好不受影响", body["settings"]["mascot"].get("show") is not False)

        code, body = n.call(
            "PUT", "/api/admin/me/ai/config",
            {
                "baseUrl": "https://api.openai.com/v1",
                "model": "demo-model",
                "key": "sk-secret-value-123456",
                "tools": True,
            },
        )
        check(
            "普通管理员保存独立 AI 配置",
            code == 200 and body.get("config", {}).get("hasKey") is True
            and bool(body.get("config", {}).get("keyMask"))
            and "sk-secret-value-123456" not in json.dumps(body),
            f"{code} {str(body)[:120]}",
        )
        with SessionLocal() as db:
            normal = db.scalar(select(AdminAccount).where(AdminAccount.username == "normal"))
            stored = dict((db.get(AdminSettings, normal.id).ai_config or {}))
            check(
                "AI 密钥加密落库，不存明文",
                bool(stored.get("key")) and "sk-secret-value" not in str(stored.get("key"))
                and admin_ai.ai_service.decrypt_key(stored.get("key", "")) == "sk-secret-value-123456",
                str(stored.get("key", ""))[:24],
            )
        code, body = n.call(
            "PUT", "/api/admin/me/ai/memories",
            {"memories": [{"text": "普通管理员的看板娘记忆", "source": "custom"}]},
        )
        check("普通管理员保存个人看板娘记忆", code == 200 and len(body.get("memories", [])) == 1, str(code))
        code, body = a.call("GET", "/api/admin/me/ai/memories")
        check("站长看板娘记忆与普通管理员隔离", code == 200 and body.get("memories") == [], str(body))
        code, body = n.call(
            "POST", "/api/admin/me/ai/sessions",
            {"messages": [{"role": "user", "content": "你好，后台"}]},
        )
        normal_session_id = body.get("id") if isinstance(body, dict) else None
        check("普通管理员保存个人看板娘对话历史", code == 200 and bool(normal_session_id), str(body))
        code, body = a.call("GET", "/api/admin/me/ai/sessions")
        check("站长看不到普通管理员的看板娘历史", code == 200 and body.get("sessions") == [], str(body))
        code, body = a.call("GET", f"/api/admin/me/ai/sessions/{normal_session_id}")
        check("跨管理员读取历史被 404", code == 404, f"{code} {body}")

        print("\n[F] 看板娘后台工具权限")
        with SessionLocal() as db:
            boss = db.scalar(select(AdminAccount).where(AdminAccount.username == "boss"))
            normal = db.scalar(select(AdminAccount).where(AdminAccount.username == "normal"))
            normal.permission_overrides = {"users.view": False}
            db.commit()
            db.refresh(normal)
            allowed = admin_ai.allowed_tools(normal)
            check(
                "普通管理员工具列表排除超管专属工具",
                "admin_list_admins" not in allowed and "admin_get_security_entry" not in allowed,
                str(len(allowed)),
            )
            check(
                "普通管理员工具列表排除被覆盖关闭的权限",
                "admin_list_users" not in allowed,
                str([t for t in allowed if "user" in t]),
            )
            specs = admin_ai.tool_specs_for(normal, {"tools": True})
            check(
                "下发给模型的工具里没有越权项",
                all(s["function"]["name"] != "admin_list_users" for s in specs),
            )
            before_theme = admin_auth.admin_settings_payload(db, boss.id)["themeMode"]
            result = admin_ai.run_tool_safe(normal.id, "admin_set_theme_mode", {"mode": "dark"})
            check(
                "普通管理员个人外观工具可用",
                result.settings is not None and result.settings.get("themeMode") == 1,
                result.text,
            )
            db.expire_all()
            after_boss = admin_auth.admin_settings_payload(db, boss.id)["themeMode"]
            after_normal = admin_auth.admin_settings_payload(db, normal.id)["themeMode"]
            check(
                "个人外观工具只改当前管理员",
                after_boss == before_theme and after_normal == 1,
                f"boss={after_boss} normal={after_normal}",
            )
            denied = admin_ai.run_tool_safe(normal.id, "admin_get_security_entry", {})
            check("越权调用超管工具被拒", "没有" in denied.text and "权限" in denied.text, denied.text)
            denied2 = admin_ai.run_tool_safe(normal.id, "admin_list_users", {})
            check("覆盖关闭权限的工具执行时二次拒绝", "权限" in denied2.text, denied2.text)
            allowed_res = admin_ai.run_tool_safe(normal.id, "admin_overview", {})
            check("已授权工具可正常执行", "users" in allowed_res.text, allowed_res.text[:60])
            db.expire_all()
            denied_logs = db.scalars(
                select(AuditLog).where(AuditLog.action == "admin_ai_tool_denied")
            ).all()
            check(
                "越权工具调用写入管理员审计",
                len(denied_logs) >= 2
                and all(l.admin_id == normal.id and l.user_id is None for l in denied_logs),
                str([(l.admin_id, l.user_id) for l in denied_logs]),
            )

        print("\n[G] 站长 handoff / 一次性交接")
        with SessionLocal() as db:
            boss = db.scalar(select(AdminAccount).where(AdminAccount.username == "boss"))
            normal = db.scalar(select(AdminAccount).where(AdminAccount.username == "normal"))
            station = User(
                username="station",
                password_hash=hash_password("StationPass123"),
                role=0,
                is_super=False,
                created_at=utcnow(),
            )
            bob = User(
                username="bob",
                password_hash=hash_password("BobPass1234"),
                role=0,
                is_super=False,
                created_at=utcnow(),
            )
            db.add_all([station, bob])
            db.flush()
            boss.legacy_user_id = station.id
            normal.legacy_user_id = bob.id
            db.commit()
        st = Client(base)
        st.call("POST", "/api/auth/login", {"username": "station", "password": "StationPass123"})
        code, body = st.call("POST", "/api/auth/admin-handoff")
        check("站长可从普通云盘 handoff", code == 200 and bool(body.get("token")), f"{code} {body}")
        handoff_token = body.get("token") if isinstance(body, dict) else ""
        hc = Client(base)
        code, body = hc.call("POST", "/api/admin/auth/handoff", {"token": handoff_token})
        check(
            "一次性交接令牌可换取后台会话",
            code == 200 and body.get("admin", {}).get("isSuper") is True,
            f"{code} {str(body)[:80]}",
        )
        hc2 = Client(base)
        code, body = hc2.call("POST", "/api/admin/auth/handoff", {"token": handoff_token})
        check("交接令牌只能用一次", code == 401, f"{code} {body}")
        b = Client(base)
        b.call("POST", "/api/auth/login", {"username": "bob", "password": "BobPass1234"})
        code, body = b.call("POST", "/api/auth/admin-handoff")
        check("普通管理员关联的云盘会话不能提权到后台", code == 403, f"{code} {body}")

        print("\n[H] 独立后台通知")
        with SessionLocal() as db:
            from app import notice_service

            notice_service.notify_admins(db, "feedback", "后台独立通知测试", "body", "#/admin/feedback")
            db.commit()
        code, body = n.call("GET", "/api/notices?scope=admin")
        check(
            "后台消息中心读取 admin_notices",
            code == 200
            and any(i.get("title") == "后台独立通知测试" for i in (body.get("items") or [])),
            str(code),
        )
        code, body = alice.call("GET", "/api/notices?scope=admin")
        check("普通用户会话不能读取后台通知", code == 401, f"{code} {body}")
        with SessionLocal() as db:
            rows = db.scalars(select(AdminNotice)).all()
            check("后台通知落独立 admin_notices 表", len(rows) >= 2, str(len(rows)))

    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.kill()
        log_file.close()

    print(f"\n===== {PASS} 通过 / {FAIL} 失败 =====")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
