"""封禁申诉：被ban用户提交、管理员审核。

被ban的人拿不到正常会话（`get_current_user` 会 403），所以这里单独认三种身份：

1. 登录被拒时下发的短期票据（query / body / cookie 均可）；
2. 还在线的封禁会话 cookie —— 弹窗点「去申诉」时用这个；
3. 管理员的正常会话 —— 只用于审核接口。
"""

from __future__ import annotations

from datetime import timedelta
from urllib.parse import unquote

from fastapi import (
    APIRouter,
    Depends,
    Header,
    HTTPException,
    Query,
    Request,
    Response,
    status,
)
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .. import appeal_attach_service as attach_svc
from .. import admin_auth, admin_permissions, ban_service
from .. import ai_audit_service
from .. import notice_service
from .. import session_service
from .. import settings_store
from .. import share_service, storage
from ..config import settings
from ..db import get_db
from ..deps import require_admin
from ..models import AdminAccount, AiAudit, AppealAttachment, BanAppeal, User, utcnow
from ..schemas import AdminAppealReviewIn, AppealAttachIn, BanAppealIn
from ..security import check_origin, decode_token, verify_ban_ticket
from ..user_service import iso, log_action

router = APIRouter(prefix="/api", tags=["ban"], dependencies=[Depends(admin_auth.admin_guard)])

BAN_COOKIE = ban_service.BAN_COOKIE
MAX_MESSAGE = 1000
# 24 小时内最多提交几条，默认 3；管理员可在后台「系统设置 → 功能 → 申诉」里改
APPEAL_PER_DAY = 3


def _from_ticket(db: Session, ticket: str) -> User | None:
    found = verify_ban_ticket(ticket.strip()) if ticket else None
    if not found:
        return None
    uid, stamp = found
    user = db.get(User, uid)
    if user is None:
        return None
    # 改过密码 / 被强制下线后旧票据就作废了
    if str(int(user.token_version)) != stamp:
        return None
    return user


def _from_session(request: Request, db: Session) -> User | None:
    token = request.cookies.get(settings.COOKIE_NAME)
    payload = decode_token(token) if token else None
    if not payload:
        return None
    user = db.get(User, int(payload.get("u", 0)))
    if user is None or int(payload.get("v", 0)) != user.token_version:
        return None
    # 和 get_current_user 一致：token 里带 sid 的，会话被撤销（设备管理里下线、
    # 退出登录）后这张 cookie 也不能再用来提交申诉 / 传附件。
    sid = payload.get("s")
    if sid:
        row = session_service.find_by_sid(db, str(sid))
        if row is None or row.user_id != user.id or row.revoked_at is not None:
            return None
    return user


def _resolve(request: Request, db: Session, ticket: str = "") -> User:
    """票据优先，其次会话；都不行就 401。"""
    ticket = ticket or request.cookies.get(BAN_COOKIE, "")
    user = _from_ticket(db, ticket) or _from_session(request, db)
    if user is None:
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED, "登录状态已失效，请重新登录后再试"
        )
    return user


def _require_uploader(db: Session, user: User) -> None:
    """只有「还在封禁中、且没有待审申诉」的账号能往申诉里加附件。"""
    if not user.banned:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "当前账号没有被封禁，不用提交申诉")
    if ban_service.pending_appeal(db, user.id):
        raise HTTPException(
            status.HTTP_409_CONFLICT, "已经提交过申诉，等这次审核结果出来再操作附件"
        )


@router.get("/ban/info")
def ban_info(
    request: Request, db: Session = Depends(get_db), ticket: str = Query(default="")
) -> dict:
    """封禁详情 + 最近一条申诉；已解封也能查（回来看审核结果）。"""
    user = _resolve(request, db, ticket)
    if user.banned and ban_service.lift_expired(db, user):
        log_action(db, "ban_expired", user.id, {"reason": "到期自动解封"}, request)
        db.commit()
    appeal = ban_service.latest_appeal(db, user.id)
    attachments = attach_svc.by_appeals(db, [appeal.id]).get(appeal.id, []) if appeal else []
    return {
        "username": user.username,
        "ban": ban_service.info(user),
        "appeal": ban_service.appeal_dict(appeal, attachments),
        # 申诉附件：三类开关与大小上限；暂存列表让刷新后还能接着提交
        "attach": attach_svc.public_config(db),
        "staged": attach_svc.staged(db, user.id) if user.banned else [],
    }


