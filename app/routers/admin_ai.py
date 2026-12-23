"""后台看板娘接口：独立 AI 配置、受权限约束的对话/工具、个人记忆与历史。"""

from __future__ import annotations

import json
import time
from types import SimpleNamespace
from typing import Annotated, Iterator

from fastapi import APIRouter, Body, Depends, HTTPException, Request, status
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session

from .. import admin_ai, admin_auth, chat_history, shared_state
from ..db import get_db
from ..deps import get_current_admin
from ..models import AdminAccount
from ..schemas import (
    AiAccentIn,
    AiChatIn,
    AiConfigIn,
    AiHistoryIn,
    AiMemoriesIn,
    AiProbeIn,
)
from ..security import check_origin

router = APIRouter(prefix="/api/admin/me/ai", tags=["admin-ai"], dependencies=[Depends(admin_auth.admin_guard)])

DbSession = Annotated[Session, Depends(get_db)]
CurrentAdmin = Annotated[AdminAccount, Depends(get_current_admin)]

_SLOT_PREFIX = "admin:ai:slot:"
COOLDOWN_SECONDS = 1.0


def _sse(event: str, payload: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"


def _claim_slot(admin_id: int) -> None:
    key = f"{_SLOT_PREFIX}{admin_id}"
    with shared_state.distributed_lock(f"admin:ai:lock:{admin_id}", ttl=5, timeout=2):
        if shared_state.get_json(key) is not None:
            raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "说慢一点，云奈还在想上一句")
        shared_state.set_json(key, {"at": time.time()}, COOLDOWN_SECONDS)


def _stream(
    admin_id: int,
    display_name: str,
    cfg: dict,
    messages: list[dict],
    system: str,
    specs: list[dict],
    report_usage: bool,
) -> Iterator[str]:
    shell = SimpleNamespace(
        id=admin_id,
        username=display_name,
        display_name=display_name,
        quota_bytes=0,
        used_bytes=0,
    )

    def runner(name: str, args: dict, _perms: dict | None = None):
        return admin_ai.run_tool_safe(admin_id, name, args)

    try:
        for event, payload in admin_ai.ai_service.stream_chat(
            shell,
            cfg,
            messages,
            system,
            report_usage,
            specs_override=specs,
            tool_runner=runner,
        ):
            yield _sse(event, payload)
    finally:
        shared_state.set_json(
            f"{_SLOT_PREFIX}{admin_id}", {"at": time.time()}, COOLDOWN_SECONDS
        )


@router.get("/config")
def get_config(db: DbSession, admin: CurrentAdmin) -> dict:
    return {
        "config": admin_ai.public_config(db, admin.id),
        "isAdmin": bool(admin.is_super),
        "role": "super" if admin.is_super else "admin",
        "allowedTools": admin_ai.allowed_tools(admin),
        "systemPrompt": "",
    }


@router.put("/config")
def update_config(
    payload: AiConfigIn,
    request: Request,
    db: DbSession,
    admin: CurrentAdmin,
) -> dict:
    check_origin(request)
    patch = payload.model_dump(exclude_none=True, by_alias=True)
    base = admin_ai.ai_service.normalize_base(str(patch.get("baseUrl") or ""))
    if base:
        patch["baseUrl"] = base
        try:
            admin_ai.ai_service.ensure_safe_base(base)
        except admin_ai.ai_service.AiError as exc:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, exc.message) from None
    cfg = admin_ai.save_config(db, admin.id, patch)
    admin_auth.log_admin_action(
        db, "admin_ai_config", admin.id, {"model": cfg.get("model")}, request
    )
    db.commit()
    return {"config": cfg}


