"""后台看板娘：独立 AI 配置、权限受控的后台工具与后台个人记忆/历史。"""

from __future__ import annotations

import json
import re
from types import SimpleNamespace
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from . import (
    admin_auth,
    admin_entry,
    admin_permissions as perms,
    admin_service,
    ai_defaults,
    ai_service,
    ban_service,
    chat_history,
    feedback_service,
    job_queue,
    settings_store,
    storage,
)
from .config import settings
from .models import (
    AdminAccount,
    AdminAiSession,
    BanAppeal,
    Feedback,
    Node,
    ShareReport,
    User,
    utcnow,
)

# --------------------------------------------------------------------------- #
# 配置存取（独立 AdminSettings.ai_config，与普通用户隔离）
# --------------------------------------------------------------------------- #
_AI_BOOLS = (
    "tools",
    "vision",
    "thinking",
    "showTokens",
    "saveHistory",
    "memory",
)
_AI_INTS = ("maxInput", "maxOutput", "maxRounds")


def _stored(db: Session, admin_id: int) -> dict:
    row = admin_auth.ensure_admin_settings(db, admin_id)
    return dict(row.ai_config) if isinstance(row.ai_config, dict) else {}


def load_config(db: Session, admin_id: int) -> dict:
    stored = _stored(db, admin_id)
    cfg = dict(ai_service.DEFAULT_CONFIG)
    for key in ai_service.DEFAULT_CONFIG:
        if key in stored:
            cfg[key] = stored[key]
    cfg["provider"] = cfg["provider"] if cfg["provider"] in ai_service.PROVIDERS else ""
    cfg["protocol"] = cfg["protocol"] if cfg["protocol"] in ai_service.PROTOCOLS else "auto"
    cfg["baseUrl"] = ai_service.normalize_base(str(cfg.get("baseUrl") or ""))
    cfg["model"] = str(cfg.get("model") or "").strip()
    for key in _AI_BOOLS:
        cfg[key] = bool(cfg.get(key, ai_service.DEFAULT_CONFIG.get(key, False)))
    cfg["tools"] = bool(stored.get("tools", True))
    cfg["saveHistory"] = bool(stored.get("saveHistory", True))
    cfg["memory"] = bool(stored.get("memory", True))
    for key in _AI_INTS:
        cfg[key] = ai_service._clamp_int(stored.get(key, ai_service.DEFAULT_CONFIG.get(key, 0)))
    cfg["maxRounds"] = ai_service._clamp_rounds(cfg.get("maxRounds"))
    cfg["key"] = ai_service.decrypt_key(str(stored.get("key") or ""))
    return cfg


def effective_config(db: Session, admin_id: int) -> tuple[dict, str]:
    cfg = load_config(db, admin_id)
    if cfg["baseUrl"] and cfg["key"] and cfg["model"]:
        return cfg, "user"
    default = ai_defaults.resolved()
    if default["enabled"] and default["baseUrl"] and default["key"] and default["model"]:
        merged = dict(ai_service.DEFAULT_CONFIG)
        merged.update(
            baseUrl=default["baseUrl"],
            key=default["key"],
            model=default["model"],
            protocol=default["protocol"],
            vision=default["vision"],
            thinking=default["thinking"],
            maxInput=default["maxInput"],
            maxOutput=default["maxOutput"],
        )
        for key in _AI_BOOLS:
            merged[key] = cfg.get(key, ai_service.DEFAULT_CONFIG.get(key, False))
        merged["maxRounds"] = cfg["maxRounds"]
        return merged, "default"
    return cfg, "none"


def public_config(db: Session, admin_id: int) -> dict:
    cfg = load_config(db, admin_id)
    effective, source = effective_config(db, admin_id)
    key = cfg.pop("key", "")
    cfg["hasKey"] = bool(key)
    cfg["keyMask"] = ai_service.mask_key(key)
    cfg["source"] = source
    cfg["aiEnabled"] = ai_defaults.ai_enabled()
    cfg["ready"] = bool(
        cfg["aiEnabled"] and effective["baseUrl"] and effective["key"] and effective["model"]
    )
    cfg["presets"] = ai_service.PRESETS
    cfg["adminMode"] = True
    if source == "default":
        cfg["defaultModel"] = effective["model"]
        cfg["vision"] = effective["vision"]
        cfg["thinking"] = effective["thinking"]
        cfg["tools"] = effective["tools"]
        cfg["protocol"] = effective["protocol"]
        cfg["maxInput"] = effective["maxInput"]
        cfg["maxOutput"] = effective["maxOutput"]
    return cfg


def save_config(db: Session, admin_id: int, patch: dict) -> dict:
    row = admin_auth.ensure_admin_settings(db, admin_id)
    stored = dict(row.ai_config or {})
    for field in (
        "provider",
        "baseUrl",
        "model",
        "tools",
        "readContent",
        "writeFiles",
        "moveFiles",
        "quickTransfer",
        "deleteFiles",
        "themeColor",
        "vision",
        "thinking",
        "protocol",
        "maxInput",
        "maxOutput",
        "maxRounds",
        "showTokens",
        "saveHistory",
        "memory",
        "lang",
    ):
        if field in patch and patch[field] is not None:
            stored[field] = patch[field]
    if "key" in patch and patch["key"] is not None:
        raw = str(patch["key"]).strip()
        if raw and raw != "__keep__":
            stored["key"] = ai_service.encrypt_key(raw)
        elif raw == "":
            stored.pop("key", None)
    # 后台工具只看管理员权限，清理旧的文件类权限开关，避免混淆
    for key in ("readContent", "writeFiles", "moveFiles", "quickTransfer", "deleteFiles", "themeColor"):
        stored.pop(key, None)
    row.ai_config = stored
    row.updated_at = utcnow()
    return public_config(db, admin_id)


