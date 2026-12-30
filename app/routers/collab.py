"""协作共享文件夹：把 owner 的某个文件夹按 read / write 授权给其他用户。

数据仍留在 owner 的网盘树里（不复制、不占协作者配额）；这里提供独立入口
校验「目标节点确实位于被授权文件夹子树内」，再以 owner 身份调用 node_service。
"""

from __future__ import annotations

import hashlib
import time
import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from .. import node_service as ns
from .. import notice_service
from .. import shared_state
from .. import storage
from .. import upload_reserve
from ..config import settings
from ..db import get_db
from ..deps import get_current_user
from ..models import FolderCollaborator, Node, NodePermission, NodeVersion, User
from ..schemas import CollabInviteIn, FolderIn, RenameIn
from ..security import check_origin, normalize_name
from ..settings_store import get_int
from ..user_service import ensure_settings, log_action

router = APIRouter(prefix="/api/collab", tags=["collab"])

DbSession = Annotated[Session, Depends(get_db)]
CurrentUser = Annotated[User, Depends(get_current_user)]


def _user_brief(db: Session, user_id: int) -> dict:
    user = db.get(User, user_id)
    if user is None:
        return {"id": user_id, "username": "", "displayName": "已注销用户", "avatarUrl": None}
    return {
        "id": user.id,
        "username": user.username,
        "displayName": user.display_name or user.username,
        "avatarUrl": f"/api/avatar/{user.avatar}" if user.avatar else None,
    }


def _folder_access(
    db: Session, user: User, folder_id: int, *, write: bool = False
) -> tuple[Node, str]:
    folder = db.get(Node, int(folder_id))
    if (
        not folder
        or folder.type != "folder"
        or folder.deleted_at is not None
        or folder.quick_owned
    ):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "协作文件夹不存在")
    if folder.user_id == user.id:
        return folder, "owner"
    row = db.scalar(
        select(FolderCollaborator).where(
            FolderCollaborator.folder_id == folder.id,
            FolderCollaborator.user_id == user.id,
        )
    )
    if row is None:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "无权访问这个协作文件夹")
    if write and row.permission != "write":
        raise HTTPException(status.HTTP_403_FORBIDDEN, "该协作文件夹为只读权限")
    return folder, row.permission


def _inside(db: Session, folder: Node, node: Node) -> bool:
    if node.user_id != folder.user_id:
        return False
    cur: Node | None = node
    seen: set[int] = set()
    while cur is not None and len(seen) <= 70:
        if cur.id == folder.id:
            return True
        if cur.id in seen or cur.parent_id is None:
            return False
        seen.add(cur.id)
        cur = db.get(Node, cur.parent_id)
    return False


def _node_in_folder(db: Session, folder: Node, node_id: int) -> Node:
    node = db.get(Node, int(node_id))
    if not node or node.deleted_at is not None or not _inside(db, folder, node):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "文件不存在或不在协作文件夹内")
    return node


def _parent_in_folder(db: Session, folder: Node, parent_id: int | None) -> int:
    target = folder.id if parent_id is None else int(parent_id)
    parent = _node_in_folder(db, folder, target)
    if parent.type != "folder":
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "目标不是文件夹")
    return parent.id


def _relative_breadcrumb(db: Session, folder: Node, parent_id: int) -> list[dict]:
    trail: list[dict] = []
    cur: Node | None = db.get(Node, parent_id)
    seen: set[int] = set()
    while cur is not None and cur.id != folder.id and len(seen) < 70:
        if cur.id in seen:
            break
        seen.add(cur.id)
        trail.append({"id": cur.id, "name": cur.name})
        cur = db.get(Node, cur.parent_id) if cur.parent_id else None
    trail.reverse()
    return [{"id": folder.id, "name": folder.name}, *trail]


def _member_payload(row: FolderCollaborator, db: Session) -> dict:
    return {
        "id": row.id,
        "folderId": row.folder_id,
        "userId": row.user_id,
        "permission": row.permission,
        "createdAt": row.created_at.isoformat() + "Z" if row.created_at else None,
        "user": _user_brief(db, row.user_id),
    }