@router.post("/probe")
def probe(
    payload: AiProbeIn,
    request: Request,
    db: DbSession,
    admin: CurrentAdmin,
) -> dict:
    check_origin(request)
    saved = admin_ai.load_config(db, admin.id)
    cfg = {
        "baseUrl": admin_ai.ai_service.normalize_base(payload.base_url or saved["baseUrl"]),
        "key": (payload.key or "").strip() or saved["key"],
        "model": saved["model"],
        "protocol": payload.protocol if payload.protocol in admin_ai.ai_service.PROTOCOLS else "auto",
    }
    if not cfg["baseUrl"]:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "请先填写 API 地址")
    if not cfg["key"]:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "请先填写 API 密钥")
    try:
        admin_ai.ai_service.ensure_safe_base(cfg["baseUrl"])
        result = admin_ai.ai_service.list_models(cfg)
    except admin_ai.ai_service.AiError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, exc.message) from None
    result["baseUrl"] = cfg["baseUrl"]
    return result


@router.post("/chat")
def chat(payload: AiChatIn, request: Request, db: DbSession, admin: CurrentAdmin):
    check_origin(request)
    cfg, source = admin_ai.effective_config(db, admin.id)
    if not admin_ai.ai_defaults.ai_enabled():
        raise HTTPException(status.HTTP_403_FORBIDDEN, "管理员已关闭 AI 功能")
    if not cfg["baseUrl"] or not cfg["key"] or not cfg["model"]:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "还没配置 AI 接口，去后台「个人设置 → 看板娘」填一下地址和密钥",
        )
    if source == "user":
        try:
            admin_ai.ai_service.ensure_safe_base(cfg["baseUrl"])
        except admin_ai.ai_service.AiError as exc:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, exc.message) from None
    _claim_slot(admin.id)
    messages = [m.model_dump() for m in payload.messages if (m.content or "").strip() or m.images]
    if not messages:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "消息不能为空")
    if messages[-1].get("role") != "user":
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "最后一条必须是你说的话")
    total_chars = sum(len(m.get("content") or "") for m in messages)
    if total_chars > 40000:
        raise HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, "这一轮聊得太长了，开个新对话吧")
    for message in messages:
        images = message.get("images") or []
        if len(images) > 4 or sum(len(img) for img in images) > 16 * 1024 * 1024:
            raise HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, "图片太多或太大了，一次最多 4 张、合计 16MB")

    system = admin_ai.system_prompt(db, admin, payload.lang)
    specs = admin_ai.tool_specs_for(admin, cfg)
    snapshot = {
        "admin_id": admin.id,
        "display_name": admin.display_name or admin.username,
        "cfg": dict(cfg),
    }
    admin_auth.log_admin_action(
        db,
        "admin_ai_chat",
        admin.id,
        {"messages": len(messages), "lang": payload.lang, "tools": len(specs)},
        request,
    )
    db.commit()
    return StreamingResponse(
        _stream(
            snapshot["admin_id"],
            snapshot["display_name"],
            snapshot["cfg"],
            messages,
            system,
            specs,
            report_usage=source != "default",
        ),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.post("/accent")
def pick_accent(
    payload: AiAccentIn,
    request: Request,
    db: DbSession,
    admin: CurrentAdmin,
) -> dict:
    """后台个人外观的 AI 取色：使用当前管理员自己的 AI 配置或系统默认接口。"""
    check_origin(request)
    if not admin_ai.ai_defaults.ai_enabled():
        raise HTTPException(status.HTTP_403_FORBIDDEN, "管理员已关闭 AI 功能")
    cfg, source = admin_ai.effective_config(db, admin.id)
    if source == "user":
        try:
            admin_ai.ai_service.ensure_safe_base(cfg["baseUrl"])
        except admin_ai.ai_service.AiError as exc:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, exc.message) from None
    if source == "none" or not (cfg["baseUrl"] and cfg["key"] and cfg["model"]):
        raise HTTPException(status.HTTP_409_CONFLICT, "还没填写 AI 配置，暂不可用哦~")
    if not payload.image.strip():
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "没有背景图，取不了色")
    try:
        image = admin_ai.ai_service.normalize_accent_image(payload.image)
    except admin_ai.ai_service.AiError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, exc.message) from None
    _claim_slot(admin.id)
    shell = SimpleNamespace(
        id=admin.id,
        username=admin.username,
        display_name=admin.display_name or admin.username,
        quota_bytes=0,
        used_bytes=0,
    )
    try:
        result = admin_ai.ai_service.suggest_accent(
            shell,
            cfg,
            mode=payload.mode,
            image=image,
            candidates=payload.candidates,
            lang=payload.lang,
        )
    except admin_ai.ai_service.AiError as exc:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, exc.message) from None
    admin_auth.log_admin_action(
        db,
        "admin_ai_accent_pick",
        admin.id,
        {"mode": result["mode"], "colors": len(result["colors"]), "from": source},
        request,
    )
    db.commit()
    return result