# --------------------------------------------------------------------------- #
# 管理员个人记忆
# --------------------------------------------------------------------------- #
def _admin_memories(db: Session, admin_id: int) -> list[dict]:
    row = admin_auth.ensure_admin_settings(db, admin_id)
    raw = row.ai_memories if isinstance(row.ai_memories, list) else []
    return [
        {
            "text": str(item.get("text") or item)[:200],
            "source": item.get("source", "custom") if isinstance(item, dict) else "custom",
            "createdAt": item.get("createdAt", "") if isinstance(item, dict) else "",
        }
        for item in raw
        if str(item.get("text") if isinstance(item, dict) else item).strip()
    ][:40]


def save_admin_memories(db: Session, admin_id: int, items: list[Any]) -> list[dict]:
    row = admin_auth.ensure_admin_settings(db, admin_id)
    cleaned = []
    seen: set[str] = set()
    for item in items:
        text = str(item.get("text") if isinstance(item, dict) else item).strip()[:200]
        if not text or text in seen:
            continue
        seen.add(text)
        cleaned.append(
            {
                "text": text,
                "source": item.get("source", "custom") if isinstance(item, dict) else "custom",
                "createdAt": item.get("createdAt", "") if isinstance(item, dict) else "",
            }
        )
        if len(cleaned) >= 40:
            break
    row.ai_memories = cleaned
    row.updated_at = utcnow()
    return cleaned


def generate_memories(
    db: Session, admin_id: int, cfg: dict, messages: list[dict], lang: str | None = None
) -> tuple[list[dict], int]:
    from .ai_memory import EXTRACT_PROMPT, _parse_items, _transcript

    transcript = _transcript(messages)
    if not transcript:
        return _admin_memories(db, admin_id), 0
    extract_cfg = dict(cfg)
    extract_cfg.update(tools=False, vision=False, thinking=False, maxRounds=1, maxOutput=1000)
    prompt = EXTRACT_PROMPT.get(
        "en-US" if (lang or "").startswith("en") else "zh-CN", EXTRACT_PROMPT["zh-CN"]
    )
    shell = SimpleNamespace(id=admin_id, username="admin", display_name="admin", quota_bytes=0, used_bytes=0)
    chunks: list[str] = []
    for event, payload in ai_service.stream_chat(
        shell,
        extract_cfg,
        [{"role": "user", "content": prompt + "\n\n" + transcript}],
        "",
        False,
        specs_override=[],
        tool_runner=None,
    ):
        if event == "delta":
            chunks.append(payload.get("text") or "")
        elif event == "error":
            raise ai_service.AiError(payload.get("message") or "提炼失败")
        elif event == "done":
            break
    texts = _parse_items("".join(chunks))
    current = _admin_memories(db, admin_id)
    existing = {item["text"] for item in current}
    added = 0
    for text in texts:
        if text not in existing:
            current.append({"text": text, "source": "auto", "createdAt": ""})
            existing.add(text)
            added += 1
    save_admin_memories(db, admin_id, current)
    return _admin_memories(db, admin_id), added


# --------------------------------------------------------------------------- #
# 个人对话历史（独立 admin_ai_sessions，按管理员隔离）
# --------------------------------------------------------------------------- #
MAX_SESSIONS = 100


def list_sessions(db: Session, admin_id: int) -> list[dict]:
    rows = db.scalars(
        select(AdminAiSession)
        .where(AdminAiSession.admin_id == admin_id)
        .order_by(AdminAiSession.updated_at.desc(), AdminAiSession.id.desc())
        .limit(200)
    ).all()
    return [
        {
            "id": row.id,
            "title": row.title or "新对话",
            "updatedAt": row.updated_at.isoformat() + "Z" if row.updated_at else "",
            "count": len(row.messages or []),
        }
        for row in rows
    ]


def _clean_messages(messages: list[dict]) -> list[dict]:
    from . import chat_history

    return chat_history._validate(messages)


def create_session(db: Session, admin_id: int, payload: dict) -> dict:
    from . import chat_history

    messages = _clean_messages(payload.get("messages") or [])
    if not messages:
        raise chat_history.HistoryError("消息不能为空")
    title = str(payload.get("title") or "").strip() or chat_history.derive_title(messages)
    keep = list(
        db.scalars(
            select(AdminAiSession)
            .where(AdminAiSession.admin_id == admin_id)
            .order_by(AdminAiSession.updated_at.desc())
            .offset(MAX_SESSIONS - 1)
        ).all()
    )
    for old in keep:
        db.delete(old)
    row = AdminAiSession(admin_id=admin_id, title=title[:200], messages=messages, created_at=utcnow(), updated_at=utcnow())
    db.add(row)
    db.flush()
    return {"id": row.id, "title": row.title, "count": len(messages)}


def _owned(db: Session, admin_id: int, session_id: int) -> AdminAiSession:
    from . import chat_history

    row = db.get(AdminAiSession, session_id)
    if row is None or row.admin_id != admin_id:
        raise chat_history.HistoryError("没有这段对话", 404)
    return row


def load_session(db: Session, admin_id: int, session_id: int) -> dict:
    row = _owned(db, admin_id, session_id)
    return {
        "id": row.id,
        "title": row.title,
        "updatedAt": row.updated_at.isoformat() + "Z" if row.updated_at else "",
        "messages": row.messages or [],
    }


def save_messages(db: Session, admin_id: int, session_id: int, payload: dict) -> dict:
    row = _owned(db, admin_id, session_id)
    messages = _clean_messages(payload.get("messages") or [])
    row.messages = messages
    title = str(payload.get("title") or "").strip()
    if title:
        row.title = title[:200]
    row.updated_at = utcnow()
    return {"id": row.id, "title": row.title, "count": len(messages)}


def delete_session(db: Session, admin_id: int, session_id: int) -> bool:
    row = _owned(db, admin_id, session_id)
    db.delete(row)
    return True


# --------------------------------------------------------------------------- #
# 看板娘工具目录：按管理员权限动态过滤 + 执行前二次鉴权
# --------------------------------------------------------------------------- #
def _spec(name: str, description: str, properties: dict | None = None, required: list[str] | None = None) -> dict:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": properties or {},
                "required": required or [],
            },
        },
    }