@router.post("/ban/appeal")
def submit_appeal(
    payload: BanAppealIn,
    request: Request,
    db: Session = Depends(get_db),
) -> dict:
    check_origin(request)
    user = _resolve(request, db, payload.ticket or "")
    message = (payload.message or "").strip()
    if not message:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "申诉内容不能为空")
    if len(message) > MAX_MESSAGE:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "申诉内容太长（最多 1000 字）")

    # 到期了就直接放行，没必要再走审核
    if ban_service.lift_expired(db, user):
        log_action(db, "ban_expired", user.id, {"reason": "到期自动解封"}, request)
        db.commit()
        return {"ok": True, "unbanned": True, "appeal": None}
    if not user.banned:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "当前账号没有被封禁，不用申诉")

    if ban_service.pending_appeal(db, user.id):
        raise HTTPException(status.HTTP_409_CONFLICT, "已经提交过申诉，正在等待管理员审核")

    since = utcnow() - timedelta(hours=24)
    recent = int(
        db.scalar(
            select(func.count())
            .select_from(BanAppeal)
            .where(BanAppeal.user_id == user.id, BanAppeal.created_at >= since)
        )
        or 0
    )
    limit = max(1, min(50, settings_store.get_int(db, "appeal_per_day") or APPEAL_PER_DAY))
    if recent >= limit:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            f"24 小时内最多提交 {limit} 条申诉，请稍后再试",
        )

    row = BanAppeal(
        user_id=user.id,
        message=message,
        status="pending",
        # 留个快照：通过后封禁原因会被清空
        ban_reason=user.ban_reason,
        ban_until=user.ban_until,
        created_at=utcnow(),
    )
    db.add(row)
    db.flush()
    # 暂存附件绑到这条申诉；类型被关/上限变小时会整体拒绝，连同申诉一起回滚
    bound = attach_svc.bind(db, user, row.id, payload.attachment_ids)
    notice_service.notify_admins(
        db,
        "appeal",
        "新的封禁申诉待审核",
        ((message or "").strip() + (f"（含 {len(bound)} 个附件）" if bound else ""))[:120],
        "#/admin/appeals",
    )
    log_action(
        db,
        "ban_appeal_submit",
        user.id,
        {"length": len(message), "attachments": len(bound)},
        request,
    )
    db.commit()
    db.refresh(row)
    return {"ok": True, "unbanned": False, "appeal": ban_service.appeal_dict(row, bound)}


# --------------------------------------------------------------------------- #
# 申诉附件：先查哈希（黑名单 / 秒传），需要时再裸 body 上传内容
# --------------------------------------------------------------------------- #
@router.post("/ban/appeal/attachment/prepare")
def prepare_attachment(
    payload: AppealAttachIn, request: Request, db: Session = Depends(get_db)
) -> dict:
    """选好文件后的第一步：类型/大小校验 → 黑名单 → 网盘是否已有同哈希。

    命中已有内容时直接返回 ``attachment``（秒传），否则返回 ``upload: true``
    让客户端把内容传上来。
    """
    check_origin(request)
    user = _resolve(request, db, payload.ticket)
    _require_uploader(db, user)
    return attach_svc.prepare(
        db, user, payload.kind, payload.name, payload.size, payload.sha256
    )