def _node_access(db: Session, user: User, node_id: int, *, write: bool = False) -> tuple[Node, str]:
    """单节点访问判定：所有者、单文件授权或所在文件夹协作授权（取最高权限）。"""
    node = db.get(Node, int(node_id))
    if not node or node.deleted_at is not None or node.quick_owned:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "文件不存在或无权访问")
    if node.user_id == user.id:
        return node, "owner"
    perm = db.scalar(
        select(NodePermission.permission).where(
            NodePermission.node_id == node.id, NodePermission.user_id == user.id
        )
    )
    best = perm or ""
    # 祖先文件夹上的协作权限也覆盖子树
    cur = node
    seen: set[int] = set()
    while cur is not None and cur.parent_id is not None and len(seen) <= 70:
        if cur.id in seen:
            break
        seen.add(cur.id)
        parent = db.get(Node, cur.parent_id)
        if not parent or parent.deleted_at is not None or parent.quick_owned:
            break
        if parent.type == "folder":
            row = db.scalar(
                select(FolderCollaborator).where(
                    FolderCollaborator.folder_id == parent.id,
                    FolderCollaborator.user_id == user.id,
                )
            )
            if row is not None:
                best = "write" if row.permission == "write" else (best or "read")
        cur = parent
    if not best:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "无权访问该文件")
    if write and best != "write":
        raise HTTPException(status.HTTP_403_FORBIDDEN, "该文件为只读权限")
    return node, best


_LOCK_PREFIX = "collab:lock:"
_LOCK_TTL = 60


def _lock_key(node_id: int) -> str:
    return f"{_LOCK_PREFIX}{int(node_id)}"


def _lock_info(node_id: int) -> dict | None:
    lock = shared_state.get_json(_lock_key(node_id))
    return lock if isinstance(lock, dict) and lock.get("token") else None


def _ensure_lock_free(node_id: int, user_id: int) -> None:
    lock = _lock_info(node_id)
    if lock and int(lock.get("userId") or 0) != int(user_id):
        raise HTTPException(
            status.HTTP_423_LOCKED,
            {
                "code": "collab_locked",
                "message": "文件正在被其他协作者编辑，请稍后再试",
                "holder": lock.get("user") or {"id": lock.get("userId")},
            },
        )


def _ensure_subtree_lock_free(db: Session, node: Node, user_id: int) -> None:
    """删整个文件夹时，子树里任何一个被他人锁定的文件都要拦住。"""
    _ensure_lock_free(node.id, user_id)
    if node.type != "folder":
        return
    ids = ns.subtree_ids(db, node.user_id, node.id, include_deleted=False)
    for nid in ids:
        if int(nid) != int(node.id):
            _ensure_lock_free(nid, user_id)


def _node_permission_payload(row: NodePermission, db: Session) -> dict:
    return {
        "id": row.id,
        "nodeId": row.node_id,
        "userId": row.user_id,
        "permission": row.permission,
        "createdAt": row.created_at.isoformat() + "Z" if row.created_at else None,
        "user": _user_brief(db, row.user_id),
    }


@router.get("/folders")
def list_collab_folders(db: DbSession, user: CurrentUser) -> dict:
    """我收到的协作文件夹 + 我分享出去的文件夹（带成员数）。"""
    incoming_rows = db.scalars(
        select(FolderCollaborator).where(FolderCollaborator.user_id == user.id)
    ).all()
    incoming: list[dict] = []
    for row in incoming_rows:
        folder = db.get(Node, row.folder_id)
        if (
            not folder
            or folder.type != "folder"
            or folder.deleted_at is not None
            or folder.quick_owned
        ):
            continue
        incoming.append(
            {
                "folderId": folder.id,
                "name": folder.name,
                "owner": _user_brief(db, folder.user_id),
                "permission": row.permission,
                "createdAt": row.created_at.isoformat() + "Z" if row.created_at else None,
            }
        )
    owned_rows = db.scalars(
        select(FolderCollaborator).where(FolderCollaborator.owner_id == user.id)
    ).all()
    counts: dict[int, int] = {}
    for row in owned_rows:
        counts[row.folder_id] = counts.get(row.folder_id, 0) + 1
    outgoing: list[dict] = []
    for folder_id, count in counts.items():
        folder = db.get(Node, folder_id)
        if not folder or folder.deleted_at is not None:
            continue
        outgoing.append(
            {"folderId": folder.id, "name": folder.name, "memberCount": count}
        )
    return {
        "incoming": incoming,
        "outgoing": outgoing,
        "canCreate": True,
    }


