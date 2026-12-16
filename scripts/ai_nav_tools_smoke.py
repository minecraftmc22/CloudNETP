# -*- coding: utf-8 -*-
"""云奈 导航 / 下载 / 分享 / 系统设置工具回归（离线，不经过真实模型）。

    ./.venv/Scripts/python.exe scripts/ai_nav_tools_smoke.py
"""
from __future__ import annotations

import hashlib
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="cloudnetp-ainav-"))
os.environ.update(
    DATABASE_URL=f"sqlite:///{(TMP / 'test.db').as_posix()}",
    STORAGE_DIR=str(TMP / "storage"),
    DB_FALLBACK_ENABLED="0",
    DB_PROBE_INTERVAL="0",
    DB_MIRROR_INTERVAL="0",
    SECRET_KEY="ai-nav-smoke",
)
sys.path.insert(0, str(ROOT))

from app import ai_service as ai  # noqa: E402
from app import node_service as ns  # noqa: E402
from app import storage  # noqa: E402
from app.db import SessionLocal, engine, ensure_schema  # noqa: E402
from app.models import Node, Share, User, UserSetting, utcnow  # noqa: E402
from app.security import hash_password  # noqa: E402

PASS = FAIL = 0


def check(label, ok, extra=""):
    global PASS, FAIL
    if ok:
        PASS += 1
        print(f"  OK   {label} {extra}")
    else:
        FAIL += 1
        print(f"  FAIL {label} {extra}")


def mk_blob(data: bytes) -> str:
    sha = hashlib.sha256(data).hexdigest()
    tmp = storage.new_tmp_path()
    tmp.write_bytes(data)
    storage.commit_tmp(tmp, sha)
    return sha