@router.get("/memories")
def get_memories(db: DbSession, admin: CurrentAdmin) -> dict:
    cfg = admin_ai.load_config(db, admin.id)
    return {
        "memories": admin_ai._admin_memories(db, admin.id),
        "enabled": bool(cfg.get("memory", True)),
    }


@router.put("/memories")
def put_memories(
    payload: AiMemoriesIn,
    request: Request,
    db: DbSession,
    admin: CurrentAdmin,
) -> dict:
    check_origin(request)
    items = [item.model_dump() for item in payload.memories]
    memories = admin_ai.save_admin_memories(db, admin.id, items)
    db.commit()
    return {"memories": memories}


@router.post("/memories/generate")
def generate_memories_route(
    request: Request,
    db: DbSession,
    admin: CurrentAdmin,
    payload: dict = Body(default={}),
) -> dict:
    check_origin(request)
    cfg, source = admin_ai.effective_config(db, admin.id)
    if not cfg["baseUrl"] or not cfg["key"] or not cfg["model"]:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "还没配置 AI 接口")
    if source == "user":
        try:
            admin_ai.ai_service.ensure_safe_base(cfg["baseUrl"])
        except admin_ai.ai_service.AiError as exc:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, exc.message) from None
    raw_messages = payload.get("messages") or []
    messages = [m for m in raw_messages if isinstance(m, dict)][:80]
    try:
        memories, added = admin_ai.generate_memories(
            db, admin.id, cfg, messages, payload.get("lang")
        )
    except admin_ai.ai_service.AiError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, exc.message) from None
    db.commit()
    return {"memories": memories, "added": added}


@router.get("/sessions")
def list_sessions(db: DbSession, admin: CurrentAdmin) -> dict:
    return {"sessions": admin_ai.list_sessions(db, admin.id)}


@router.post("/sessions")
def create_session(
    payload: AiHistoryIn,
    request: Request,
    db: DbSession,
    admin: CurrentAdmin,
) -> dict:
    check_origin(request)
    try:
        result = admin_ai.create_session(
            db, admin.id, payload.model_dump(by_alias=True, exclude_none=True)
        )
    except chat_history.HistoryError as exc:
        raise HTTPException(exc.status, exc.message) from None
    db.commit()
    return result


@router.get("/sessions/{session_id}")
def read_session(session_id: int, db: DbSession, admin: CurrentAdmin) -> dict:
    try:
        return admin_ai.load_session(db, admin.id, session_id)
    except chat_history.HistoryError as exc:
        raise HTTPException(exc.status, exc.message) from None


@router.put("/sessions/{session_id}")
def save_session(
    session_id: int,
    payload: AiHistoryIn,
    request: Request,
    db: DbSession,
    admin: CurrentAdmin,
) -> dict:
    check_origin(request)
    try:
        result = admin_ai.save_messages(
            db, admin.id, session_id, payload.model_dump(by_alias=True, exclude_none=True)
        )
    except chat_history.HistoryError as exc:
        raise HTTPException(exc.status, exc.message) from None
    db.commit()
    return result


@router.delete("/sessions/{session_id}")
def delete_session(
    session_id: int,
    request: Request,
    db: DbSession,
    admin: CurrentAdmin,
) -> dict:
    check_origin(request)
    try:
        admin_ai.delete_session(db, admin.id, session_id)
    except chat_history.HistoryError as exc:
        raise HTTPException(exc.status, exc.message) from None
    db.commit()
    return {"ok": True}
