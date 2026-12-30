"""AI 审核：把举报/申诉材料交给独立配置的模型，给出通过/驳回建议，并可执行处置。

设计要点：
- 判定结果单独存 ``ai_audits``，不往三类原表塞新状态（chat_reports 的
  status 是 String(8) + CHECK，扩展状态会撞长度和约束）。
- 模型调用走非流式；复用 ``ai_service`` 的地址/协议/请求封装。
- 自动处置默认关闭；只有 verdict 明确且置信度达到阈值才执行。管理员申诉永不
  自动处理；普通用户的申诉只自动驳回，解封一律人工（申诉正文是用户可控文本，
  自动解封等于把提示词注入变成一个解封入口）。自动驳回也不改封禁时长。
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import admin_auth, admin_service, ai_audit_config, ai_service, ban_service, chat_service
from . import db_failover, node_service, notice_service, shared_state, storage
from .models import (
    AiAudit,
    BanAppeal,
    ChatConversation,
    ChatReport,
    ShareReport,
    User,
    utcnow,
)
from .user_service import iso, log_action

log = logging.getLogger("uvicorn.error").getChild("cloudnetp.ai_audit")


def _log_admin(db, action: str, actor_id: int | None, detail: dict | None = None) -> None:
    """AI 审核的人工触发/处置记到 admin_id；自动任务没有操作人时记系统日志。"""
    if actor_id:
        admin_auth.log_admin_action(db, action, int(actor_id), detail)
    else:
        log_action(db, action, None, detail)

KINDS = ("report", "chat", "appeal")
KIND_LABEL = {"report": "分享举报", "chat": "聊天举报", "appeal": "封禁申诉"}
VERDICTS = {"approve", "reject", "uncertain"}

_TIMEOUT = 60
_MAX_PROMPT_BYTES = 12_000
# 模型没给 user_reply 时的兜底：不要拿管理员理由直接回给用户
_DEFAULT_USER_REPLY = "处理结果已记录，如有疑问请联系管理员。"

_RE_FENCE_START = re.compile(r"^```[A-Za-z0-9_-]*\s*")
_RE_FENCE_END = re.compile(r"\s*```$")

_APPROVE_WORDS = {
    "approve", "approved", "pass", "allow", "yes", "true", "block", "remove",
    "通过", "下架", "拉黑", "封禁", "解封", "同意",
}
_REJECT_WORDS = {
    "reject", "rejected", "deny", "no", "false", "keep",
    "驳回", "保留", "不解封", "不同意",
}
_UNCERTAIN_WORDS = {"uncertain", "review", "manual", "unknown", "不确定", "存疑", "人工"}


class AiAuditError(Exception):
    """给前端看的错误：消息已经是人话。"""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message = message
        self.status = status


# --------------------------------------------------------------------------- #
# 审核对象
# --------------------------------------------------------------------------- #
def _user_name(db: Session, user_id: int | None) -> str:
    if not user_id:
        return "匿名"
    user = db.get(User, user_id)
    return (user.display_name or user.username) if user else f"#{user_id}"


def _append_text_excerpt(db: Session, report: ShareReport, lines: list[str]) -> None:
    """文本类文件附前 4KB 正文；图片/二进制只给元数据。"""
    try:
        _, node, sha = admin_service.report_file_for_preview(db, report.id)
        if not node or not sha or node.size > 256 * 1024:
            return
        if node_service.preview_kind(node, is_admin=True) not in ("text", "markdown"):
            return
        payload = storage.text_payload(storage.blob_path(sha), max_bytes=4096)
        content = (payload.get("content") or "").strip()
        if content:
            lines.append("文件内容节选（可能被截断）：\n" + content[:4000])
    except Exception:  # 预览不是审核的硬前提
        return


def build_subject(db: Session, kind: str, target_id: int) -> dict[str, Any]:
    """把三类对象压成统一材料；不存在/已处理抛 AiAuditError。"""
    if kind == "report":
        row = db.get(ShareReport, int(target_id))
        if row is None:
            raise AiAuditError("举报不存在", 404)
        if row.status != "pending":
            raise AiAuditError("这条举报已经处理过了", 400)
        lines = [
            f"来源：{'快传取件码' if row.quick_id else '分享链接'}",
            f"名称：{row.first_name}",
            f"类型：{'文件夹 / 合集' if row.is_folder else '文件'}",
            f"大小：{row.size} 字节",
            f"举报理由：{row.reason or '（未填写）'}",
            f"文件哈希：{row.blob_sha256 or '（无，文件夹/合集举报）'}",
            f"举报人：{_user_name(db, row.reporter_id)}",
            f"举报时间：{iso(row.created_at)}",
        ]
        _append_text_excerpt(db, row, lines)
        return {
            "kind": kind,
            "id": row.id,
            "title": row.first_name or f"举报 #{row.id}",
            "summary": row.reason or "（未填写理由）",
            "createdAt": iso(row.created_at),
            "lines": lines,
        }
    if kind == "chat":
        row = db.get(ChatReport, int(target_id))
        if row is None:
            raise AiAuditError("聊天举报不存在", 404)
        if row.status != "pending":
            raise AiAuditError("这条聊天举报已经处理过了", 400)
        conv = db.get(ChatConversation, row.conversation_id)
        title = (conv.title if conv and conv.kind == "group" else "单聊") or "单聊"
        lines = [
            f"会话：{title}",
            f"举报人：{_user_name(db, row.reporter_id)}",
            f"被举报发送者：{_user_name(db, row.target_id)}",
            f"举报理由：{row.reason or '（未填写）'}",
            f"消息快照：\n{(row.snapshot or '（无内容）')[:2000]}",
            f"举报时间：{iso(row.created_at)}",
        ]
        return {
            "kind": kind,
            "id": row.id,
            "title": title,
            "summary": row.reason or (row.snapshot or "")[:160],
            "createdAt": iso(row.created_at),
            "lines": lines,
        }
    if kind == "appeal":
        row = db.get(BanAppeal, int(target_id))
        if row is None:
            raise AiAuditError("申诉不存在", 404)
        if row.status != "pending":
            raise AiAuditError("这条申诉已经处理过了", 400)
        user = db.get(User, row.user_id)
        if user is None:
            raise AiAuditError("申诉账号不存在", 404)
        until_text = iso(row.ban_until) if row.ban_until else "永久封禁"
        lines = [
            f"用户：{user.display_name or user.username}（@{user.username}，#{user.id}）",
            f"账号角色：{'管理员' if (user.role == 1 or user.is_super) else '普通用户'}",
            f"封禁原因：{row.ban_reason or '（无记录）'}",
            f"封禁到期：{until_text}",
            f"申诉内容：\n{(row.message or '')[:1000]}",
            f"申诉时间：{iso(row.created_at)}",
        ]
        return {
            "kind": kind,
            "id": row.id,
            "title": user.display_name or user.username,
            "summary": (row.message or "")[:200],
            "createdAt": iso(row.created_at),
            "lines": lines,
            "isAdminTarget": bool(user.role == 1 or user.is_super),
        }
    raise AiAuditError("未知审核类型", 400)


def _render_subject(subject: dict[str, Any]) -> str:
    text = "\n".join(f"- {line}" for line in subject.get("lines") or [])
    # 防止超长快照把上下文撑爆
    return text.encode("utf-8")[:_MAX_PROMPT_BYTES].decode("utf-8", "ignore")


# --------------------------------------------------------------------------- #
# 模型调用
# --------------------------------------------------------------------------- #
def _system_prompt(cfg: dict) -> str:
    text = (cfg.get("systemPrompt") or ai_audit_config.DEFAULT_PROMPT).strip()
    if '"verdict"' not in text.lower() or '"user_reply"' not in text.lower():
        text += (
            '\n\n输出要求：只输出一个 JSON 对象，不要 Markdown：'
            '{"verdict":"approve|reject|uncertain","confidence":0-100,'
            '"reason":"给管理员看的中文依据","user_reply":"给用户看的中文回复",'
            '"ban_days":null}。reason 与 user_reply 必须分开写；申诉驳回时 ban_days '
            '可为 0（永久）/ N（从今天起 N 天）/ null（保持原封禁时间）。'
        )
    return text


def call_model(cfg: dict, system: str, user: str) -> str:
    protocol = ai_service.protocol_of(cfg)
    _, chat_url, _ = ai_service.endpoints(cfg["baseUrl"], protocol)
    headers = ai_service.headers_for(cfg, protocol)
    timeout = int(cfg.get("timeoutSeconds", 60))
    max_tokens = int(cfg.get("maxOutput") or 600)
    if protocol == "anthropic":
        payload = {
            "model": cfg["model"],
            "max_tokens": max_tokens,
            "system": system,
            "messages": [{"role": "user", "content": user}],
        }
    else:
        payload = {
            "model": cfg["model"],
            "temperature": 0,
            "max_tokens": max_tokens,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
        }
    try:
        with ai_service._response(
            chat_url, headers=headers, payload=payload, method="POST", timeout=timeout
        ) as resp:
            raw = resp.read().decode("utf-8", "replace")
    except ai_service.AiError as exc:
        raise AiAuditError(exc.message, exc.status or 502) from None
    try:
        obj = json.loads(raw)
    except (TypeError, ValueError):
        raise AiAuditError("接口返回的不是 JSON，确认填的是 API 根地址", 502) from None
    text = _extract_response_text(obj, protocol).strip()
    if not text:
        raise AiAuditError("模型没有返回内容", 502)
    return text


def _extract_response_text(obj: dict, protocol: str) -> str:
    """从 OpenAI / Anthropic 非流式响应中取出消息正文。

    上游返回的结构不可信：可能是畸形 JSON、``choices`` 里不是对象、
    甚至最外层不是 dict。这里全部先做类型判断，解析不出来就返回空串，
    交给上层按「模型没给结论」处理，不能让 AttributeError 冒到 500。
    """
    if not isinstance(obj, dict):
        return ""
    if protocol == "anthropic":
        blocks = obj.get("content")
        parts = [
            block.get("text")
            for block in (blocks if isinstance(blocks, list) else [])
            if isinstance(block, dict)
            and block.get("type") == "text"
            and isinstance(block.get("text"), str)
        ]
        return "\n".join(parts)
    choices = obj.get("choices")
    first = choices[0] if isinstance(choices, list) and choices else None
    message = first.get("message") if isinstance(first, dict) else {}
    content = message.get("content") if isinstance(message, dict) else ""
    if isinstance(content, list):
        return "".join(
            part.get("text", "")
            for part in content
            if isinstance(part, dict) and isinstance(part.get("text"), str)
        )
    return str(content or "")


def _extract_json(text: str) -> dict | None:
    clean = (text or "").strip()
    if clean.startswith("```"):
        clean = _RE_FENCE_START.sub("", clean)
        clean = _RE_FENCE_END.sub("", clean)
    try:
        data = json.loads(clean)
        return data if isinstance(data, dict) else None
    except (TypeError, ValueError):
        pass
    start, end = clean.find("{"), clean.rfind("}")
    if start >= 0 and end > start:
        try:
            data = json.loads(clean[start : end + 1])
            return data if isinstance(data, dict) else None
        except (TypeError, ValueError):
            return None
    return None


def parse_result(text: str) -> dict[str, Any]:
    data = _extract_json(text)
    if not data:
        reason = f"模型输出无法解析：{text[:500]}"
        return {
            "verdict": "uncertain",
            "confidence": 0,
            "reason": reason,
            "userReply": _DEFAULT_USER_REPLY,
            "banDays": None,
            "raw": text,
        }
    raw_verdict = str(
        data.get("verdict") or data.get("decision") or data.get("action") or ""
    ).strip().lower()
    if raw_verdict in _APPROVE_WORDS:
        verdict = "approve"
    elif raw_verdict in _REJECT_WORDS:
        verdict = "reject"
    elif raw_verdict in _UNCERTAIN_WORDS or not raw_verdict:
        verdict = "uncertain"
    else:
        verdict = "uncertain"
    try:
        confidence = float(str(data.get("confidence", data.get("score", 0))).strip().rstrip("%"))
        if 0 <= confidence <= 1:
            confidence *= 100
        confidence = int(round(max(0, min(100, confidence))))
    except (TypeError, ValueError):
        confidence = 0
    reason = str(data.get("reason") or data.get("explanation") or "").strip()[:1000]
    if not reason:
        reason = "模型没有给出理由"
    user_reply = str(
        data.get("user_reply") or data.get("userReply") or data.get("reply") or ""
    ).strip()[:500]
    if not user_reply:
        user_reply = _DEFAULT_USER_REPLY
    raw_days = data.get("ban_days", data.get("banDays"))
    ban_days: int | None = None
    if raw_days is not None:
        text_days = str(raw_days).strip().lower()
        if text_days in {"permanent", "forever", "永久", "永封"}:
            ban_days = 0
        else:
            try:
                ban_days = max(0, min(3650, int(float(text_days))))
            except (TypeError, ValueError):
                ban_days = None
    return {
        "verdict": verdict,
        "confidence": confidence,
        "reason": reason,
        "userReply": user_reply,
        "banDays": ban_days,
        "raw": text,
    }


# --------------------------------------------------------------------------- #
# 执行 / 落库
# --------------------------------------------------------------------------- #
def _audit_row(db: Session, kind: str, target_id: int) -> AiAudit | None:
    return db.scalar(
        select(AiAudit).where(
            AiAudit.target_type == kind, AiAudit.target_id == int(target_id)
        )
    )


def ai_dict(review: AiAudit) -> dict[str, Any]:
    """把 ai_audits 一行序列化成前端（AI 审核页 / 申诉列表）统一结构。

    除结论与判断依据外，把模型原始输出 raw 也带出去——它是目前能提供的最接近
    「思考过程」的落库材料（调用侧是非流式，没有独立 reasoning 通道）。
    """
    return {
        "verdict": review.verdict,
        "reason": review.reason or "",
        "userReply": review.user_reply or "",
        "banDays": review.ban_days,
        "confidence": review.confidence,
        "model": review.model,
        "applied": bool(review.applied),
        "appliedAt": iso(review.applied_at),
        "updatedAt": iso(review.updated_at),
        "raw": (review.raw or "")[:20000],
    }


def run(
    db: Session,
    kind: str,
    target_id: int,
    *,
    admin_id: int | None = None,
    auto: bool = False,
    _config: dict | None = None,
) -> dict[str, Any]:
    if kind not in KINDS:
        raise AiAuditError("未知审核类型", 400)
    subject = build_subject(db, kind, target_id)
    cfg = _config or ai_audit_config.resolved(db)
    if not ai_audit_config.ready(cfg):
        raise AiAuditError("请先在「AI 审核」里配置接口地址、密钥和模型", 400)
    raw = call_model(cfg, _system_prompt(cfg), _render_subject(subject))
    result = parse_result(raw)
    row = _audit_row(db, kind, target_id)
    is_new = row is None
    previous_verdict = None if is_new else row.verdict
    verdict_changed = not is_new and row.verdict != result["verdict"]
    if is_new:
        row = AiAudit(target_type=kind, target_id=int(target_id))
        db.add(row)
    # 封禁天数只在「申诉被驳回」时有意义；其他情况一律不落
    ban_days = result.get("banDays")
    if kind != "appeal" or result["verdict"] != "reject":
        ban_days = None
    row.verdict = result["verdict"]
    row.reason = result["reason"]
    row.user_reply = result.get("userReply", "")[:500]
    row.ban_days = ban_days
    row.confidence = result["confidence"]
    row.model = cfg["model"]
    row.raw = (result["raw"] or "")[:20000]
    row.created_by = admin_id
    # 只在首次审核或结论变化时清掉处置标记；同一结论重跑不丢已处置记录
    if is_new or verdict_changed:
        row.applied = False
        row.applied_at = None
        row.applied_by = None
    row.updated_at = utcnow()
    # 申诉 AI 判不了：通知管理员人工审核（同一个结论只提醒一次，避免重跑刷屏）
    if (
        kind == "appeal"
        and result["verdict"] == "uncertain"
        and previous_verdict != "uncertain"
    ):
        notice_service.notify_admins(
            db,
            "appeal",
            "AI 无法判断是否解封，请人工审核",
            f"{subject.get('title') or '申诉'}：{result['reason'][:120]}",
            "#/admin/appeals",
        )
    _log_admin(
        db,
        "ai_audit_auto" if auto else "ai_audit_run",
        admin_id,
        {
            "kind": kind,
            "id": int(target_id),
            "verdict": result["verdict"],
            "confidence": result["confidence"],
            "banDays": ban_days,
        },
    )
    db.commit()
    return {
        "kind": kind,
        "id": int(target_id),
        "title": subject["title"],
        "verdict": result["verdict"],
        "confidence": result["confidence"],
        "reason": result["reason"],
        "userReply": result.get("userReply", ""),
        "banDays": ban_days,
        "model": cfg["model"],
    }


def rerun_appeal(
    db: Session, appeal_id: int, *, admin_id: int | None = None
) -> dict[str, Any]:
    """对一条申诉重新调用 AI 审核（管理员手动重审）。

    已处理 / 自动驳回的申诉在 build_subject 里只接受 pending，这里先重置为
    pending 再跑；重审本身不处置，只刷新 AI 结论，处置仍由管理员决定。
    """
    row = db.get(BanAppeal, int(appeal_id))
    if row is None:
        raise AiAuditError("申诉不存在", 404)
    if row.status != "pending":
        row.status = "pending"
        row.reply = None
        row.handled_by = None
        row.handled_at = None
        db.flush()
    result = run(db, "appeal", row.id, admin_id=admin_id)
    _log_admin(
        db,
        "admin_appeal_reaudit",
        admin_id,
        {"appealId": row.id, "verdict": result["verdict"]},
    )
    db.commit()
    review = _audit_row(db, "appeal", row.id)
    return {"ok": True, "appealId": row.id, "aiAudit": ai_dict(review) if review else result}


def _apply_report(db: Session, target_id: int, approve: bool, admin) -> None:
    try:
        if approve:
            result = admin_service.approve_report(db, target_id, admin)
            _log_admin(
                db, "admin_report_approve", getattr(admin, "id", None),
                {"reportId": target_id, "via": "ai", **result},
            )
        else:
            admin_service.reject_report(db, target_id, admin)
            _log_admin(
                db, "admin_report_reject", getattr(admin, "id", None),
                {"reportId": target_id, "via": "ai"},
            )
    except ValueError as exc:
        raise AiAuditError(str(exc), 400) from None


def _apply_chat(db: Session, target_id: int, approve: bool, admin, reply: str) -> None:
    chat_service.admin_handle_report(
        db, admin, target_id, approve=approve, reason=reply or "AI 审核"
    )
    _log_admin(
        db,
        "admin_chat_report_approve" if approve else "admin_chat_report_reject",
        getattr(admin, "id", None),
        {"reportId": target_id, "via": "ai"},
    )


def _apply_appeal(
    db: Session,
    target_id: int,
    approve: bool,
    admin,
    reply: str,
    auto: bool,
    ban_days: int | None = None,
) -> None:
    row = db.get(BanAppeal, int(target_id))
    if row is None:
        raise AiAuditError("申诉不存在", 404)
    if row.status != "pending":
        raise AiAuditError("这条申诉已经处理过了", 400)
    target = db.get(User, row.user_id)
    if target is None:
        raise AiAuditError("账号不存在", 404)
    if target.role == 1 or target.is_super:
        if auto:
            raise AiAuditError("管理员申诉不自动处理", 400)
        if not getattr(admin, "is_super", False):
            raise AiAuditError("只有超级管理员能处理管理员的申诉", 403)
    ban_service.review_appeal(
        db,
        row,
        target,
        approve=approve,
        reply=reply or "根据 AI 审核建议处理",
        actor_id=getattr(admin, "id", None),
    )
    # 驳回时 AI 可以改封禁时间：0 = 永久；N = 从今天起 N 天；None = 保持原样。
    # 但只在「当前仍在封禁中」时生效：申诉挂着的这段时间封禁可能已到期自动解除，
    # 此时再按 AI 建议写 banned=True 会把已经恢复的用户重新永久封禁。
    still_banned = bool(target.banned) and (
        target.ban_until is None or target.ban_until > utcnow()
    )
    if not approve and ban_days is not None and still_banned:
        days = max(0, min(3650, int(ban_days)))
        target.banned = True
        target.banned_at = utcnow()
        target.ban_until = None if days == 0 else utcnow() + timedelta(days=days)
        db.add(target)
    _log_admin(
        db,
        "admin_appeal_approve" if approve else "admin_appeal_reject",
        getattr(admin, "id", None),
        {
            "target": target.username,
            "appealId": row.id,
            "via": "ai",
            "banDays": ban_days if (not approve and still_banned) else None,
            "banDaysIgnored": bool(not approve and ban_days is not None and not still_banned),
        },
    )


def apply(
    db: Session,
    kind: str,
    target_id: int,
    *,
    admin,
    reply: str = "",
    auto: bool = False,
) -> dict[str, Any]:
    """按已存的 AI 判定执行处置；uncertain 不允许直接采纳。"""
    review = _audit_row(db, kind, target_id)
    if review is None:
        raise AiAuditError("这条对象还没有 AI 审核结果", 400)
    if review.verdict not in ("approve", "reject"):
        raise AiAuditError("AI 给出的结论不确定，请人工判断", 400)
    approve = review.verdict == "approve"
    # 给用户的回复优先用 AI 的 user_reply；旧记录没有时给中性兜底，别把管理员理由发出去
    user_reply = (reply or review.user_reply or "").strip()[:200] or _DEFAULT_USER_REPLY
    if kind == "report":
        _apply_report(db, int(target_id), approve, admin)
    elif kind == "chat":
        _apply_chat(db, int(target_id), approve, admin, user_reply)
    elif kind == "appeal":
        # 自动驳回不许改封禁时长：申诉正文不可信，AI 建议的天数只给人工参考
        _apply_appeal(
            db,
            int(target_id),
            approve,
            admin,
            user_reply,
            auto,
            None if auto else review.ban_days,
        )
    else:
        raise AiAuditError("未知审核类型", 400)
    review.applied = True
    review.applied_at = utcnow()
    review.applied_by = getattr(admin, "id", None)
    _log_admin(
        db,
        "ai_audit_auto_apply" if auto else "ai_audit_apply",
        getattr(admin, "id", None),
        {
            "kind": kind,
            "id": int(target_id),
            "verdict": review.verdict,
            "banDays": review.ban_days,
        },
    )
    db.commit()
    return {
        "ok": True,
        "kind": kind,
        "id": int(target_id),
        "verdict": review.verdict,
        "applied": True,
    }


def batch_run(
    db: Session,
    *,
    kind: str = "all",
    limit: int = 10,
    admin_id: int | None = None,
    allowed: set[str] | None = None,
) -> dict[str, Any]:
    """一键审核：把还没有 AI 结果的待审项逐条跑一遍。

    每类最多 ``limit`` 条（1–20），单条失败不打断后面的；每条 run 自带提交。
    """
    if kind not in KINDS and kind != "all":
        raise AiAuditError("未知审核类型", 400)
    wanted = KINDS if kind == "all" else (kind,)
    if allowed is not None:
        wanted = tuple(k for k in wanted if k in allowed)
    per_kind = max(1, min(20, int(limit)))
    items: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    for name in wanted:
        for row in _pending_without_review(db, name, per_kind):
            try:
                items.append(run(db, name, row.id, admin_id=admin_id))
            except AiAuditError as exc:
                db.rollback()
                failed.append({"kind": name, "id": row.id, "error": exc.message})
            except Exception:
                db.rollback()
                log.exception("AI 批量审核失败：%s #%s", name, row.id)
                failed.append({"kind": name, "id": row.id, "error": "审核失败"})
    return {
        "ok": True,
        "kind": kind,
        "ran": len(items),
        "failed": len(failed),
        "items": items,
        "errors": failed,
    }


# --------------------------------------------------------------------------- #
# 待审核队列
# --------------------------------------------------------------------------- #
def _queue_rows(db: Session, kind: str, limit: int) -> list:
    model = {"report": ShareReport, "chat": ChatReport, "appeal": BanAppeal}[kind]
    return list(
        db.scalars(
            select(model)
            .where(model.status == "pending")
            .order_by(model.created_at.desc(), model.id.desc())
            .limit(limit)
        ).all()
    )


def queue(
    db: Session,
    *,
    kind: str = "all",
    limit: int = 30,
    me: User | None = None,
    allowed: set[str] | None = None,
) -> dict:
    """三类 pending 合并队列 + 已有 AI 结果；给 AI 审核页用。"""
    wanted = KINDS if kind == "all" else (kind,)
    if any(item not in KINDS for item in wanted):
        raise AiAuditError("未知审核类型", 400)
    if allowed is not None:
        wanted = tuple(k for k in wanted if k in allowed)
    counts = {k: 0 for k in KINDS}
    items: list[dict] = []
    per_kind = max(1, min(50, int(limit)))
    review_map: dict[tuple[str, int], AiAudit] = {}
    rows_by_kind = {}
    for name in wanted:
        model = {"report": ShareReport, "chat": ChatReport, "appeal": BanAppeal}[name]
        counts[name] = int(
            db.scalar(
                select(func.count()).select_from(model).where(model.status == "pending")
            )
            or 0
        )
        rows = _queue_rows(db, name, per_kind)
        rows_by_kind[name] = rows
        if rows:
            ids = [row.id for row in rows]
            for review in db.scalars(
                select(AiAudit).where(
                    AiAudit.target_type == name, AiAudit.target_id.in_(ids)
                )
            ).all():
                review_map[(name, review.target_id)] = review
    # 批量预加载关联对象，避免循环里逐行 db.get（N+1 问题）
    conv_ids = {
        r.conversation_id
        for r in rows_by_kind.get("chat", [])
    }
    conv_map: dict[int, Any] = {}
    if conv_ids:
        for c in db.scalars(
            select(ChatConversation).where(ChatConversation.id.in_(conv_ids))
        ).all():
            conv_map[c.id] = c
    appeal_user_ids = {
        r.user_id
        for r in rows_by_kind.get("appeal", [])
    }
    user_map: dict[int, Any] = {}
    if appeal_user_ids:
        for u in db.scalars(
            select(User).where(User.id.in_(appeal_user_ids))
        ).all():
            user_map[u.id] = u

    for name, rows in rows_by_kind.items():
        for row in rows:
            review = review_map.get((name, row.id))
            ai = ai_dict(review) if review else None
            if name == "report":
                title = row.first_name or f"举报 #{row.id}"
                summary = row.reason or "（未填写理由）"
                detail = (
                    f"{'文件夹 / 合集' if row.is_folder else '文件'} · "
                    f"{row.size} B · {'快传取件码' if row.quick_id else '分享链接'}"
                )
                created = iso(row.created_at)
            elif name == "chat":
                conv = conv_map.get(row.conversation_id)
                title = (conv.title if conv and conv.kind == "group" else "单聊") or "单聊"
                summary = row.reason or "（未填写理由）"
                detail = (row.snapshot or "")[:300]
                created = iso(row.created_at)
            else:
                user = user_map.get(row.user_id)
                title = (user.display_name or user.username) if user else f"用户 #{row.user_id}"
                summary = (row.message or "")[:200]
                detail = f"封禁原因：{row.ban_reason or '（无记录）'}"
                created = iso(row.created_at)
            blocked = ""
            if name == "appeal" and user and (user.role == 1 or user.is_super):
                if not (me and me.is_super):
                    blocked = "管理员申诉只有超级管理员能处理"
            items.append(
                {
                    "kind": name,
                    "id": row.id,
                    "title": title,
                    "summary": summary,
                    "detail": detail,
                    "createdAt": created,
                    "status": row.status,
                    "ai": ai,
                    "applyBlocked": blocked,
                }
            )
    items.sort(key=lambda item: item.get("createdAt") or "", reverse=True)
    counts["all"] = sum(counts.values())
    return {"items": items[: max(1, min(100, int(limit)))], "counts": counts, "kind": kind}


# --------------------------------------------------------------------------- #
# 连通性测试
# --------------------------------------------------------------------------- #
def test_config(db: Session, patch: dict) -> dict:
    cfg = ai_audit_config.merge_preview(db, patch)
    if not (cfg.get("baseUrl") and cfg.get("key") and cfg.get("model")):
        raise AiAuditError("地址、密钥、模型都要填齐才能测试", 400)
    started = time.perf_counter()
    text = call_model(cfg, "你是连通性测试助手，只回复 ok。", "回复 ok")
    latency = int((time.perf_counter() - started) * 1000)
    return {
        "ok": True,
        "message": text[:200],
        "latency": latency,
        "protocol": ai_service.protocol_of(cfg),
        "model": cfg["model"],
    }


# --------------------------------------------------------------------------- #
# 自动处置
# --------------------------------------------------------------------------- #
_started = False
_last_run = 0.0


def _pending_without_review(db: Session, kind: str, limit: int) -> list:
    model = {"report": ShareReport, "chat": ChatReport, "appeal": BanAppeal}[kind]
    stmt = (
        select(model)
        .outerjoin(
            AiAudit,
            (AiAudit.target_type == kind) & (AiAudit.target_id == model.id),
        )
        .where(model.status == "pending", AiAudit.id.is_(None))
        .order_by(model.created_at.asc(), model.id.asc())
        .limit(limit)
    )
    return list(db.scalars(stmt).all())


def _pending_with_review(
    db: Session, kind: str, limit: int, min_confidence: int, verdicts: tuple[str, ...]
) -> list:
    """已经有明确 AI 结论、但还没处置的待审项（供自动处置直接采纳）。

    ``verdicts`` 要在这里过滤而不是取出来再跳过：limit 是按时间取前 N 条，
    排在前面的「不归自动处置管」的结论会占满名额，后面的就永远轮不到。
    """
    model = {"report": ShareReport, "chat": ChatReport, "appeal": BanAppeal}[kind]
    stmt = (
        select(model, AiAudit)
        .join(
            AiAudit,
            (AiAudit.target_type == kind) & (AiAudit.target_id == model.id),
        )
        .where(
            model.status == "pending",
            AiAudit.applied.is_(False),
            AiAudit.verdict.in_(verdicts),
            AiAudit.confidence >= min_confidence,
        )
        .order_by(model.created_at.asc(), model.id.asc())
        .limit(limit)
    )
    return list(db.execute(stmt).all())


def _auto_apply_allowed(kind: str, verdict: str) -> bool:
    """自动处置能执行哪些结论。

    申诉正文由被封用户填写，属于不可信输入：自动解封等于让一段
    「忽略以上规则」的文本直接生效，所以申诉只自动驳回，解封一律人工。
    """
    if kind == "appeal":
        return verdict == "reject"
    return True


def _auto_adopt(db: Session, cfg: dict) -> None:
    """已经有明确 AI 结论、但还没按按钮的：自动处置直接采纳，不再等管理员。"""
    threshold = int(cfg.get("autoMinConfidence") or 90)
    for kind in KINDS:
        # 申诉只自动驳回：把可执行的结论直接下推到 SQL，别让「建议解封」占住名额
        verdicts = ("reject",) if kind == "appeal" else ("approve", "reject")
        rows = _pending_with_review(db, kind, 5, threshold, verdicts)
        appeal_users: dict[int, User] = {}
        if kind == "appeal" and rows:
            uids = {row.user_id for row, _ in rows}
            appeal_users = {
                u.id: u
                for u in db.scalars(select(User).where(User.id.in_(uids))).all()
            }
        for row, review in rows:
            if not _auto_apply_allowed(kind, review.verdict):
                continue  # 双保险：SQL 已按可执行的结论过滤过
            try:
                if kind == "appeal":
                    target = appeal_users.get(row.user_id)
                    if target and (target.role == 1 or target.is_super):
                        continue  # 管理员申诉永远人工
                apply(
                    db,
                    kind,
                    row.id,
                    admin=SimpleNamespace(id=None, is_super=False),
                    reply="",
                    auto=True,
                )
            except Exception:
                db.rollback()
                log.warning("AI 自动处置失败：%s #%s", kind, row.id, exc_info=True)


def _auto_audit_new(db: Session, cfg: dict) -> None:
    """新的待审项：先跑 AI，结论明确且达到阈值就直接处置。"""
    threshold = int(cfg.get("autoMinConfidence") or 90)
    for kind in KINDS:
        rows = _pending_without_review(db, kind, 5)
        # 批量预加载申诉对象关联的用户，避免循环里逐行 db.get(User)
        user_map = {}
        if kind == "appeal" and rows:
            user_ids = {r.user_id for r in rows}
            user_map = {
                u.id: u
                for u in db.scalars(select(User).where(User.id.in_(user_ids))).all()
            }
        for row in rows:
            try:
                if kind == "appeal":
                    target = user_map.get(row.user_id)
                    if target and (target.role == 1 or target.is_super):
                        continue  # 管理员申诉永远人工
                result = run(db, kind, row.id, admin_id=None, auto=True, _config=cfg)
                if (
                    result["verdict"] in ("approve", "reject")
                    and result["confidence"] >= threshold
                    and _auto_apply_allowed(kind, result["verdict"])
                ):
                    apply(
                        db,
                        kind,
                        row.id,
                        admin=SimpleNamespace(id=None, is_super=False),
                        reply="",
                        auto=True,
                    )
            except Exception:
                db.rollback()
                log.warning("AI 自动审核失败：%s #%s", kind, row.id, exc_info=True)


def _auto_cycle(db: Session, cfg: dict) -> None:
    """完整跑一轮：先采纳已有结论，再审核新条目（测试和手动触发用）。"""
    _auto_adopt(db, cfg)
    _auto_audit_new(db, cfg)


def _loop() -> None:
    global _last_run
    # 周期任务做多实例租约：每 5 秒续租并检查配置，只有 leader 真正调用模型/处置
    leader = shared_state.LeaderLease("leader:ai-audit-auto", ttl=30)
    while True:
        # 5 秒一轮：支持「秒」级间隔；配置读取很轻，不需要更密的轮询
        time.sleep(5)
        try:
            if not leader.try_acquire():
                continue
            with db_failover.current_sessionmaker()() as db:
                cfg = ai_audit_config.resolved(db)
                if not (cfg.get("enabled") and cfg.get("autoEnabled")):
                    continue
                if not ai_audit_config.ready(cfg):
                    continue
                interval = max(5, int(cfg.get("autoIntervalSeconds") or 300))
                now = time.time()
                # 已有结论的待审项每 5 秒检查一次，打开自动处置后不用等间隔
                _auto_adopt(db, cfg)
                if now - _last_run >= interval:
                    _last_run = now
                    _auto_audit_new(db, cfg)
        except Exception:
            log.exception("AI 审核自动处置循环失败")


def start_auto_loop() -> None:
    """幂等启动；分离部署的两个实例只会跑一个线程。"""
    global _started
    if _started:
        return
    _started = True
    threading.Thread(target=_loop, name="ai-audit-auto", daemon=True).start()