def main() -> int:
    ensure_schema(engine)
    with SessionLocal() as db:
        user = User(
            username="nav-user",
            password_hash=hash_password("Passw0rd!2024"),
            quota_bytes=100 * 1024**2,
            created_at=utcnow(),
        )
        db.add(user)
        db.commit()
        db.refresh(user)
        uid = user.id
        work = ns.create_folder(db, user, None, "工作")
        docs = ns.create_folder(db, user, work.id, "文档")
        report1 = ns.create_file(db, user, work.id, "报告.docx", mk_blob(b"one"), 3, "application/msword")
        report2 = ns.create_file(db, user, docs.id, "报告.docx", mk_blob(b"two"), 3, "application/msword")
        note = ns.create_file(db, user, None, "note.txt", mk_blob(b"note"), 4, "text/plain")
        db.commit()
        report1_id, report2_id, note_id = report1.id, report2.id, note.id
        work_id, docs_id = work.id, docs.id

    with SessionLocal() as db:
        user = db.get(User, uid)
        res = ai._run_tool(db, user, "locate_item", {"query": "报告"})
        cards = res.cards or []
        check("定位返回两张卡片", len(cards) == 2, len(cards))
        paths = sorted(c["path"] for c in cards)
        check("路径包含两级目录", paths == sorted(["工作/文档/报告.docx", "工作/报告.docx"]), paths)
        check("多结果不自动跳转", all("auto" not in c for c in cards))
        res = ai._run_tool(db, user, "locate_item", {"query": "note.txt"})
        check("单结果自动定位", res.cards and res.cards[0].get("auto") == "locate", res.cards)
        check("单结果路径正确", res.cards[0]["path"] == "note.txt", res.cards and res.cards[0]["path"])
        try:
            ai._run_tool(db, user, "locate_item", {"query": "不存在"})
            not_found = False
        except ai.ToolError as exc:
            not_found = "没找到" in str(exc)
        check("找不到返回错误", not_found)

        res = ai._run_tool(db, user, "download_item", {"query": "报告"})
        check("下载多结果两张卡片", len(res.cards or []) == 2, len(res.cards or []))
        check("下载卡片不带 auto", all("auto" not in c for c in res.cards or []))
        res = ai._run_tool(db, user, "download_item", {"query": "note.txt"})
        check("下载单文件自动开始", res.cards and res.cards[0].get("auto") == "download", res.cards)
        try:
            ai._run_tool(db, user, "download_item", {"query": "工作"})
            folder_blocked = False
        except ai.ToolError as exc:
            folder_blocked = "没找到匹配的文件" in str(exc)
        check("文件夹不直接下载", folder_blocked)

        res = ai._run_tool(db, user, "share_item", {"path": "note.txt", "extract_code": "AB12", "max_downloads": 3, "expires_days": 7}, perms={"quick": True, "theme": True})
        check("分享返回卡片", bool(res.cards) and res.cards[0]["kind"] == "share", res.cards)
        share = db.query(Share).filter(Share.user_id == uid).order_by(Share.id.desc()).first()
        check("分享落库", share is not None and share.max_downloads == 3, share.max_downloads if share else None)
        check("分享有提取码", bool(share and share.extract_code), bool(share and share.extract_code))
        try:
            ai._run_tool(db, user, "share_item", {"path": "note.txt", "extract_code": "包含中文"}, perms={"quick": True, "theme": True})
            bad_code_blocked = False
        except ai.ToolError as exc:
            bad_code_blocked = "提取码" in str(exc)
        check("非法提取码被拒", bad_code_blocked)

        res = ai._run_tool(db, user, "set_theme_mode", {"mode": "dark"}, perms={"quick": True, "theme": True})
        check("切换暗色", res.settings == {"themeMode": 1}, res.settings)
        res = ai._run_tool(db, user, "set_theme_style", {"style": "material"}, perms={"quick": True, "theme": True})
        check("切换主题风格", res.settings == {"themeStyle": "material"}, res.settings)
        res = ai._run_tool(db, user, "set_font_scale", {"scale": "large"}, perms={"quick": True, "theme": True})
        check("切换字号", res.settings == {"fontScale": 140}, res.settings)
        res = ai._run_tool(db, user, "set_language", {"language": "en-US"}, perms={"quick": True, "theme": True})
        check("切换语言", res.settings == {"language": "en-US"}, res.settings)
        res = ai._run_tool(db, user, "set_webdav", {"enabled": False}, perms={"quick": True, "theme": True})
        check("关闭 WebDAV", res.settings == {"webdavEnabled": False}, res.settings)
        row = db.get(UserSetting, uid)
        check(
            "设置落库",
            row is not None
            and row.theme_mode == 1
            and row.theme_style == "material"
            and row.font_scale == 140
            and row.language == "en-US"
            and row.webdav_enabled is False,
        )

        specs = {s["function"]["name"] for s in ai.tool_specs({"tools": True})}
        for name in ("locate_item", "download_item"):
            check(f"{name} 默认可见", name in specs)
        specs = {s["function"]["name"] for s in ai.tool_specs({"tools": True, "quickTransfer": True})}
        check("share_item 随分享与快传开放", "share_item" in specs)
        specs = {s["function"]["name"] for s in ai.tool_specs({"tools": True, "themeColor": True})}
        for name in ("set_theme_mode", "set_theme_style", "set_font_scale", "set_language", "set_webdav"):
            check(f"{name} 随修改系统设置开放", name in specs)

    check("百炼 Token Plan 预设", "bailian" in ai.PRESETS and "compatible-mode/v1" in ai.PRESETS["bailian"]["base_url"])
    check(
        "百炼 Anthropic 预设",
        "bailian_anthropic" in ai.PRESETS and "apps/anthropic" in ai.PRESETS["bailian_anthropic"]["base_url"],
    )
    check("有道 Token Plan 预设", "youdao" in ai.PRESETS and "llmgateway/api/v1" in ai.PRESETS["youdao"]["base_url"])
    check(
        "有道 Anthropic 预设",
        "youdao_anthropic" in ai.PRESETS and "llmgateway/anthropic" in ai.PRESETS["youdao_anthropic"]["base_url"],
    )
    check("有道 provider 白名单", {"youdao", "youdao_anthropic"} <= ai.PROVIDERS)
    check(
        "有道模型列表自动补 auto",
        ai._auto_model_first(["deepseek-flash"], "https://openapi.youdao.com/llmgateway/api/v1") == ["auto", "deepseek-flash"],
    )
    check("别家不补 auto", ai._auto_model_first(["gpt-4o"], "https://api.openai.com/v1") == ["gpt-4o"])
    print(f"\n===== {PASS} 通过 / {FAIL} 失败 =====")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