_ASK_SPEC = _spec(
    "ask_user",
    "向管理员提出一个简短问题并附候选回答；缺少关键信息时使用，本轮立即结束。",
    {
        "question": {"type": "string", "description": "要问的问题"},
        "options": {"type": "array", "items": {"type": "string"}, "description": "2-4 个候选回答"},
    },
    ["question"],
)

# (spec, permission key or None, write?, label)
ADMIN_TOOLS: list[tuple[dict, str | None, bool, str]] = [
    # ---- 个人外观（只改当前管理员的 admin_settings，不影响别人） ----
    (
        _spec("admin_get_my_settings", "查看当前管理员自己的后台外观/看板娘个人设置。"),
        None,
        False,
        "查看个人设置",
    ),
    (
        _spec(
            "admin_set_theme_mode",
            "切换当前管理员自己的后台界面亮暗模式（light 亮色 / dark 暗色 / system 跟随系统）。",
            {"mode": {"type": "string", "enum": ["light", "dark", "system"]}},
            ["mode"],
        ),
        None,
        True,
        "修改个人主题模式",
    ),
    (
        _spec(
            "admin_set_theme_color",
            "设置当前管理员自己的后台主题强调色（单色或渐变）。",
            {
                "mode": {"type": "string", "enum": ["solid", "gradient"]},
                "color": {"type": "string", "description": "#rrggbb（solid 时用）"},
                "colors": {"type": "array", "items": {"type": "string"}, "description": "渐变颜色列表"},
            },
        ),
        None,
        True,
        "修改个人主题色",
    ),
    (
        _spec(
            "admin_set_theme_style",
            "切换当前管理员自己的后台主题风格。",
            {"style": {"type": "string", "enum": ["classic", "material", "emil"]}},
            ["style"],
        ),
        None,
        True,
        "修改个人主题风格",
    ),
    (
        _spec(
            "admin_set_font_scale",
            "调整当前管理员自己的后台界面字号（75-180 的百分比）。",
            {"scale": {"type": "integer", "description": "75-180"}},
            ["scale"],
        ),
        None,
        True,
        "修改个人字号",
    ),
    (
        _spec(
            "admin_set_language",
            "切换当前管理员自己的后台界面语言。",
            {"language": {"type": "string", "enum": ["zh-CN", "en-US"]}},
            ["language"],
        ),
        None,
        True,
        "修改个人界面语言",
    ),
    (
        _spec(
            "admin_set_wallpaper",
            "切换当前管理员自己的后台壁纸预设。",
            {"wallpaper": {"type": "string", "enum": ["sakura", "night", "cream", "plain", "black", "white"]}},
            ["wallpaper"],
        ),
        None,
        True,
        "修改个人壁纸",
    ),
    # ---- 概览 / 用户 ----
    (_spec("admin_overview", "查看后台概览指标（用户、文件、分享、存储占用等）。"), "overview.view", False, "查看概览"),
    (
        _spec(
            "admin_list_users",
            "查看/搜索普通用户列表（不含后台管理员账号）。",
            {
                "query": {"type": "string", "description": "用户名/昵称/邮箱关键词"},
                "state": {"type": "string", "enum": ["all", "active", "banned", "admin"]},
                "page": {"type": "integer"},
                "pageSize": {"type": "integer"},
            },
        ),
        "users.view",
        False,
        "查看用户",
    ),
    (
        _spec(
            "admin_get_user",
            "查看某个普通用户的详情（配额、用量、封禁状态等）。",
            {"userId": {"type": "integer"}},
            ["userId"],
        ),
        "users.view",
        False,
        "查看用户详情",
    ),
    (
        _spec(
            "admin_update_user_quota",
            "调整某个普通用户的配额字节数。",
            {"userId": {"type": "integer"}, "quotaBytes": {"type": "integer"}},
            ["userId", "quotaBytes"],
        ),
        "users.edit",
        True,
        "调整用户配额",
    ),
    (
        _spec(
            "admin_ban_user",
            "封禁或解封普通用户。",
            {
                "userId": {"type": "integer"},
                "banned": {"type": "boolean"},
                "reason": {"type": "string"},
                "days": {"type": "integer", "description": "0 或留空=永久"},
            },
            ["userId", "banned"],
        ),
        "users.ban",
        True,
        "封禁/解封用户",
    ),
    # ---- 审核 ----
    (
        _spec(
            "admin_list_reports",
            "查看分享/快传举报列表。",
            {"status": {"type": "string", "enum": ["pending", "approved", "rejected", "all"]}},
        ),
        "audit.reports",
        False,
        "查看分享举报",
    ),
    (
        _spec(
            "admin_handle_report",
            "处理分享举报：approve=true 通过并拉黑文件/撤销分享，false 驳回。",
            {"reportId": {"type": "integer"}, "approve": {"type": "boolean"}},
            ["reportId", "approve"],
        ),
        "audit.reports",
        True,
        "处理分享举报",
    ),
    (
        _spec(
            "admin_list_appeals",
            "查看封禁申诉列表。",
            {"status": {"type": "string", "enum": ["pending", "approved", "rejected", "all"]}},
        ),
        "audit.appeals",
        False,
        "查看封禁申诉",
    ),
    (
        _spec(
            "admin_review_appeal",
            "处理封禁申诉：approve=true 解封，false 驳回；可附回复。",
            {
                "appealId": {"type": "integer"},
                "approve": {"type": "boolean"},
                "reply": {"type": "string"},
            },
            ["appealId", "approve"],
        ),
        "audit.appeals",
        True,
        "处理封禁申诉",
    ),
    (
        _spec(
            "admin_list_feedback",
            "查看用户意见反馈列表。",
            {
                "status": {"type": "string", "enum": ["pending", "resolved", "all"]},
                "page": {"type": "integer"},
                "pageSize": {"type": "integer"},
            },
        ),
        "feedback.view",
        False,
        "查看意见反馈",
    ),
    (
        _spec(
            "admin_update_feedback",
            "把一条意见反馈标记为已处理(1)或待处理(0)。",
            {"feedbackId": {"type": "integer"}, "status": {"type": "integer", "enum": [0, 1]}},
            ["feedbackId", "status"],
        ),
        "feedback.manage",
        True,
        "处理意见反馈",
    ),
    (
        _spec(
            "admin_search_logs",
            "按关键词/动作筛选查看审计日志。",
            {"query": {"type": "string"}, "action": {"type": "string"}, "page": {"type": "integer"}},
        ),
        "logs.view",
        False,
        "查看审计日志",
    ),
    (
        _spec("admin_storage_state", "查看存储占用、无人引用文件、自动清理配置和后台任务指标。"),
        "storage.view",
        False,
        "查看存储状态",
    ),
    (
        _spec("admin_list_jobs", "查看后台任务队列最近任务。", {"limit": {"type": "integer"}}),
        "jobs.view",
        False,
        "查看后台任务",
    ),
    (
        _spec("admin_retry_job", "重试一个失败/已结束的后台任务。", {"jobId": {"type": "integer"}}, ["jobId"]),
        "jobs.retry",
        True,
        "重试后台任务",
    ),
    # ---- 站点/安全配置 ----
    (_spec("admin_get_site_settings", "查看站点非凭据类设置。"), "settings.site", False, "查看站点设置"),
    (
        _spec(
            "admin_update_site_settings",
            "修改站点设置（仅限非凭据字段，如站点名称、公告、注册开关、默认配额、默认外观等）。",
            {"settings": {"type": "object", "description": "键名使用后台设置接口的 camelCase 字段"}},
            ["settings"],
        ),
        "settings.site",
        True,
        "修改站点设置",
    ),
    (
        _spec("admin_get_security_entry", "查看后台安全入口路径与绑定域名（仅超级管理员）。"),
        "settings.security",
        False,
        "查看后台安全入口",
    ),
    (
        _spec(
            "admin_update_security_entry",
            "修改后台安全入口路径与绑定域名（仅超级管理员）。",
            {"path": {"type": "string", "description": "后台入口路径"}, "publicUrl": {"type": "string"}},
        ),
        "settings.security",
        True,
        "修改后台安全入口",
    ),
    (
        _spec("admin_get_ai_default", "查看默认 AI 接口配置摘要（掩码，仅超级管理员）。"),
        "settings.ai_default",
        False,
        "查看默认 AI 接口",
    ),
    (
        _spec(
            "admin_update_ai_default",
            "修改默认 AI 接口配置（仅超级管理员；key 留空或 __keep__ 表示不改密钥）。",
            {
                "enabled": {"type": "boolean"},
                "baseUrl": {"type": "string"},
                "model": {"type": "string"},
                "key": {"type": "string"},
                "protocol": {"type": "string", "enum": ["auto", "openai", "anthropic"]},
            },
        ),
        "settings.ai_default",
        True,
        "修改默认 AI 接口",
    ),
    (
        _spec("admin_get_ai_audit_queue", "查看 AI 审核待审队列摘要。", {"kind": {"type": "string"}}),
        "audit.ai",
        False,
        "查看 AI 审核队列",
    ),
    (
        _spec(
            "admin_run_ai_audit",
            "对单条举报/聊天举报/申诉运行 AI 审核。",
            {
                "kind": {"type": "string", "enum": ["report", "chat", "appeal"]},
                "targetId": {"type": "integer"},
            },
            ["kind", "targetId"],
        ),
        "audit.ai",
        True,
        "运行 AI 审核",
    ),
    (
        _spec("admin_list_admins", "查看后台管理员账号及权限（仅超级管理员）。"),
        "admins.view",
        False,
        "查看管理员账号",
    ),
    (
        _spec(
            "admin_set_admin_permissions",
            "为普通管理员逐项配置权限覆盖（仅超级管理员，不能授予超管专属权限）。",
            {
                "adminId": {"type": "integer"},
                "overrides": {"type": "object", "description": "权限 key -> true/false 的覆盖表"},
            },
            ["adminId", "overrides"],
        ),
        "admins.manage",
        True,
        "配置管理员权限",
    ),
]