@router.post("/ban/appeal/attachment")
async def upload_attachment(
    request: Request,
    db: Session = Depends(get_db),
    ticket: str = Query(default=""),
    kind: str = Query(default=""),
    size: int = Query(default=0),
    sha256: str = Query(default=""),
    filename: str = Header(default="", alias="X-File-Name"),
) -> dict:
    """附件内容：裸 body 边收边写，超过该类上限立即中止。

    文件名放在 ``X-File-Name``（URL 编码）里，避免中文名进访问日志的查询串。
    声明的哈希只用于提前挡黑名单；落盘前服务端会按真实内容重算并核对。
    """
    check_origin(request)
    user = _resolve(request, db, ticket)
    _require_uploader(db, user)
    clean, info = attach_svc.validate(db, kind, unquote(filename or ""), size)
    digest = attach_svc.parse_sha(sha256)
    if share_service.is_blocked(db, digest):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, "该文件已被举报封禁，不能作为申诉附件"
        )
    label = attach_svc.KIND_LABEL[kind]
    too_large = HTTPException(
        status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
        f"{label}不能超过 {info['maxMb']} MB",
    )
    declared = request.headers.get("content-length", "")
    if declared.isascii() and declared.isdigit() and int(declared) > info["maxBytes"]:
        raise too_large
    tmp = storage.new_tmp_path()
    written = 0
    try:
        with tmp.open("wb") as out:
            async for chunk in request.stream():
                if not chunk:
                    continue
                written += len(chunk)
                if written > info["maxBytes"]:
                    raise too_large
                out.write(chunk)
        if written != size:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST, "文件大小与声明不一致，请重新选择"
            )
        return attach_svc.finish_upload(db, user, kind, clean, size, digest, tmp)
    finally:
        tmp.unlink(missing_ok=True)


@router.delete("/ban/appeal/attachment/{attachment_id}")
def delete_attachment(
    attachment_id: int,
    request: Request,
    db: Session = Depends(get_db),
    ticket: str = Query(default=""),
) -> dict:
    check_origin(request)
    user = _resolve(request, db, ticket)
    _require_uploader(db, user)
    attach_svc.drop_staged(db, user, attachment_id)
    return {"ok": True}


def _can_view_attachment(request: Request, db: Session, row: AppealAttachment, ticket: str) -> bool:
    """管理员看全部；附件主人用票据 / 封禁会话看自己的。

    cookie 直通也要走和 ``get_current_user`` 一样的会话校验：被设备下线（sid 撤销）
    或已封禁的旧 cookie 不能在 /api/me 401、却还能在这里按 id 枚举附件。
    管理员身份认独立的后台管理员会话（admin cookie）并校验 audit.appeals 权限；
    不再把普通用户会话上的旧版 role/is_super 标记当管理员凭证。
    """
    try:
        admin = admin_auth.resolve_admin(db, request)
    except HTTPException:
        admin = None
    if admin is not None and admin_permissions.has_permission(admin, "audit.appeals"):
        return True
    token = request.cookies.get(settings.COOKIE_NAME)
    payload = decode_token(token) if token else None
    if payload:
        user = db.get(User, int(payload.get("u", 0)))
        if user is not None and int(payload.get("v", 0)) == user.token_version:
            alive = not user.banned
            sid = payload.get("s")
            if alive and sid:
                sess = session_service.find_by_sid(db, str(sid))
                alive = bool(sess and sess.user_id == user.id and sess.revoked_at is None)
            if alive and user.id == row.user_id:
                return True
    viewer = _from_ticket(db, ticket or request.cookies.get(BAN_COOKIE, ""))
    if viewer is None:
        viewer = _from_session(request, db)
    return bool(viewer and viewer.id == row.user_id)


@router.get("/appeal/attachment/{attachment_id}")
def get_attachment(
    attachment_id: int,
    request: Request,
    db: Session = Depends(get_db),
    ticket: str = Query(default=""),
):
    """附件下载 / 预览。MIME 按扩展名重算，认不出的类型一律按文件下载。"""
    row = db.get(AppealAttachment, attachment_id)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "附件不存在")
    if not _can_view_attachment(request, db, row, ticket):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "没有权限查看这个附件")
    mime, inline = attach_svc.serve_type(row)
    path = storage.blob_path(row.sha256)
    return storage.file_response(path, row.name, mime, request, inline=inline)


@router.post("/ban/logout")
def ban_logout(request: Request, response: Response) -> dict:
    """被ban状态下的退出：正常登出接口会 403，这里只负责清 cookie。"""
    check_origin(request)
    response.delete_cookie(settings.COOKIE_NAME, path="/")
    response.delete_cookie(BAN_COOKIE, path="/")
    return {"ok": True}