@router.get("/{folder_id}/nodes")
def list_nodes(
    folder_id: int,
    db: DbSession,
    user: CurrentUser,
    parentId: int | None = Query(default=None),
    sort: str = Query(default="name", pattern="^(name|size|updated|created)$"),
    order: str = Query(default="asc", pattern="^(asc|desc)$"),
    limit: int = Query(default=200, ge=1, le=1000),
    offset: int = Query(default=0, ge=0),
) -> dict:
    folder, permission = _folder_access(db, user, folder_id)
    parent_id = _parent_in_folder(db, folder, parentId)
    total = ns.count_children(db, folder.user_id, parent_id)
    items = ns.list_children(
        db,
        folder.user_id,
        parent_id,
        sort,
        order,
        is_admin=False,
        limit=limit,
        offset=offset,
    )
    next_offset = offset + len(items)
    has_more = next_offset < total
    return {
        "folder": {
            "id": folder.id,
            "name": folder.name,
            "owner": _user_brief(db, folder.user_id),
            "permission": permission,
            "canWrite": permission in ("owner", "write"),
        },
        "parentId": parent_id,
        "breadcrumb": _relative_breadcrumb(db, folder, parent_id),
        "items": items,
        "total": total,
        "offset": offset,
        "limit": limit,
        "hasMore": has_more,
        "nextOffset": next_offset if has_more else None,
    }


@router.get("/{folder_id}/nodes/{node_id}/download")
def download_node(
    folder_id: int,
    node_id: int,
    request: Request,
    db: DbSession,
    user: CurrentUser,
):
    folder, _ = _folder_access(db, user, folder_id)
    node = _node_in_folder(db, folder, node_id)
    if node.type != "file" or not node.blob_sha256:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "文件夹不支持直接下载")
    path = storage.blob_path(node.blob_sha256)
    if not path.is_file():
        raise HTTPException(status.HTTP_404_NOT_FOUND, "文件内容缺失")
    return storage.file_response(path, node.name, node.mime, request)


@router.get("/{folder_id}/nodes/{node_id}/text")
def preview_text(
    folder_id: int,
    node_id: int,
    db: DbSession,
    user: CurrentUser,
    max_bytes: int = Query(default=1_000_000, ge=1024, le=4_000_000),
) -> dict:
    folder, _ = _folder_access(db, user, folder_id)
    node = _node_in_folder(db, folder, node_id)
    if node.type != "file" or not node.blob_sha256:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "文件夹不支持在线预览")
    if ns.preview_kind(node, is_admin=False) not in ("text", "markdown"):
        raise HTTPException(status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, "该文件不是文本类型")
    try:
        return storage.text_payload(storage.blob_path(node.blob_sha256), max_bytes)
    except ValueError:
        raise HTTPException(status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, "这是二进制文件，无法按文本预览") from None


@router.post("/{folder_id}/nodes/folder", status_code=status.HTTP_201_CREATED)
def create_folder(
    folder_id: int,
    payload: FolderIn,
    request: Request,
    db: DbSession,
    user: CurrentUser,
) -> dict:
    check_origin(request)
    folder, _ = _folder_access(db, user, folder_id, write=True)
    parent_id = _parent_in_folder(db, folder, payload.parent_id)
    owner = db.get(User, folder.user_id)
    if owner is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "文件夹所有者不存在")
    name = normalize_name(payload.name)
    node = ns.create_folder(db, owner, parent_id, name)
    log_action(
        db,
        "collab_folder_create",
        user.id,
        {"folderId": folder.id, "parentId": parent_id, "name": node.name},
        request,
    )
    db.commit()
    db.refresh(node)
    return {"node": ns.node_payload(node)}


@router.patch("/{folder_id}/nodes/{node_id}")
def rename_node(
    folder_id: int,
    node_id: int,
    payload: RenameIn,
    request: Request,
    db: DbSession,
    user: CurrentUser,
) -> dict:
    check_origin(request)
    folder, _ = _folder_access(db, user, folder_id, write=True)
    node = _node_in_folder(db, folder, node_id)
    if node.id == folder.id:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "不能通过协作入口重命名根文件夹")
    _ensure_lock_free(node.id, user.id)
    owner = db.get(User, folder.user_id)
    if owner is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "文件夹所有者不存在")
    ns.rename_node(db, owner, node, normalize_name(payload.name))
    log_action(
        db,
        "node_rename",
        user.id,
        {"folderId": folder.id, "id": node.id, "name": node.name, "via": "collab"},
        request,
    )
    db.commit()
    db.refresh(node)
    return {"node": ns.node_payload(node)}