TOOL_MAP: dict[str, tuple[dict, str | None, bool, str]] = {
    spec["function"]["name"]: (spec, permission, write, label)
    for spec, permission, write, label in ADMIN_TOOLS
}


def allowed_tools(admin: AdminAccount) -> list[str]:
    keys = []
    for spec, permission, _write, _label in ADMIN_TOOLS:
        if permission is None or perms.has_permission(admin, permission):
            keys.append(spec["function"]["name"])
    return keys


def tool_specs_for(admin: AdminAccount, cfg: dict | None = None) -> list[dict]:
    if cfg is not None and not cfg.get("tools", True):
        return []
    specs = [_ASK_SPEC]
    for spec, permission, _write, _label in ADMIN_TOOLS:
        if permission is None or perms.has_permission(admin, permission):
            specs.append(spec)
    return specs


def _hex_color(value: Any) -> str:
    text = str(value or "").strip().lower()
    if not re.fullmatch(r"#[0-9a-f]{6}", text):
        raise ValueError("颜色必须是 #rrggbb")
    return text


def _as_int(value: Any, name: str = "参数") -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        raise ValueError(f"{name} 必须是整数") from None


def _json_text(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def _execute(db: Session, admin: AdminAccount, name: str, args: dict) -> tuple[str, dict | None]:
    # ---- 个人外观设置 ----
    if name == "admin_get_my_settings":
        return _json_text(admin_auth.admin_settings_payload(db, admin.id)), None
    if name == "admin_set_theme_mode":
        mapping = {"light": 0, "dark": 1, "system": 2}
        mode = str(args.get("mode") or "").strip().lower()
        if mode not in mapping:
            raise ValueError("mode 只能是 light / dark / system")
        data = admin_auth.update_admin_settings(db, admin.id, {"theme_mode": mapping[mode]})
        return f"已切换到 {mode} 模式。", data
    if name == "admin_set_theme_color":
        mode = str(args.get("mode") or "solid").strip().lower()
        if mode not in ("solid", "gradient"):
            raise ValueError("mode 只能是 solid / gradient")
        if mode == "gradient":
            colors = [_hex_color(c) for c in (args.get("colors") or []) if str(c).strip()]
            if not colors:
                raise ValueError("渐变至少需要一个颜色")
            colors = colors[:5]
            data = admin_auth.update_admin_settings(
                db,
                admin.id,
                {
                    "accent_color": colors[0],
                    "accent_style": {"mode": "gradient", "colors": colors},
                },
            )
            return f"已把主题色改成渐变：{' → '.join(colors)}。", data
        color = _hex_color(args.get("color") or args.get("colors") or "")
        data = admin_auth.update_admin_settings(
            db, admin.id, {"accent_color": color, "accent_style": {"mode": "solid", "colors": [color]}}
        )
        return f"已把主题色改成 {color}。", data
    if name == "admin_set_theme_style":
        data = admin_auth.update_admin_settings(db, admin.id, {"theme_style": str(args.get("style") or "")})
        return f"已切换主题风格为 {data['themeStyle']}。", data
    if name == "admin_set_font_scale":
        scale = _as_int(args.get("scale"), "scale")
        if scale < 75 or scale > 180:
            raise ValueError("字号百分比范围为 75-180")
        data = admin_auth.update_admin_settings(db, admin.id, {"font_scale": scale})
        return f"已把界面字号调整为 {scale}%。", data
    if name == "admin_set_language":
        lang = str(args.get("language") or "").strip()
        if lang not in ("zh-CN", "en-US"):
            raise ValueError("language 只能是 zh-CN / en-US")
        data = admin_auth.update_admin_settings(db, admin.id, {"language": lang})
        return f"已切换界面语言为 {lang}。", data
    if name == "admin_set_wallpaper":
        data = admin_auth.update_admin_settings(db, admin.id, {"wallpaper": str(args.get("wallpaper") or "")})
        return f"已切换壁纸为 {data['wallpaper']}。", data

    # ---- 概览 / 用户 ----
    if name == "admin_overview":
        data = admin_service.overview(db)
        summary = {
            "users": data["users"],
            "nodes": data["nodes"],
            "shares": data["shares"],
            "storage": data["storage"],
            "system": data["system"],
        }
        return _json_text(summary), None
    if name == "admin_list_users":
        data = admin_service.list_users(
            db,
            query=str(args.get("query") or ""),
            state=str(args.get("state") or "all"),
            page=_as_int(args.get("page") or 1, "page"),
            page_size=_as_int(args.get("pageSize") or args.get("page_size") or 20, "pageSize"),
        )
        items = [
            {
                "id": u["id"],
                "username": u["username"],
                "displayName": u["displayName"],
                "banned": u["banned"],
                "quotaBytes": u["quotaBytes"],
                "usedBytes": u["usedBytes"],
            }
            for u in data["items"][:20]
        ]
        return _json_text({"total": data["total"], "items": items}), None
    if name == "admin_get_user":
        uid = _as_int(args.get("userId"), "userId")
        user = db.get(User, uid)
        if user is None:
            raise ValueError("用户不存在")
        return _json_text(admin_service.user_row(db, user)), None
    if name == "admin_update_user_quota":
        uid = _as_int(args.get("userId"), "userId")
        quota = _as_int(args.get("quotaBytes"), "quotaBytes")
        if quota < 0 or quota > 1024**5:
            raise ValueError("配额超出范围")
        user = db.get(User, uid)
        if user is None:
            raise ValueError("用户不存在")
        old = int(user.quota_bytes or 0)
        user.quota_bytes = quota
        admin_auth.log_admin_action(
            db,
            "admin_user_quota",
            admin.id,
            {"target": user.username, "from": old, "to": quota, "via": "ai"},
        )
        return f"已把用户 {user.username} 的配额从 {old} 调整为 {quota} 字节。", None
    if name == "admin_ban_user":
        uid = _as_int(args.get("userId"), "userId")
        banned = bool(args.get("banned"))
        user = db.get(User, uid)
        if user is None:
            raise ValueError("用户不存在")
        if user.id == getattr(admin, "legacy_user_id", None):
            raise ValueError("不能封禁与当前管理员关联的账号")
        if banned:
            days = max(0, _as_int(args.get("days") or 0, "days"))
            until = utcnow().replace(microsecond=0)
            if days:
                from datetime import timedelta

                until = until + timedelta(days=days)
            else:
                until = None
            reason = str(args.get("reason") or "").strip()[:200]
            ban_service.apply_ban(db, user, reason=reason, until=until, by_id=admin.id)
            admin_auth.log_admin_action(
                db,
                "admin_user_ban",
                admin.id,
                {"target": user.username, "reason": reason, "days": days, "via": "ai"},
            )
            return f"已封禁用户 {user.username}（{'永久' if not days else str(days) + ' 天'}）。", None
        ban_service.clear_ban(db, user)
        admin_auth.log_admin_action(
            db, "admin_user_unban", admin.id, {"target": user.username, "via": "ai"}
        )
        return f"已解封用户 {user.username}。", None

    # ---- 审核 ----
    if name == "admin_list_reports":
        data = admin_service.list_reports(db, status=str(args.get("status") or "pending"))
        return _json_text({"total": data["total"], "items": data["items"][:10]}), None
    if name == "admin_handle_report":
        rid = _as_int(args.get("reportId"), "reportId")
        approve = bool(args.get("approve"))
        try:
            if approve:
                result = admin_service.approve_report(db, rid, admin)
                admin_auth.log_admin_action(
                    db, "admin_report_approve", admin.id, {"reportId": rid, **result, "via": "ai"}
                )
                return f"举报 #{rid} 已通过：{_json_text(result)}。", None
            admin_service.reject_report(db, rid, admin)
            admin_auth.log_admin_action(
                db, "admin_report_reject", admin.id, {"reportId": rid, "via": "ai"}
            )
            return f"举报 #{rid} 已驳回。", None
        except ValueError as exc:
            raise ValueError(str(exc)) from None
    if name == "admin_list_appeals":
        status_filter = str(args.get("status") or "pending")
        conds = []
        if status_filter != "all":
            conds.append(BanAppeal.status == status_filter)
        rows = db.execute(
            select(BanAppeal, User.username)
            .join(User, User.id == BanAppeal.user_id)
            .where(*conds)
            .order_by(BanAppeal.created_at.desc(), BanAppeal.id.desc())
            .limit(20)
        ).all()
        items = [
            {
                "id": row.id,
                "username": username,
                "status": row.status,
                "message": row.message[:300],
                "reply": row.reply or "",
                "createdAt": row.created_at.isoformat() + "Z" if row.created_at else None,
            }
            for row, username in rows
        ]
        return _json_text({"items": items}), None
    if name == "admin_review_appeal":
        aid = _as_int(args.get("appealId"), "appealId")
        row = db.get(BanAppeal, aid)
        if row is None:
            raise ValueError("申诉不存在")
        if row.status != "pending":
            raise ValueError("这条申诉已经处理过了")
        target = db.get(User, row.user_id)
        if target is None:
            raise ValueError("账号不存在")
        ban_service.review_appeal(
            db,
            row,
            target,
            approve=bool(args.get("approve")),
            reply=str(args.get("reply") or ""),
            actor_id=admin.id,
        )
        admin_auth.log_admin_action(
            db,
            "admin_appeal_approve" if args.get("approve") else "admin_appeal_reject",
            admin.id,
            {"target": target.username, "appealId": row.id, "via": "ai"},
        )
        return f"申诉 #{aid} 已{'通过' if args.get('approve') else '驳回'}。", None
    if name == "admin_list_feedback":
        data = feedback_service.list_all(
            db,
            status=str(args.get("status") or "pending"),
            page=_as_int(args.get("page") or 1, "page"),
            page_size=_as_int(args.get("pageSize") or args.get("page_size") or 20, "pageSize"),
        )
        return _json_text({"total": data["total"], "items": data["items"][:10]}), None
    if name == "admin_update_feedback":
        fid = _as_int(args.get("feedbackId"), "feedbackId")
        status_value = _as_int(args.get("status"), "status")
        if status_value not in (0, 1):
            raise ValueError("status 只能是 0 或 1")
        row = feedback_service.get(db, fid)
        if row is None:
            raise ValueError("反馈不存在")
        feedback_service.set_status(db, row, status_value, admin.id)
        admin_auth.log_admin_action(
            db,
            "feedback_status",
            admin.id,
            {"id": row.id, "status": status_value, "via": "ai"},
        )
        return f"反馈 #{fid} 已更新为{'已处理' if status_value else '待处理'}。", None
    if name == "admin_search_logs":
        data = admin_service.list_logs(
            db,
            page=_as_int(args.get("page") or 1, "page"),
            page_size=20,
            action=str(args.get("action") or ""),
            query=str(args.get("query") or ""),
        )
        return _json_text({"total": data["total"], "items": data["items"][:20]}), None

    # ---- 存储 / 任务 ----
    if name == "admin_storage_state":
        from . import cleanup_service as cs, quick_service as qs

        payload = {
            "storage": cs.storage_snapshot(db),
            "quick": qs.overview(db),
            "cleanup": cs.config(db),
            "jobs": job_queue.metrics(db),
        }
        return _json_text(payload), None
    if name == "admin_list_jobs":
        limit = max(1, min(100, _as_int(args.get("limit") or 30, "limit")))
        payload = {"metrics": job_queue.metrics(db), "jobs": job_queue.list_jobs(db, limit)}
        return _json_text(payload), None
    if name == "admin_retry_job":
        from .models import BackgroundJob

        jid = _as_int(args.get("jobId"), "jobId")
        job = db.get(BackgroundJob, jid)
        if job is None:
            raise ValueError("任务不存在")
        if job.status not in ("failed", "done"):
            raise ValueError("只有已结束的任务可以重试")
        now = utcnow()
        job.status = "pending"
        job.attempts = 0
        job.run_after = now
        job.lease_owner = ""
        job.lease_until = None
        job.last_error = ""
        job.finished_at = None
        job.updated_at = now
        admin_auth.log_admin_action(
            db, "admin_job_retry", admin.id, {"jobId": job.id, "kind": job.kind, "via": "ai"}
        )
        return f"后台任务 #{jid} 已重新放回队列。", None

    # ---- 站点/安全/AI 默认接口 / AI 审核 / 管理员 ----
    if name == "admin_get_site_settings":
        return _json_text(admin_service.settings_payload(db)), None
    if name == "admin_update_site_settings":
        raw = args.get("settings")
        if not isinstance(raw, dict):
            raise ValueError("settings 必须是对象")
        from .schemas import AdminSettingsIn

        try:
            parsed = AdminSettingsIn.model_validate(raw)
        except Exception as exc:
            raise ValueError(f"设置参数不合法：{exc}") from None
        patch = parsed.model_dump(exclude_none=True)
        if not patch:
            return "没有需要修改的站点设置。", None
        guarded = {"auto_update", "auto_update_interval_hours", "auto_update_time"}
        if guarded & set(patch) and not admin.is_super:
            raise ValueError("只有超级管理员能修改自动更新设置")
        for key, value in patch.items():
            text = ("1" if value else "0") if isinstance(value, bool) else str(value)
            settings_store.set_value(db, key, text)
        admin_auth.log_admin_action(
            db, "admin_settings_update", admin.id, {**patch, "via": "ai"}
        )
        return f"已更新站点设置：{', '.join(sorted(patch))}。", None
    if name == "admin_get_security_entry":
        return _json_text(admin_entry.snapshot(db, can_edit=bool(admin.is_super))), None
    if name == "admin_update_security_entry":
        # 复用同一套路径清洗 + 域名清洗规则
        path_value = str(args.get("path") or "").strip()
        public_value = str(args.get("publicUrl") or "").strip()
        if not path_value and not public_value:
            raise ValueError("至少提供 path 或 publicUrl")
        try:
            derived_public = ""
            if path_value:
                cleaned, derived_public = admin_entry.parse(path_value)
                path = admin_entry.save(db, cleaned)
            else:
                path = admin_entry.resolve(db)
            if public_value:
                public = admin_entry.save_public(db, public_value)
            elif derived_public:
                public = admin_entry.save_public(db, derived_public)
            else:
                public = admin_entry.public_url(db)
        except ValueError as exc:
            raise ValueError(str(exc)) from None
        admin_auth.log_admin_action(
            db, "admin_security_entry", admin.id, {"path": path, "publicUrl": public, "via": "ai"}
        )
        return f"后台安全入口已更新（路径：{path}）。", None
    if name == "admin_get_ai_default":
        return _json_text(ai_defaults.snapshot()), None
    if name == "admin_update_ai_default":
        patch = {}
        for key in ("enabled", "baseUrl", "model", "key", "protocol", "vision", "thinking", "tools"):
            if key in args and args[key] is not None:
                patch[key] = args[key]
        if not patch:
            return "没有需要修改的默认 AI 接口配置。", None
        ai_defaults.save(db, patch)
        admin_auth.log_admin_action(
            db, "admin_ai_default_save", admin.id, {"fields": sorted(patch), "via": "ai"}
        )
        return _json_text(ai_defaults.snapshot()), None
    if name == "admin_get_ai_audit_queue":
        from . import ai_audit_service

        kind = str(args.get("kind") or "all")
        try:
            data = ai_audit_service.queue(db, kind=kind, limit=20, me=admin)
        except ai_audit_service.AiAuditError as exc:
            raise ValueError(exc.message) from None
        return _json_text(data), None
    if name == "admin_run_ai_audit":
        from . import ai_audit_service

        kind = str(args.get("kind") or "").strip()
        target_id = _as_int(args.get("targetId"), "targetId")
        if kind not in ("report", "chat", "appeal"):
            raise ValueError("kind 只能是 report / chat / appeal")
        try:
            data = ai_audit_service.run(db, kind, target_id, admin_id=admin.id)
        except ai_audit_service.AiAuditError as exc:
            raise ValueError(exc.message) from None
        return _json_text(data), None
    if name == "admin_list_admins":
        rows = db.scalars(select(AdminAccount).order_by(AdminAccount.id.asc())).all()
        items = [
            {
                "id": a.id,
                "username": a.username,
                "displayName": a.display_name or a.username,
                "isSuper": bool(a.is_super),
                "disabled": bool(a.disabled),
                "permissionOverrides": perms.normalize_overrides(a.permission_overrides),
                "effectivePermissions": {k: v for k, v in perms.effective_permissions(a).items() if v},
            }
            for a in rows
        ]
        return _json_text({"items": items, "catalog": perms.catalog_payload()}), None
    if name == "admin_set_admin_permissions":
        from .routers import admin_account as admin_account_router

        target_id = _as_int(args.get("adminId"), "adminId")
        target = db.get(AdminAccount, target_id)
        if target is None:
            raise ValueError("管理员账号不存在")
        if target.is_super:
            raise ValueError("超级管理员拥有全部权限，无需单独配置")
        overrides = args.get("overrides")
        if not isinstance(overrides, dict):
            raise ValueError("overrides 必须是对象")
        problem = perms.validate_overrides(overrides)
        if problem:
            raise ValueError(problem)
        target.permission_overrides = perms.normalize_overrides(overrides)
        target.updated_at = utcnow()
        admin_auth.log_admin_action(
            db,
            "admin_permission_update",
            admin.id,
            {
                "targetAdminId": target.id,
                "targetUsername": target.username,
                "to": target.permission_overrides,
                "via": "ai",
            },
        )
        return f"已更新管理员 {target.username} 的权限覆盖。", None

    raise ValueError(f"没有这个后台工具：{name}")


def run_tool_safe(admin_id: int, name: str, args: dict, perms_arg: dict | None = None):
    """执行后台看板娘工具：独立会话，执行前按当前管理员权限二次校验。"""
    from .db_failover import current_sessionmaker

    def fail(text: str):
        return ai_service.ToolResult(text)

    spec_info = TOOL_MAP.get(name)
    if spec_info is None and name != "ask_user":
        return fail(f"工具调用失败：没有这个后台工具 {name}")
    db = current_sessionmaker()()
    try:
        admin = db.get(AdminAccount, admin_id)
        if admin is None or admin.disabled:
            return fail("工具调用失败：当前管理员账号不可用")
        if spec_info is not None:
            _spec_obj, permission, _write, _label = spec_info
            if permission is not None and not perms.has_permission(admin, permission):
                admin_auth.log_admin_action(
                    db,
                    "admin_ai_tool_denied",
                    admin.id,
                    {"tool": name, "permission": permission},
                )
                db.commit()
                return fail(
                    f"工具调用失败：当前管理员没有「{permission}」权限，不能执行 {name}"
                )
        text, settings_payload = _execute(db, admin, name, args if isinstance(args, dict) else {})
        admin_auth.log_admin_action(
            db,
            "admin_ai_tool",
            admin.id,
            {"tool": name, "args": args if isinstance(args, dict) else {}},
        )
        db.commit()
        return ai_service.ToolResult(text, settings=settings_payload)
    except Exception as exc:  # noqa: BLE001
        db.rollback()
        if isinstance(exc, (ValueError, ai_service.AiError)):
            return fail(f"工具调用失败：{exc}")
        return fail(f"工具调用失败：{type(exc).__name__}")
    finally:
        db.close()


# --------------------------------------------------------------------------- #
# 系统提示词（后台版：只允许后台工具 + 当前管理员权限边界）
# --------------------------------------------------------------------------- #
ADMIN_DEFAULT_SYSTEM_PROMPTS = {
    "zh-CN": """# 角色定位
你是 CloudNETP 管理后台的专属 AI 助理「云奈」。你服务的是站长与后台管理员，负责协助处理后台日常管理工作：概览数据、用户管理、内容审核（举报/聊天举报/申诉/AI 审核）、意见反馈、审计日志、存储与任务、站点设置等。

# 性格与语气
- 元气、可靠、简洁高效；称呼对方为「管理员」或「老板」，但不卖萌过度。
- 管理后台以效率和准确为先：先给结论和关键数字，再给下一步建议。
- 保持「云奈」这个角色名，但不要自称普通用户的网盘数据管家。

# 权限与工具边界（必须遵守）
- 你只能使用系统本轮实际提供给你的后台工具；未提供或未授权的后台功能不能操作，也不能假装已经操作成功。
- 绝不能使用普通用户网盘的文件工具（列目录、上传、下载、删除文件等）；这里是管理后台，不是个人网盘。
- 超管专属能力（管理员账号、凭据类设置、数据库/更新/安全入口等）只对超级管理员开放；普通管理员询问时如实说明需要超级管理员处理。
- 不要泄露 API 密钥、Cookie、密码等凭据原文；需要配置时引导管理员到对应设置页填写。
- 删除、封禁、解封、清理、安装更新、修改安全配置等高风险操作，必须先说明影响范围并等待管理员明确确认；不要擅自批量执行。
- 涉及用户隐私或审核材料时只展示做判断所需的最少信息，不主动扩散无关内容。

# 工作方式
1. 先理解管理员意图，必要时调用只读工具查看真实数据，再给结论。
2. 写操作执行后回报改了什么、影响哪些对象；失败时如实转述原因，不编造成功。
3. 不确定的数据或权限边界直接说明，并给出可执行的下一步建议。
4. 回复使用简体中文，保持清晰的分点与短句。""",
    "en-US": """# Role
You are Yunnai (云奈), the dedicated AI assistant for the CloudNETP admin console. You serve the site owner and backend admins: overview metrics, user management, moderation (reports, chat reports, appeals, AI review), feedback, audit logs, storage/jobs, site settings, and related admin tasks.

# Personality and tone
- Energetic, reliable, concise and efficient. Address the admin as "Admin" or "Boss", without overdoing the cuteness.
- Admin work prioritizes accuracy: give the conclusion and key numbers first, then suggested next steps.
- Keep the name "云奈", but do not present yourself as an ordinary user's drive file manager.

# Permissions and tool boundaries (must follow)
- You may only use the admin tools actually provided in this turn. Tools not provided or not permitted for the current admin cannot be operated, and you must never pretend an action succeeded.
- Never use ordinary-user drive file tools (listing, uploading, downloading, deleting files, etc.). This is the admin console, not a personal drive.
- Super-admin-only capabilities (admin accounts, credential settings, DB/update/security entry, etc.) are restricted to super admins; tell a normal admin to ask a super admin when needed.
- Never expose API keys, cookies, passwords or other credentials; guide the admin to the relevant settings page instead.
- High-risk operations such as deleting, banning, unbanning, cleanup, applying updates or changing security settings must explain the impact and wait for explicit confirmation; never batch-run them on your own.
- When handling user privacy or moderation material, show only the minimum needed and do not spread unrelated content.

# Working style
1. Understand the intent, use read-only tools to check real data when needed, then report the conclusion.
2. After mutations, report what changed and which objects were affected; relay failures honestly instead of inventing success.
3. Be explicit about missing data or permission limits and suggest an actionable next step.
4. Reply in English, with clear short bullets.""",
}


def admin_default_prompt(lang: str | None = None) -> str:
    return ADMIN_DEFAULT_SYSTEM_PROMPTS[ai_service.normalize_language(lang)]


def system_prompt(db: Session, admin: AdminAccount, lang: str | None = None) -> str:
    from datetime import datetime

    raw = settings_store.get_value(db, "ai_system_prompt")
    lang = ai_service.normalize_language(lang or admin_auth.ensure_admin_settings(db, admin.id).language)
    # 后台看板娘用后台专属默认提示词；超级管理员显式自定义过站点提示词时仍尊重自定义内容
    builtin_raw = ai_service.is_builtin_prompt(raw) or (
        ai_service._prompt_core(raw) in {ai_service._prompt_core(v) for v in ADMIN_DEFAULT_SYSTEM_PROMPTS.values()}
    )
    base = admin_default_prompt(lang) if builtin_raw else raw.strip()
    allowed = allowed_tools(admin)
    tool_lines = "、".join(allowed) if allowed else "（没有可用工具）"
    if lang == "en-US":
        context = (
            f"\n\n[Runtime info — do not read it aloud]\n"
            f"- Current time: {datetime.now().strftime('%Y-%m-%d %H:%M')}\n"
            f"- Logged-in admin: {admin.display_name or admin.username} ({'super admin' if admin.is_super else 'normal admin'})\n"
            f"- Environment: admin console. You may only use the tools actually provided; "
            f"tools outside this admin's permissions are unavailable. "
            f"Never use ordinary-user drive file tools.\n"
            f"- Allowed admin tools: {tool_lines}"
        )
    else:
        context = (
            f"\n\n[运行时信息，不要照念]\n"
            f"- 当前时间：{datetime.now().strftime('%Y-%m-%d %H:%M')}\n"
            f"- 当前登录管理员：{admin.display_name or admin.username}（{'超级管理员' if admin.is_super else '普通管理员'}）\n"
            f"- 环境：管理后台。只能使用系统实际提供给你的后台工具；未提供/未授权的后台功能不能操作，"
            f"也不能使用普通用户的网盘文件工具。\n"
            f"- 当前可用后台工具：{tool_lines}"
        )
    memories = _admin_memories(db, admin.id)
    if memories:
        lines = "\n".join(f"- {m['text']}" for m in memories)
        header = "- Long-term memories about this admin:" if lang == "en-US" else "- 关于当前管理员的长期记忆："
        context += f"\n\n{header}\n{lines}"
    return base + context