# --------------------------------------------------------------------------- #
# 管理后台：申诉审核
# --------------------------------------------------------------------------- #
@router.get("/admin/appeals")
def list_appeals(
    db: Session = Depends(get_db),
    me: AdminAccount = Depends(require_admin),
    status_filter: str = Query(default="pending", alias="status", pattern="^(pending|approved|rejected|all)$"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100, alias="pageSize"),
) -> dict:
    conds = []
    if status_filter != "all":
        conds.append(BanAppeal.status == status_filter)
    total = int(
        db.scalar(select(func.count()).select_from(BanAppeal).where(*conds)) or 0
    )
    rows = db.execute(
        select(BanAppeal, User)
        .join(User, User.id == BanAppeal.user_id)
        .where(*conds)
        .order_by(BanAppeal.created_at.desc(), BanAppeal.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    ).all()

    attachments = attach_svc.by_appeals(db, [row.id for row, _user in rows])
    appeal_ids = [row.id for row, _user in rows]
    ai_map: dict[int, AiAudit] = {}
    if appeal_ids:
        for review in db.scalars(
            select(AiAudit).where(
                AiAudit.target_type == "appeal", AiAudit.target_id.in_(appeal_ids)
            )
        ).all():
            ai_map[review.target_id] = review
    items = []
    for row, user in rows:
        items.append(
            {
                "id": row.id,
                "message": row.message,
                "status": row.status,
                "reply": row.reply or "",
                "attachments": attachments.get(row.id, []),
                "banReason": row.ban_reason or "",
                "banUntil": iso(row.ban_until),
                "createdAt": iso(row.created_at),
                "handledAt": iso(row.handled_at),
                "userId": user.id,
                "username": user.username,
                "displayName": user.display_name or user.username,
                "role": user.role,
                "isSuper": bool(user.is_super),
                "banned": bool(user.banned),
                "currentBan": ban_service.info(user) if user.banned else None,
                "aiAudit": ai_audit_service.ai_dict(ai_map[row.id]) if row.id in ai_map else None,
            }
        )
    return {"items": items, "total": total, "page": page, "pageSize": page_size}


@router.post("/admin/appeals/{appeal_id}/review")
def review_appeal(
    appeal_id: int,
    payload: AdminAppealReviewIn,
    request: Request,
    db: Session = Depends(get_db),
    me: AdminAccount = Depends(require_admin),
) -> dict:
    check_origin(request)
    row = db.get(BanAppeal, appeal_id)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "申诉不存在")
    if row.status != "pending":
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "这条申诉已经处理过了")
    target = db.get(User, row.user_id)
    if target is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "账号不存在")
    if (target.role == 1 or target.is_super) and not me.is_super:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "只有超级管理员能处理管理员的申诉")
    ban_service.review_appeal(
        db,
        row,
        target,
        approve=payload.approve,
        reply=payload.reply,
        actor_id=me.id,
    )
    # 不踢会话：正在申诉页的本人下一次轮询就能直接回到网盘
    admin_auth.log_admin_action(
        db,
        "admin_appeal_approve" if payload.approve else "admin_appeal_reject",
        me.id,
        {"target": target.username, "appealId": row.id},
        request,
    )
    db.commit()
    return {
        "ok": True,
        "status": row.status,
        "appeal": ban_service.appeal_dict(
            row, attach_svc.by_appeals(db, [row.id]).get(row.id, [])
        ),
        "banned": bool(target.banned),
    }


@router.post("/admin/appeals/{appeal_id}/ai-reaudit")
def ai_reaudit_appeal(
    appeal_id: int,
    request: Request,
    db: Session = Depends(get_db),
    me: AdminAccount = Depends(require_admin),
) -> dict:
    """管理员在申诉列表里对某一条重新调用 AI 审核（不自动处置）。"""
    check_origin(request)
    try:
        return ai_audit_service.rerun_appeal(db, appeal_id, admin_id=me.id)
    except ai_audit_service.AiAuditError as exc:
        raise HTTPException(exc.status, exc.message) from None