@router.delete("/{folder_id}/nodes/{node_id}")
def delete_node(
    folder_id: int,
    node_id: int,
    request: Request,
    db: DbSession,
    user: CurrentUser,
) -> dict:
    check_origin(request)
    folder, _ = _folder_access(db, user, folder_id, write=True)
    node = _node_in_folder(db, folder, node_id)
    if node.id == folder.id:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "不能通过协作入口删除根文件夹")
    _ensure_subtree_lock_free(db, node, user.id)
    owner = db.get(User, folder.user_id)
    if owner is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "文件夹所有者不存在")
    trash_on = ensure_settings(db, owner.id).trash_enabled
    if trash_on:
        removed = ns.soft_delete(db, owner, node)
        action = "node_delete"
    else:
        removed = ns.purge_node(db, owner, node)
        action = "node_delete_permanent"
    ns.recalc_usage(db, owner)
    log_action(
        db,
        action,
        user.id,
        {"folderId": folder.id, "id": node.id, "name": node.name, "via": "collab"},
        request,
    )
    db.commit()
    return {"deleted": True, "items": removed, "trash": trash_on}


@router.post("/{folder_id}/nodes/upload")
async def upload_node(
    folder_id: int,
    request: Request,
    db: DbSession,
    user: CurrentUser,
    name: str = Query(..., min_length=1, max_length=255),
    parentId: int | None = Query(default=None),
) -> dict:
    check_origin(request)
    folder, _ = _folder_access(db, user, folder_id, write=True)
    target_parent = _parent_in_folder(db, folder, parentId)
    filename = normalize_name(name)
    owner = db.get(User, folder.user_id)
    if owner is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "文件夹所有者不存在")

    declared = request.headers.get("content-length")
    expected = int(declared) if declared and declared.isascii() and declared.isdigit() else 0
    max_size = get_int(db, "max_file_size_bytes") or settings.max_file_size_bytes
    if expected and expected > max_size:
        raise HTTPException(
            status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            f"文件超过单文件上限（{max_size // 1024 // 1024} MB）",
        )
    reservation = upload_reserve.reserve(
        db,
        owner,
        expected if expected else max_size,
        allow_partial=not bool(expected),
    )
    if reservation is None:
        raise HTTPException(
            status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, "所有者存储空间不足"
        )
    reserve_token, allowed = reservation
    tmp = storage.new_tmp_path()
    digest = hashlib.sha256()
    written = 0
    committed = False
    try:
        try:
            with tmp.open("wb") as fh:
                async for block in request.stream():
                    if not block:
                        continue
                    written += len(block)
                    if written > max_size:
                        raise HTTPException(
                            status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                            f"文件超过单文件上限（{max_size // 1024 // 1024} MB）",
                        )
                    if written > allowed:
                        raise HTTPException(
                            status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, "所有者存储空间不足"
                        )
                    digest.update(block)
                    fh.write(block)
            sha = digest.hexdigest()
            _parent_in_folder(db, folder, target_parent)
            ns.require_parent(db, owner.id, target_parent)
            storage.commit_tmp(tmp, sha)
        finally:
            tmp.unlink(missing_ok=True)
        header_mime = (request.headers.get("x-file-mime") or "").strip()[:127] or None
        node = ns.create_file(db, owner, target_parent, filename, sha, written, header_mime)
        ns.recalc_usage(db, owner)
        log_action(
            db,
            "node_upload",
            user.id,
            {"name": node.name, "size": written, "via": "collab", "folderId": folder.id},
            request,
        )
        db.commit()
        committed = True
        db.refresh(node)
        return {"node": ns.node_payload(node)}
    finally:
        if not committed:
            db.rollback()
        upload_reserve.release(db, reserve_token)


@router.get("/{folder_id}/members")
def list_members(folder_id: int, db: DbSession, user: CurrentUser) -> dict:
    folder, permission = _folder_access(db, user, folder_id)
    rows = db.scalars(
        select(FolderCollaborator)
        .where(FolderCollaborator.folder_id == folder.id)
        .order_by(FolderCollaborator.id.asc())
    ).all()
    return {
        "folderId": folder.id,
        "name": folder.name,
        "permission": permission,
        "owner": _user_brief(db, folder.user_id),
        "members": [_member_payload(row, db) for row in rows],
    }


@router.post("/{folder_id}/members")
def invite_member(
    folder_id: int,
    payload: CollabInviteIn,
    request: Request,
    db: DbSession,
    user: CurrentUser,
) -> dict:
    """只有文件夹所有者能添加/修改协作者权限。"""
    check_origin(request)
    folder = db.get(Node, int(folder_id))
    if (
        not folder
        or folder.type != "folder"
        or folder.deleted_at is not None
        or folder.quick_owned
    ):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "文件夹不存在")
    if folder.user_id != user.id:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "只有文件夹所有者能管理协作成员")
    ident = payload.username.strip().lower()
    target = db.scalar(
        select(User).where(
            (func.lower(User.username) == ident)
            | (func.lower(func.coalesce(User.email, "")) == ident)
        )
    )
    if target is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "用户不存在")
    if target.id == user.id:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "不需要邀请自己")
    if target.banned:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "该账号当前不可协作")
    row = db.scalar(
        select(FolderCollaborator).where(
            FolderCollaborator.folder_id == folder.id,
            FolderCollaborator.user_id == target.id,
        )
    )
    if row is None:
        row = FolderCollaborator(
            folder_id=folder.id,
            owner_id=user.id,
            user_id=target.id,
            permission=payload.permission,
        )
        db.add(row)
    else:
        row.permission = payload.permission
    db.flush()
    notice_service.notify(
        db,
        target.id,
        "system",
        "协作文件夹邀请",
        f"{user.display_name or user.username} 邀请你以「{payload.permission}」权限协作文件夹「{folder.name}」",
        "",
        "user",
    )
    log_action(
        db,
        "collab_invite",
        user.id,
        {"folderId": folder.id, "userId": target.id, "permission": payload.permission},
        request,
    )
    db.commit()
    return {"member": _member_payload(row, db)}


@router.delete("/{folder_id}/members/{member_user_id}")
def remove_member(
    folder_id: int,
    member_user_id: int,
    request: Request,
    db: DbSession,
    user: CurrentUser,
) -> dict:
    check_origin(request)
    folder = db.get(Node, int(folder_id))
    if (
        not folder
        or folder.type != "folder"
        or folder.deleted_at is not None
        or folder.quick_owned
    ):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "文件夹不存在")
    if folder.user_id != user.id:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "只有文件夹所有者能管理协作成员")
    result = db.execute(
        delete(FolderCollaborator).where(
            FolderCollaborator.folder_id == folder.id,
            FolderCollaborator.user_id == int(member_user_id),
        )
    )
    if not result.rowcount:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "成员不存在")
    log_action(
        db,
        "collab_remove",
        user.id,
        {"folderId": folder.id, "userId": int(member_user_id)},
        request,
    )
    db.commit()
    return {"removed": True}


# --------------------------------------------------------------------------- #
# 单文件粒度授权 / 版本对比 / 实时协作锁
# --------------------------------------------------------------------------- #
@router.get("/files")
def list_collab_files(db: DbSession, user: CurrentUser) -> dict:
    """单文件维度的协作：收到给我的 + 我共享出去的文件。"""
    incoming_rows = db.scalars(
        select(NodePermission).where(NodePermission.user_id == user.id)
    ).all()
    incoming: list[dict] = []
    for row in incoming_rows:
        node = db.get(Node, row.node_id)
        if not node or node.type != "file" or node.deleted_at is not None or node.quick_owned:
            continue
        incoming.append(
            {
                "nodeId": node.id,
                "name": node.name,
                "size": int(node.size or 0),
                "owner": _user_brief(db, node.user_id),
                "permission": row.permission,
                "createdAt": row.created_at.isoformat() + "Z" if row.created_at else None,
            }
        )
    owned_rows = db.scalars(
        select(NodePermission).where(NodePermission.owner_id == user.id)
    ).all()
    counts: dict[int, int] = {}
    for row in owned_rows:
        counts[row.node_id] = counts.get(row.node_id, 0) + 1
    outgoing: list[dict] = []
    for node_id, count in counts.items():
        node = db.get(Node, node_id)
        if not node or node.type != "file" or node.deleted_at is not None:
            continue
        outgoing.append(
            {"nodeId": node.id, "name": node.name, "memberCount": count}
        )
    return {"incoming": incoming, "outgoing": outgoing}


def _own_file(db: Session, user: User, node_id: int) -> Node:
    node = db.get(Node, int(node_id))
    if not node or node.deleted_at is not None or node.quick_owned:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "文件不存在")
    if node.user_id != user.id:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "只有文件所有者能管理协作权限")
    if node.type != "file":
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "单文件权限仅支持文件，请使用协作文件夹")
    return node


@router.get("/nodes/{node_id}/permissions")
def list_node_permissions(node_id: int, db: DbSession, user: CurrentUser) -> dict:
    node = _own_file(db, user, node_id)
    rows = db.scalars(
        select(NodePermission)
        .where(NodePermission.node_id == node.id)
        .order_by(NodePermission.id.asc())
    ).all()
    return {
        "nodeId": node.id,
        "name": node.name,
        "owner": _user_brief(db, node.user_id),
        "members": [_node_permission_payload(row, db) for row in rows],
    }


@router.post("/nodes/{node_id}/permissions")
def grant_node_permission(
    node_id: int,
    payload: CollabInviteIn,
    request: Request,
    db: DbSession,
    user: CurrentUser,
) -> dict:
    check_origin(request)
    node = _own_file(db, user, node_id)
    ident = payload.username.strip().lower()
    target = db.scalar(
        select(User).where(
            (func.lower(User.username) == ident)
            | (func.lower(func.coalesce(User.email, "")) == ident)
        )
    )
    if target is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "用户不存在")
    if target.id == user.id:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "不需要授权给自己")
    if target.banned:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "该账号当前不可协作")
    row = db.scalar(
        select(NodePermission).where(
            NodePermission.node_id == node.id, NodePermission.user_id == target.id
        )
    )
    if row is None:
        row = NodePermission(
            node_id=node.id,
            owner_id=user.id,
            user_id=target.id,
            permission=payload.permission,
        )
        db.add(row)
    else:
        row.permission = payload.permission
    db.flush()
    notice_service.notify(
        db,
        target.id,
        "system",
        "文件协作邀请",
        f"{user.display_name or user.username} 邀请你以「{payload.permission}」权限协作文件「{node.name}」",
        "",
        "user",
    )
    log_action(
        db,
        "collab_file_invite",
        user.id,
        {"nodeId": node.id, "userId": target.id, "permission": payload.permission},
        request,
    )
    db.commit()
    return {"member": _node_permission_payload(row, db)}


@router.delete("/nodes/{node_id}/permissions/{member_user_id}")
def revoke_node_permission(
    node_id: int,
    member_user_id: int,
    request: Request,
    db: DbSession,
    user: CurrentUser,
) -> dict:
    check_origin(request)
    node = _own_file(db, user, node_id)
    result = db.execute(
        delete(NodePermission).where(
            NodePermission.node_id == node.id,
            NodePermission.user_id == int(member_user_id),
        )
    )
    if not result.rowcount:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "成员不存在")
    log_action(
        db,
        "collab_file_remove",
        user.id,
        {"nodeId": node.id, "userId": int(member_user_id)},
        request,
    )
    db.commit()
    return {"removed": True}


@router.get("/nodes/{node_id}/download")
def download_shared_file(
    node_id: int, request: Request, db: DbSession, user: CurrentUser
):
    node, _ = _node_access(db, user, node_id)
    if node.type != "file" or not node.blob_sha256:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "文件夹不支持直接下载")
    path = storage.blob_path(node.blob_sha256)
    if not path.is_file():
        raise HTTPException(status.HTTP_404_NOT_FOUND, "文件内容缺失")
    return storage.file_response(path, node.name, node.mime, request)


@router.get("/nodes/{node_id}/text")
def preview_shared_text(
    node_id: int,
    db: DbSession,
    user: CurrentUser,
    max_bytes: int = Query(default=1_000_000, ge=1024, le=4_000_000),
) -> dict:
    node, _ = _node_access(db, user, node_id)
    if node.type != "file" or not node.blob_sha256:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "文件夹不支持在线预览")
    if ns.preview_kind(node, is_admin=False) not in ("text", "markdown"):
        raise HTTPException(status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, "该文件不是文本类型")
    try:
        return storage.text_payload(storage.blob_path(node.blob_sha256), max_bytes)
    except ValueError:
        raise HTTPException(status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, "这是二进制文件，无法按文本预览") from None


@router.get("/nodes/{node_id}/versions")
def list_shared_versions(node_id: int, db: DbSession, user: CurrentUser) -> dict:
    node, _ = _node_access(db, user, node_id)
    if node.type != "file":
        return {"items": [], "total": 0}
    rows = db.scalars(
        select(NodeVersion)
        .where(NodeVersion.node_id == node.id, NodeVersion.user_id == node.user_id)
        .order_by(NodeVersion.id.desc())
    ).all()
    return {
        "items": [
            {
                "id": v.id,
                "nodeId": v.node_id,
                "name": v.name,
                "size": int(v.size or 0),
                "mime": v.mime,
                "createdAt": v.created_at.isoformat() + "Z" if v.created_at else None,
            }
            for v in rows
        ],
        "total": len(rows),
    }


@router.get("/nodes/{node_id}/versions/diff")
def diff_shared_versions(
    node_id: int,
    db: DbSession,
    user: CurrentUser,
    from_version: str = Query(default="current", alias="from"),
    to_version: str = Query(default="current", alias="to"),
) -> dict:
    node, _ = _node_access(db, user, node_id)
    return ns.version_diff(db, node, from_version, to_version)


@router.get("/nodes/{node_id}/lock")
def shared_lock_status(node_id: int, db: DbSession, user: CurrentUser) -> dict:
    node, perm = _node_access(db, user, node_id)
    lock = _lock_info(node.id)
    return {
        "nodeId": node.id,
        "permission": perm,
        "locked": bool(lock),
        "lock": lock,
        "mine": bool(lock and int(lock.get("userId") or 0) == user.id),
    }


@router.post("/nodes/{node_id}/lock")
def acquire_shared_lock(node_id: int, request: Request, db: DbSession, user: CurrentUser) -> dict:
    """协作编辑锁：同用户重复调用续租并返回同一 token，其他用户 423。"""
    check_origin(request)
    node, _ = _node_access(db, user, node_id, write=True)
    key = _lock_key(node.id)
    # 共享锁的读-改-写必须串行：两个请求同时看到“无锁”会互相覆盖。
    try:
        with shared_state.distributed_lock(f"collab:lock:mutex:{node.id}", ttl=5.0, timeout=2.0):
            lock = _lock_info(node.id)
            if lock and int(lock.get("userId") or 0) != user.id:
                raise HTTPException(
                    status.HTTP_423_LOCKED,
                    {
                        "code": "collab_locked",
                        "message": "文件正在被其他协作者编辑，请稍后再试",
                        "holder": lock.get("user") or {"id": lock.get("userId")},
                    },
                )
            token = str(lock.get("token")) if lock else f"collab-{uuid.uuid4().hex}"
            now = time.time()
            data = {
                "nodeId": node.id,
                "userId": user.id,
                "user": _user_brief(db, user.id),
                "token": token,
                "acquiredAt": now,
                "ttl": _LOCK_TTL,
            }
            shared_state.set_json(key, data, _LOCK_TTL)
    except TimeoutError:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "系统繁忙，请稍后重试") from None
    return {
        "locked": True,
        "nodeId": node.id,
        "token": token,
        "ttl": _LOCK_TTL,
        "lock": data,
    }


@router.delete("/nodes/{node_id}/lock")
def release_shared_lock(
    node_id: int,
    request: Request,
    db: DbSession,
    user: CurrentUser,
    token: str = Query(default="", max_length=128),
) -> dict:
    check_origin(request)
    node, _ = _node_access(db, user, node_id)
    try:
        with shared_state.distributed_lock(f"collab:lock:mutex:{node.id}", ttl=5.0, timeout=2.0):
            lock = _lock_info(node.id)
            if not lock:
                return {"released": True, "wasLocked": False}
            if int(lock.get("userId") or 0) != user.id and node.user_id != user.id:
                raise HTTPException(status.HTTP_403_FORBIDDEN, "只有持锁者或文件所有者能释放锁")
            if token and str(lock.get("token")) != token:
                raise HTTPException(status.HTTP_409_CONFLICT, "锁令牌不匹配")
            shared_state.delete(_lock_key(node.id))
    except TimeoutError:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "系统繁忙，请稍后重试") from None
    return {"released": True, "wasLocked": True}

