"""快传服务：扫码直传 / 站内快传 / 免登录取件码。

三种形态共用 `quick_transfers` 一张表，靠 kind 区分：

- **drop**：电脑上开一次会话拿到 token（二维码），手机扫码后凭 token 往指定目录上传，
  上传记在会话主人的配额里；会话到期或手动关闭即失效。
- **send**：把选中的文件 / 文件夹复制到另一个用户的网盘根目录，复用同一个 blob
  （只加引用、不复制物理数据），对方在「快传 → 收到」里看到记录。
- **pickup**：为若干文件生成 6 位取件码，任何人输码即可下载，到期 / 次数用完 / 手动撤销失效。
  只收文件，文件夹请走分享链接（分享页能浏览目录，取件页不重复造这个轮子）。
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import time
from collections import Counter
from datetime import datetime, timedelta

from fastapi import HTTPException, Request, Response, status
from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.orm import Session

from . import dl_ticket
from . import node_service as ns
from . import notice_service
from . import quota_service
from . import shared_state
from . import storage
from .models import (
    BlockedBlob,
    Node,
    NodeVersion,
    QuickPickupItem,
    QuickTransfer,
    ShareReport,
    User,
    UserSetting,
    utcnow,
)
from .settings_store import QUICK_COPY_TEMPLATE_DEFAULT, get_flag, get_int, get_value
from .security import client_ip, sign_resource, verify_resource
from .share_service import CODE_ALPHABET, is_blocked

DROP_MINUTES = (10, 30, 60, 120)
PICKUP_DAYS = (1, 3, 7, 30)
PICKUP_CODE_LEN = 6
FLASH_MESSAGE_MAX = 200
MAX_ITEMS = 100

# 与前端提示、管理后台文案保持一致：命中黑名单时对外只说这一句
BLOCKED_UPLOAD_MSG = "此文件包含法律禁止的内容，无法上传"
TERMS_REQUIRED_MSG = "请先阅读并同意快传使用规范"

# 取件码是可枚举的短口令，按 IP 限流：10 分钟内最多试 12 次，成功一次也不清空
_PICKUP_WINDOW = 10 * 60
_PICKUP_LIMIT = 12
_PICKUP_PREFIX = "quick:pickup:"
_PICKUP_TRIES_PREFIX = _PICKUP_PREFIX + "try:"
_PICKUP_INFLIGHT_PREFIX = _PICKUP_PREFIX + "inflight:"
_PICKUP_LOCK_PREFIX = _PICKUP_PREFIX + "lock:"


def _ip_slug(ip: str) -> str:
    return hashlib.sha256((ip or "").encode("utf-8", "replace")).hexdigest()[:32]


def _tries_name(ip: str) -> str:
    return f"{_PICKUP_TRIES_PREFIX}{_ip_slug(ip)}"


def _inflight_name(ip: str) -> str:
    return f"{_PICKUP_INFLIGHT_PREFIX}{_ip_slug(ip)}"


def _pickup_lock_name(ip: str) -> str:
    return f"{_PICKUP_LOCK_PREFIX}{_ip_slug(ip)}"


class _PickupTriesView:
    """测试兼容视图：把旧 _pickup_tries 的 deque 读写映射到共享状态。"""

    def __getitem__(self, ip: str):
        from collections import deque

        data = shared_state.get_json(_tries_name(ip))
        if not isinstance(data, list):
            raise KeyError(ip)
        return deque(float(x) for x in data if isinstance(x, (int, float)))

    def __setitem__(self, ip: str, stamps) -> None:
        values = [float(x) for x in stamps]
        if values:
            shared_state.set_json(_tries_name(ip), values, _PICKUP_WINDOW)
        else:
            shared_state.delete(_tries_name(ip))

    def __contains__(self, ip: str) -> bool:
        return shared_state.get_json(_tries_name(ip)) is not None

    def pop(self, ip: str, default=None):
        shared_state.delete(_tries_name(ip))
        return default

    def clear(self) -> None:
        shared_state.clear_prefix(_PICKUP_TRIES_PREFIX)

    def __len__(self) -> int:
        return shared_state.count_prefix(_PICKUP_TRIES_PREFIX)


_pickup_tries = _PickupTriesView()


class _PickupInflightView:
    """兼容旧测试/调用：按 IP 查看/清理在途计数。"""

    def pop(self, ip: str, default=None):
        shared_state.delete(_inflight_name(ip))
        return default

    def clear(self) -> None:
        shared_state.clear_prefix(_PICKUP_INFLIGHT_PREFIX)

    def __contains__(self, ip: str) -> bool:
        return shared_state.get_int(_inflight_name(ip)) > 0


_pickup_inflight = _PickupInflightView()


# --------------------------------------------------------------------------- #
# 工具
# --------------------------------------------------------------------------- #
def _iso(value) -> str | None:
    return value.isoformat() + "Z" if value else None


def _hint(minutes: int | None = None, days: int | None = None) -> datetime | None:
    if minutes:
        return utcnow() + timedelta(minutes=minutes)
    if days:
        return utcnow() + timedelta(days=days)
    return None


def _dead(qt: QuickTransfer) -> bool:
    return bool(qt.revoked or (qt.expires_at and qt.expires_at <= utcnow()))


def _expire_reason(qt: QuickTransfer) -> str:
    if qt.revoked:
        return "这个快传已被取消"
    return "这个快传已过期"


def is_dead(qt: QuickTransfer) -> bool:
    """对外用的名字：已取消或已过期，都不该再被使用。"""
    return _dead(qt)


def _nodes(db: Session, ids: list[int], user_id: int) -> list[Node]:
    if not ids:
        return []
    rows = db.scalars(select(Node).where(Node.id.in_(ids), Node.user_id == user_id)).all()
    order = {nid: idx for idx, nid in enumerate(ids)}
    rows = [n for n in rows if not n.deleted_at]
    rows.sort(key=lambda n: order.get(n.id, len(order)))
    return rows


def _summary(nodes: list[Node]) -> tuple[str, int, int]:
    total = sum(int(n.size or 0) for n in nodes if n.type == "file")
    if len(nodes) == 1:
        return nodes[0].name, total, 1
    return f"{len(nodes)} 个项目", total, len(nodes)


# --------------------------------------------------------------------------- #
# 使用规范：必须先同意，且上传内容要过黑名单
# --------------------------------------------------------------------------- #
def terms_of(db: Session, user_id: int) -> dict:
    row = db.get(UserSetting, user_id)
    at = row.quick_terms_at if row else None
    return {"accepted": at is not None, "acceptedAt": _iso(at)}


def accept_terms(db: Session, user: User) -> dict:
    row = db.get(UserSetting, user.id)
    if row is None:
        # 正常注册时会建，这里兜一下历史账号
        row = UserSetting(user_id=user.id)
        db.add(row)
    if row.quick_terms_at is None:
        row.quick_terms_at = utcnow()
        db.flush()
    return terms_of(db, user.id)


def require_terms(db: Session, user: User) -> None:
    """创建任何快传之前都要同意一次规范（后端把关，不只靠前端弹窗）。"""
    if terms_of(db, user.id)["accepted"]:
        return
    raise HTTPException(status.HTTP_403_FORBIDDEN, TERMS_REQUIRED_MSG)


def assert_upload_allowed(db: Session, sha256: str | None) -> None:
    """命中被举报确认的黑名单就不给传。

    只在服务端算出的哈希上判断（complete 阶段），客户端声明的哈希只当提前拦截，
    否则改个 sha256 就能绕过。
    """
    digest = (sha256 or "").strip().lower()
    if digest and is_blocked(db, digest):
        raise HTTPException(status.HTTP_403_FORBIDDEN, BLOCKED_UPLOAD_MSG)


def id_list(qt: QuickTransfer) -> list[int]:
    if not qt.node_ids:
        return []
    try:
        data = json.loads(qt.node_ids)
    except (TypeError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    return [
        int(x)
        for x in data
        if isinstance(x, (int, str)) and str(x).isascii() and str(x).isdigit()
    ]


def _code_free(db: Session, code: str) -> bool:
    rows = db.scalars(
        select(QuickTransfer).where(QuickTransfer.kind == "pickup", QuickTransfer.code == code)
    ).all()
    if not rows:
        return True
    # 失效的码可以回收：只有「还活着」的码才算占用（历史上可能已有同码多条，要全看）
    return all(
        _dead(row) or (row.max_uses is not None and row.uses >= row.max_uses)
        for row in rows
    )


def new_code(db: Session) -> str:
    for _ in range(16):
        code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(PICKUP_CODE_LEN))
        if _code_free(db, code):
            return code
    raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "取件码生成失败，请稍后再试")


def payload(db: Session, qt: QuickTransfer, *, with_code: bool = True) -> dict:
    """创建者视角：列表里展示的一条。"""
    data = {
        "id": qt.id,
        "kind": qt.kind,
        "token": qt.token,
        "name": qt.name,
        "size": qt.size,
        "count": qt.count,
        "uses": qt.uses,
        "maxUses": qt.max_uses,
        "expiresAt": _iso(qt.expires_at),
        "createdAt": _iso(qt.created_at),
        "revoked": qt.revoked,
        "status": "revoked" if qt.revoked else ("expired" if _dead(qt) else "active"),
    }
    if qt.kind == "pickup" and with_code:
        data["code"] = qt.code
        data["url"] = f"/pickup?code={qt.code}"
        data["items"] = [_entry_payload(entry) for entry in pickup_entries(db, qt)]
    elif qt.kind == "drop":
        data["url"] = f"/drop/{qt.token}"
    if qt.kind == "send":
        data["message"] = qt.message
        data["seen"] = qt.seen
        data["peerId"] = qt.peer_id
        data["nodeIds"] = id_list(qt)
        # 接收状态：接收方同意之前文件只在暂存区，不占「我的文件」
        data["sendStatus"] = send_status(qt)
        data["decidedAt"] = _iso(qt.decided_at)
        data["resultSeen"] = qt.result_seen
    return data


# --------------------------------------------------------------------------- #
# 扫码直传（drop）
# --------------------------------------------------------------------------- #
def create_drop(db: Session, user: User, *, parent_id: int | None, minutes: int) -> QuickTransfer:
    minutes = max(5, min(720, int(minutes or 30)))
    require_terms(db, user)
    ns.require_parent(db, user.id, parent_id)
    target = db.get(Node, parent_id) if parent_id else None
    qt = QuickTransfer(
        kind="drop",
        owner_id=user.id,
        target_id=parent_id,
        token=secrets.token_urlsafe(32),
        name=target.name if target else "我的文件",
        count=0,
        uses=0,
        expires_at=_hint(minutes=minutes),
    )
    db.add(qt)
    db.flush()
    return qt


def load_drop(db: Session, token: str) -> QuickTransfer:
    qt = db.scalars(
        select(QuickTransfer).where(
            QuickTransfer.token == token, QuickTransfer.kind == "drop"
        )
    ).first()
    if not qt:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "这个快传链接不存在")
    if _dead(qt):
        raise HTTPException(status.HTTP_410_GONE, _expire_reason(qt))
    return qt


def load_drop_for(db: Session, token: str, user: User) -> QuickTransfer:
    """上传侧入口：链接可以公开看，但只有发起人本人能往里传。"""
    qt = load_drop(db, token)
    if qt.owner_id != user.id:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, "这不是你的快传，只有发起人本人能往这个目录上传"
        )
    return qt


def drop_public(db: Session, qt: QuickTransfer) -> dict:
    owner = db.get(User, qt.owner_id)
    target = db.get(Node, qt.target_id) if qt.target_id else None
    files = _nodes(db, id_list(qt), qt.owner_id)
    return {
        "owner": (owner.display_name or owner.username) if owner else "（已注销）",
        "folder": target.name if target else "我的文件",
        "expiresAt": _iso(qt.expires_at),
        "count": qt.uses,
        "files": [
            {
                "id": n.id,
                "name": n.name,
                "size": n.size,
                "icon": ns.icon_for(n),
                "previewKind": ns.preview_kind(n),
            }
            for n in files
        ],
    }


def note_drop_upload(db: Session, qt: QuickTransfer, node: Node) -> None:
    """手机上每传完一个文件就记进去，页面刷新也能看到已传列表。"""
    ids = id_list(qt)
    ids.append(node.id)
    qt.node_ids = json.dumps(ids[-200:])
    qt.uses += 1
    qt.count = qt.uses
    qt.updated_at = utcnow()


# --------------------------------------------------------------------------- #
# 站内快传（send）：先放进暂存区，接收方同意后才落进「我的文件」
# --------------------------------------------------------------------------- #
# 待接收的有效期：超过就自动作废（记录留着给双方看，文件由清理任务回收）
SEND_DAYS = 7
DEFAULT_INBOX_NAME = "快传的文件"


def _has_blocked_content(db: Session, user_id: int, node: Node) -> bool:
    """文件（或文件夹里任意一层）是否含已被举报确认的内容。"""
    if node.type == "file":
        return bool(node.blob_sha256 and is_blocked(db, node.blob_sha256))
    ids = ns.subtree_ids(db, user_id, node.id)
    if not ids:
        return False
    shas = db.scalars(
        select(Node.blob_sha256).where(
            Node.id.in_(ids), Node.type == "file", Node.blob_sha256.is_not(None)
        )
    ).all()
    if not shas:
        return False
    return db.scalars(
        select(BlockedBlob.sha256).where(BlockedBlob.sha256.in_(set(shas))).limit(1)
    ).first() is not None


def send_status(qt: QuickTransfer) -> str:
    """对外暴露的接收状态。

    「过期」是算出来的，不用后台改库：到点了还挂在待接收就按过期展示，
    文件在清理任务里回收。
    """
    if qt.kind != "send":
        return ""
    if qt.send_status == "pending" and qt.expires_at and qt.expires_at <= utcnow():
        return "expired"
    return qt.send_status or "accepted"


def receive_pref(db: Session, user_id: int) -> dict:
    """接收偏好：允许接收 / 自动同意 / 存放目录。没有设置行时按默认值走。"""
    row = db.get(UserSetting, user_id)
    return {
        "enabled": True if row is None else bool(row.quick_receive_enabled),
        "autoAccept": False if row is None else bool(row.quick_auto_accept),
        "folderId": None if row is None else row.quick_inbox_folder,
    }


def _stage_subtree(
    db: Session,
    owner: User,
    node: Node,
    qt_id: int,
    parent_id: int | None,
    _depth: int = 0,
) -> Node:
    """把节点（含子树）复制成 owner 名下的「待接收副本」。

    与「我的文件」里的复制不同，这里打上 quick_owned + pending_send_id：
    不占配额、不进搜索/WebDAV/我的文件，接收方只能在「快传」里预览。
    文件复用同一个 blob，只加引用、不复制物理数据。
    """
    if _depth > ns.MAX_DEPTH:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "目录层级过深，无法发送")
    if node.type == "folder":
        clone = Node(
            user_id=owner.id,
            parent_id=parent_id,
            type="folder",
            name=node.name,
            size=0,
            quick_owned=True,
            pending_send_id=qt_id,
        )
        db.add(clone)
        db.flush()
        children = db.scalars(
            select(Node).where(
                Node.user_id == node.user_id,
                Node.parent_id == node.id,
                Node.deleted_at.is_(None),
            )
        ).all()
        for child in children:
            _stage_subtree(db, owner, child, qt_id, clone.id, _depth + 1)
        return clone
    if node.blob_sha256:
        ns.retain_blob(db, node.blob_sha256, int(node.size or 0))
    clone = Node(
        user_id=owner.id,
        parent_id=parent_id,
        type="file",
        name=node.name,
        blob_sha256=node.blob_sha256,
        size=int(node.size or 0),
        mime=node.mime,
        quick_owned=True,
        pending_send_id=qt_id,
    )
    db.add(clone)
    db.flush()
    return clone


def inbox_folder(db: Session, user: User) -> Node:
    """收到的文件存到哪：用户挑的目录；没挑（或目录被删了）就用 我的文件/快传的文件。"""
    row = db.get(UserSetting, user.id)
    folder_id = row.quick_inbox_folder if row else None
    if folder_id:
        node = db.get(Node, folder_id)
        if node and node.user_id == user.id and node.type == "folder" and not node.deleted_at:
            return node
        # 目录没了就悄悄回默认，别让接收一直失败
        if row is not None:
            row.quick_inbox_folder = None
            db.flush()
    existing = db.scalars(
        select(Node).where(
            Node.user_id == user.id,
            Node.parent_id.is_(None),
            Node.type == "folder",
            Node.deleted_at.is_(None),
            Node.quick_owned.is_(False),
            func.lower(Node.name) == DEFAULT_INBOX_NAME.lower(),
        )
    ).first()
    if existing is not None:
        return existing
    return ns.create_folder(db, user, None, DEFAULT_INBOX_NAME)


def inbox_path(db: Session, user: User) -> dict:
    """设置页展示的「收到后存到哪」，含是否还在用默认位置。"""
    row = db.get(UserSetting, user.id)
    folder_id = row.quick_inbox_folder if row else None
    node = db.get(Node, folder_id) if folder_id else None
    if node is not None and node.user_id == user.id and node.type == "folder" and not node.deleted_at:
        trail = ns.breadcrumb(db, user.id, node.id)
        return {"folderId": node.id, "isDefault": False, "path": trail}
    return {
        "folderId": None,
        "isDefault": True,
        "path": [
            {"id": None, "name": "我的文件"},
            {"id": None, "name": DEFAULT_INBOX_NAME},
        ],
    }


def set_inbox_folder(db: Session, user: User, folder_id: int | None) -> dict:
    """folder_id=None 表示恢复默认（我的文件/快传的文件）。"""
    row = db.get(UserSetting, user.id)
    if row is None:
        row = UserSetting(user_id=user.id)
        db.add(row)
    if folder_id is None:
        row.quick_inbox_folder = None
    else:
        node = ns.require_parent(db, user.id, folder_id)
        row.quick_inbox_folder = node.id if node else None
    db.flush()
    return inbox_path(db, user)


def send_files(
    db: Session,
    sender: User,
    nodes: list[Node],
    *,
    to_username: str,
    message: str | None,
) -> QuickTransfer:
    """投递到对方的暂存区，等对方同意后才搬进他的「我的文件」。

    对方在设置里开了「自动同意」就直接落盘（等于以前的行为），
    关了「接收快传文件」则直接 403。
    """
    require_terms(db, sender)
    for node in nodes:
        if _has_blocked_content(db, sender.id, node):
            raise HTTPException(status.HTTP_403_FORBIDDEN, f"「{node.name}」{BLOCKED_UPLOAD_MSG}")

    target = to_username.strip()
    # MySQL 默认排序规则不区分大小写、SQLite 区分；统一用 lower() 比较，两边行为一致
    receiver = db.scalars(
        select(User).where(func.lower(User.username) == target.lower()).limit(1)
    ).first()
    if receiver is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "找不到这个用户")
    if receiver.id == sender.id:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "不能发给自己，自己的文件直接移动就好")
    if receiver.banned:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "对方已被封禁，无法接收")
    pref = receive_pref(db, receiver.id)
    if not pref["enabled"]:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, "对方关闭了「接收快传文件」，现在发不过去"
        )

    total = 0
    for node in nodes:
        if node.type == "file":
            total += int(node.size or 0)
            continue
        ids = ns.subtree_ids(db, sender.id, node.id)
        total += int(
            sum(
                int(n.size or 0)
                for n in db.scalars(
                    select(Node).where(Node.id.in_(ids), Node.type == "file")
                ).all()
            )
        )
    # 对方暂存区里的待接收文件同样要占配额上限：只看 used_bytes 的话，
    # 多个发送方可以反复投递未接收的大文件把磁盘暂存撑爆。接收方之后同意时
    # 还会再查一次 used_bytes；这里把 quick_owned 暂存也一起算上。
    receiver = quota_service.lock_user_for_quota(db, receiver.id) or receiver
    staged_other = int(
        db.scalar(
            select(func.coalesce(func.sum(Node.size), 0)).where(
                Node.user_id == receiver.id,
                Node.quick_owned.is_(True),
                Node.pending_send_id.is_not(None),
                Node.deleted_at.is_(None),
            )
        )
        or 0
    )
    if (receiver.used_bytes or 0) + staged_other + total > quota_service.limit_bytes(receiver):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "对方空间不足，先让他清理一下")

    name, _, count = _summary(nodes)
    qt = QuickTransfer(
        kind="send",
        owner_id=sender.id,
        peer_id=receiver.id,
        token=secrets.token_urlsafe(32),
        name=name,
        size=total,
        count=count,
        message=(message or "").strip()[:FLASH_MESSAGE_MAX] or None,
        seen=False,
        send_status="pending",
        result_seen=True,
        expires_at=_hint(days=SEND_DAYS),
    )
    db.add(qt)
    db.flush()
    for node in nodes:
        if ns.subtree_height(db, sender.id, node.id) > ns.MAX_DEPTH:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "目录层级过深，无法发送")
    staged = [_stage_subtree(db, receiver, node, qt.id, None) for node in nodes]
    qt.node_ids = json.dumps([n.id for n in staged])
    db.flush()
    if pref["autoAccept"]:
        accept_send(db, receiver, qt)
    # 接收方的消息中心也提一条：否则只有打开「快传 → 收到」才看得到
    sender_name = (sender.display_name or sender.username) or "有人"
    if pref["autoAccept"]:
        notice_service.notify(
            db,
            receiver.id,
            "quick",
            f"{sender_name} 给你发了 {qt.count} 个文件",
            "已按你的设置自动接收，存放在「快传 → 收到」",
            "#/quick",
        )
    else:
        notice_service.notify(
            db,
            receiver.id,
            "quick",
            f"{sender_name} 给你发了 {qt.count} 个文件",
            (qt.message or "打开快传查看，同意后才会存进你的网盘"),
            "#/quick",
        )
    return qt


def get_send(db: Session, user_id: int, qt_id: int, *, as_peer: bool = True) -> QuickTransfer:
    qt = db.get(QuickTransfer, qt_id)
    if not qt or qt.kind != "send":
        raise HTTPException(status.HTTP_404_NOT_FOUND, "记录不存在")
    if as_peer and qt.peer_id != user_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "记录不存在")
    if not as_peer and qt.owner_id != user_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "记录不存在")
    return qt


def _send_staging(db: Session, qt: QuickTransfer) -> list[Node]:
    """这条快传还在暂存区里的顶层副本（已存入/已拒绝/已在回收站时为空）。"""
    out: list[Node] = []
    for node_id in id_list(qt):
        node = db.get(Node, node_id)
        if node is not None and node.pending_send_id == qt.id and node.deleted_at is None:
            out.append(node)
    return out


def _purge_staging(db: Session, qt: QuickTransfer) -> int:
    """删掉暂存区里的副本（含子树/已软删的）并回收 blob 引用。只动 pending_send_id 指向自己的节点。"""
    # 不能只看 qt.node_ids + _send_staging：接收方若曾把暂存副本删进回收站，
    # 根节点会带着 deleted_at，_send_staging 会漏掉它，子孙和 blob 引用就成永久孤儿。
    roots: list[Node] = []
    for node in db.scalars(select(Node).where(Node.pending_send_id == qt.id)).all():
        if node.parent_id is not None:
            parent = db.get(Node, node.parent_id)
            if parent is not None and parent.pending_send_id == qt.id:
                continue
        roots.append(node)
    ids: list[int] = []
    for node in roots:
        ids.extend(ns.subtree_ids(db, node.user_id, node.id, include_deleted=True))
    ids = list(dict.fromkeys(ids))
    qt.node_ids = json.dumps([])
    if not ids:
        return 0
    shas = db.scalars(
        select(Node.blob_sha256).where(Node.id.in_(ids), Node.blob_sha256.is_not(None))
    ).all()
    version_shas = [
        str(sha)
        for sha in db.scalars(
            select(NodeVersion.sha256).where(NodeVersion.node_id.in_(ids))
        ).all()
        if sha
    ]
    if version_shas:
        db.execute(delete(NodeVersion).where(NodeVersion.node_id.in_(ids)))
    # 先删节点再减 blob 引用：node.blob_sha256 有外键，顺序反了会撞 FK
    db.execute(Node.__table__.delete().where(Node.id.in_(ids)))
    db.flush()
    # 同一份内容可能在子树里出现多次：按出现次数递减，集合去重会少减
    for sha, times in Counter(s for s in shas if s).items():
        ns.release_blob(db, sha, times)
    for sha, times in Counter(version_shas).items():
        ns.release_blob(db, sha, times)
    db.flush()
    # 历史数据里可能有普通文件被存进过暂存目录：删掉后把接收方的用量重算一遍，
    # 别让已经不存在的数据继续占配额（正常路径下这里不会改变 used_bytes）。
    receiver = db.get(User, qt.peer_id)
    if receiver is not None:
        locked = quota_service.lock_user_for_quota(db, receiver.id) or receiver
        ns.recalc_usage(db, locked)
    return len(ids)


def accept_send(db: Session, user: User, qt: QuickTransfer) -> list[Node]:
    """接收方同意：把暂存区的副本搬进收件目录，成为普通的「我的文件」。"""
    if qt.send_status != "pending":
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "这条快传已经处理过了")
    if send_status(qt) == "expired":
        raise HTTPException(status.HTTP_410_GONE, "这条快传已经过期了")
    user = quota_service.lock_user_for_quota(db, user.id) or user
    roots = _send_staging(db, qt)
    if not roots:
        raise HTTPException(status.HTTP_410_GONE, "文件已经不在暂存区了")

    total = 0
    all_ids: list[int] = []
    for root in roots:
        ids = ns.subtree_ids(db, user.id, root.id)
        all_ids.extend(ids)
        total += int(
            sum(
                int(n or 0)
                for n in db.scalars(
                    select(Node.size).where(Node.id.in_(ids), Node.type == "file")
                ).all()
            )
        )
    if (user.used_bytes or 0) + total > quota_service.limit_bytes(user):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "你的空间不够存放这些文件，先清理一下")

    # 状态必须用条件 UPDATE 原子认领：并发的 accept / reject / cleanup 只能有一个赢家，
    # 否则会出现「记录已拒绝但文件被搬进收件箱」或两边同时删暂存区重复扣 blob 引用。
    now = utcnow()
    claimed = db.execute(
        update(QuickTransfer)
        .where(QuickTransfer.id == qt.id, QuickTransfer.send_status == "pending")
        .values(
            send_status="accepted",
            decided_at=now,
            updated_at=now,
            seen=True,
            result_seen=True,
        )
    )
    if claimed.rowcount != 1:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "这条快传已经处理过了")
    db.expire(qt)

    parent = inbox_folder(db, user)
    parent_id = parent.id if parent else None
    # 逐个根节点转正并命名：先落库前一个根节点，后一个 root 才能在同名判断里看见它，
    # 否则同一次快传的两个同名顶层副本会落成重名（name_conflict 原先忽略 quick_owned）。
    for root in roots:
        # include_deleted：历史/绕过路径里曾被软删的暂存子节点也要一起摘掉暂存标记，
        # 否则它会带着 pending_send_id 永远漏在孤儿回收之外
        ids = ns.subtree_ids(db, user.id, root.id, include_deleted=True)
        db.execute(
            update(Node)
            .where(Node.id.in_(ids))
            .values(quick_owned=False, pending_send_id=None)
        )
        root.parent_id = parent_id
        root.updated_at = utcnow()
        db.flush()
        # 收件目录里已有同名 → 落成「名字 (1)」，和资源管理器一致
        root.name = ns.unique_name(db, user.id, parent_id, root.name, exclude_id=root.id)
        db.flush()

    qt.node_ids = json.dumps([root.id for root in roots])
    db.flush()
    ns.recalc_usage(db, user)
    return roots


def reject_send(db: Session, user: User, qt: QuickTransfer) -> None:
    """接收方拒绝：暂存区的副本直接删掉，发送方看到「文件被拒绝」。"""
    if qt.send_status != "pending":
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "这条快传已经处理过了")
    now = utcnow()
    claimed = db.execute(
        update(QuickTransfer)
        .where(QuickTransfer.id == qt.id, QuickTransfer.send_status == "pending")
        .values(
            send_status="rejected",
            decided_at=now,
            updated_at=now,
            seen=True,
            result_seen=False,
        )
    )
    if claimed.rowcount != 1:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "这条快传已经处理过了")
    db.expire(qt)
    _purge_staging(db, qt)
    db.flush()


def send_items(db: Session, qt: QuickTransfer, user: User, parent_id: int | None = None) -> dict:
    """接收方在同意前逐层浏览这条快传里到底有什么（双击文件夹/文件时用）。"""
    if qt.peer_id != user.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "记录不存在")
    if send_status(qt) != "pending":
        raise HTTPException(status.HTTP_410_GONE, "这条快传已经处理过了")

    if parent_id is None:
        nodes = _send_staging(db, qt)
        breadcrumb = [{"id": None, "name": qt.name}]
    else:
        folder = db.get(Node, parent_id)
        if (
            folder is None
            or folder.pending_send_id != qt.id
            or folder.user_id != user.id
            or folder.type != "folder"
        ):
            raise HTTPException(status.HTTP_404_NOT_FOUND, "目录不存在")
        nodes = db.scalars(
            select(Node).where(
                Node.user_id == user.id,
                Node.parent_id == folder.id,
                Node.deleted_at.is_(None),
                Node.pending_send_id == qt.id,
            )
        ).all()
        trail: list[dict] = []
        cursor: Node | None = folder
        guard = 0
        while cursor is not None and cursor.pending_send_id == qt.id and guard < ns.MAX_DEPTH:
            guard += 1
            trail.append({"id": cursor.id, "name": cursor.name})
            cursor = db.get(Node, cursor.parent_id) if cursor.parent_id else None
        trail.reverse()
        breadcrumb = [{"id": None, "name": qt.name}, *trail]

    # 文件夹在前，再按名字排，跟「我的文件」的列表顺序一致
    ordered = sorted(nodes, key=lambda n: (n.type != "folder", (n.name or "").lower()))
    counts = ns.child_counts(db, user.id, [n.id for n in ordered if n.type == "folder"])
    return {
        "items": [ns.node_payload(n, counts.get(n.id)) for n in ordered],
        "breadcrumb": breadcrumb,
        "send": payload(db, qt, with_code=False),
    }


def pending_count(db: Session, user_id: int) -> int:
    rows = db.scalars(
        select(QuickTransfer).where(
            QuickTransfer.kind == "send",
            QuickTransfer.peer_id == user_id,
            QuickTransfer.send_status == "pending",
        )
    ).all()
    return sum(1 for row in rows if send_status(row) == "pending")


def unseen_results(db: Session, user_id: int) -> int:
    """发送方还没看过的接收结果（被拒绝 / 已过期时提示一次）。"""
    rows = db.scalars(
        select(QuickTransfer).where(
            QuickTransfer.kind == "send",
            QuickTransfer.owner_id == user_id,
            QuickTransfer.result_seen.is_(False),
        )
    ).all()
    return sum(1 for row in rows if send_status(row) != "pending")


def ack_results(db: Session, user_id: int) -> int:
    rows = db.scalars(
        select(QuickTransfer).where(
            QuickTransfer.kind == "send",
            QuickTransfer.owner_id == user_id,
            QuickTransfer.result_seen.is_(False),
        )
    ).all()
    changed = 0
    for row in rows:
        if send_status(row) == "pending":
            continue
        row.result_seen = True
        changed += 1
    return changed


def cleanup_sends(db: Session, *, keep_days: int = 30) -> dict:
    """清理站内快传：过期的待接收作废并回收暂存文件，处理完的老记录按天数删。"""
    now = utcnow()
    expired = 0
    purged = 0
    for qt in db.scalars(select(QuickTransfer).where(QuickTransfer.kind == "send")).all():
        status_now = send_status(qt)
        if status_now == "expired" and qt.send_status == "pending":
            claimed = db.execute(
                update(QuickTransfer)
                .where(QuickTransfer.id == qt.id, QuickTransfer.send_status == "pending")
                .values(send_status="expired", result_seen=False, updated_at=now)
            )
            if claimed.rowcount != 1:
                continue
            db.expire(qt)
            _purge_staging(db, qt)
            expired += 1
            continue
        if status_now == "pending":
            continue
        stamp = qt.decided_at or qt.updated_at
        if stamp and (now - stamp).days >= keep_days:
            _purge_staging(db, qt)  # 兜底：中途失败可能留下暂存文件
            db.delete(qt)
            purged += 1
    db.flush()
    return {"expired": expired, "purged": purged}


def _user_brief(db: Session, users: dict[int, User], uid: int | None) -> dict:
    user = users.get(uid) if uid else None
    if user is None:
        return {"id": uid, "username": "（已注销）", "displayName": "（已注销）"}
    return {
        "id": user.id,
        "username": user.username,
        "displayName": user.display_name or user.username,
    }


def send_list(db: Session, user_id: int, *, incoming: bool, limit: int = 100) -> list[dict]:
    column = QuickTransfer.peer_id if incoming else QuickTransfer.owner_id
    rows = db.scalars(
        select(QuickTransfer)
        .where(QuickTransfer.kind == "send", column == user_id)
        .order_by(QuickTransfer.created_at.desc())
        .limit(limit)
    ).all()
    if not rows:
        return []
    # 待接收的排前面：接收方一进来就该看到「等你同意」的那几条
    rows = sorted(rows, key=lambda row: (send_status(row) != "pending", -row.id))
    peer_ids = {row.owner_id if incoming else row.peer_id for row in rows}
    users = {
        u.id: u
        for u in db.scalars(select(User).where(User.id.in_([p for p in peer_ids if p]))).all()
    }
    items = []
    for row in rows:
        data = payload(db, row, with_code=False)
        peer = row.owner_id if incoming else row.peer_id
        data["peer"] = _user_brief(db, users, peer)
        items.append(data)
    return items


def unread_count(db: Session, user_id: int) -> int:
    rows = db.scalars(
        select(QuickTransfer.id).where(
            QuickTransfer.kind == "send",
            QuickTransfer.peer_id == user_id,
            QuickTransfer.seen.is_(False),
        )
    ).all()
    return len(rows)


def mark_seen(db: Session, user_id: int, ids: list[int] | None = None) -> int:
    rows = db.scalars(
        select(QuickTransfer).where(
            QuickTransfer.kind == "send",
            QuickTransfer.peer_id == user_id,
            QuickTransfer.seen.is_(False),
        )
    ).all()
    changed = 0
    for row in rows:
        # 不传 ids = 全部标已读；显式传空列表 [] 表示「一个都不标」，不能当成全部
        if ids is not None and row.id not in ids:
            continue
        row.seen = True
        changed += 1
    return changed


# --------------------------------------------------------------------------- #
# 取件码（pickup）
# --------------------------------------------------------------------------- #
# 每个文件各自有有效期与下载次数（quick_pickup_items）。老的取件码没有 item 行，
# 读取时回落到 quick_transfers 上的同名字段，行为与以前一致。
def limits(db: Session) -> dict:
    """管理员设的上限：有效期最长几天、单个文件最多下载几次（0 = 不限）、过期后保留几天。"""
    max_days = get_int(db, "quick_max_days") or 30
    max_uses = get_int(db, "quick_max_uses")
    retention = get_int(db, "quick_retention_days")
    if get_value(db, "quick_retention_days").strip() == "":
        retention = 7
    return {
        "maxDays": max(1, min(365, max_days)),
        "maxUses": max(0, min(10000, max_uses)),
        "retentionDays": max(0, min(365, retention)),
        # 生成后自动复制分享文案 + 文案模板（占位符 {site} {file} {code} {link}）
        "autoCopy": get_flag(db, "quick_auto_copy"),
        "copyTemplate": copy_template(db),
    }


def copy_template(db: Session) -> str:
    """管理员改过的分享文案；清空就回落到默认那段。"""
    text = get_value(db, "quick_copy_template")
    return text if text.strip() else QUICK_COPY_TEMPLATE_DEFAULT


def render_copy(template: str, *, site: str, file: str, code: str, link: str) -> str:
    """把 {site} {file} {code} {link} 换掉；占位符大小写不敏感（{File} 也认）。"""
    values = {"site": site, "file": file, "code": code, "link": link}
    out = template
    for key, value in values.items():
        out = re.sub(
            r"\{" + key + r"\}",
            lambda _match, text=value: text,
            out,
            flags=re.IGNORECASE,
        )
    return out


def clamp_days(db: Session, days: int | None) -> int:
    cap = limits(db)["maxDays"]
    try:
        value = int(days if days is not None else 7)
    except (TypeError, ValueError):
        value = 7
    return max(1, min(cap, value))


def clamp_uses(db: Session, max_uses: int | None) -> int | None:
    """None / 0 = 不限；超过管理员上限就按上限来。"""
    try:
        value = int(max_uses) if max_uses is not None else 0
    except (TypeError, ValueError):
        value = 0
    if value <= 0:
        return None
    cap = limits(db)["maxUses"]
    if cap and value > cap:
        value = cap
    return min(10000, value)


def _item_rows(db: Session, qt: QuickTransfer) -> list[QuickPickupItem]:
    return db.scalars(
        select(QuickPickupItem)
        .where(QuickPickupItem.quick_id == qt.id)
        .order_by(QuickPickupItem.id.asc())
    ).all()


def pickup_entries(db: Session, qt: QuickTransfer) -> list[dict]:
    """取件码里的文件 + 各自的有效期/次数；老记录回落到整条码的设置。"""
    nodes = {n.id: n for n in _nodes(db, id_list(qt), qt.owner_id)}
    rows: dict[int, QuickPickupItem] = {}
    for row in _item_rows(db, qt):
        rows.setdefault(int(row.node_id), row)
    out: list[dict] = []
    for node_id in dict.fromkeys(id_list(qt)):
        node = nodes.get(node_id)
        if node is None:
            continue
        row = rows.get(node_id)
        expires = row.expires_at if row is not None else qt.expires_at
        max_uses = row.max_uses if row is not None else qt.max_uses
        uses = row.uses if row is not None else qt.uses
        expired = bool(expires and expires <= utcnow())
        used_up = bool(max_uses is not None and uses >= max_uses)
        out.append(
            {
                "node": node,
                "row": row,
                "expiresAt": expires,
                "maxUses": max_uses,
                "uses": uses,
                "expired": expired,
                "usedUp": used_up,
                "alive": not expired and not used_up,
            }
        )
    return out


def _entry_payload(entry: dict) -> dict:
    node = entry["node"]
    remaining = None if entry["maxUses"] is None else max(0, entry["maxUses"] - entry["uses"])
    return {
        "id": node.id,
        "name": node.name,
        "size": node.size,
        "mime": node.mime,
        "icon": ns.icon_for(node),
        "previewKind": ns.preview_kind(node),
        "expiresAt": _iso(entry["expiresAt"]),
        "maxUses": entry["maxUses"],
        "uses": entry["uses"],
        "remaining": remaining,
        "expired": entry["expired"],
        "usedUp": entry["usedUp"],
        "alive": entry["alive"],
    }


def create_pickup(
    db: Session,
    user: User,
    entries: list[dict],
    *,
    days: int | None = None,
    max_uses: int | None = None,
) -> QuickTransfer:
    """entries: [{"node": Node, "days": int|None, "maxUses": int|None}]

    不传 docs 的逐文件设置时，回落到入参里的 days / max_uses（老调用方与 AI 工具都能用）。
    """
    require_terms(db, user)
    if not entries:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "请先选择文件")
    if any(entry["node"].type != "file" for entry in entries):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "取件码只支持文件，文件夹请用分享链接")
    # 同一个 node_id 传多次只保留第一条：否则会生成重复 QuickPickupItem / 重复条目，
    # 转存时对同一 item 扣两次次数，maxUses=1 直接 410 并整次回滚。
    seen_nodes: set[int] = set()
    unique_entries: list[dict] = []
    for entry in entries:
        nid = int(entry["node"].id)
        if nid in seen_nodes:
            continue
        seen_nodes.add(nid)
        unique_entries.append(entry)
    entries = unique_entries

    now = utcnow()
    farthest: datetime | None = None
    total = 0
    for entry in entries:
        node = entry["node"]
        if node.blob_sha256 and is_blocked(db, node.blob_sha256):
            raise HTTPException(status.HTTP_403_FORBIDDEN, "包含已被举报确认的文件，不能生成取件码")
        day_value = clamp_days(db, entry.get("days", days))
        uses_value = clamp_uses(db, entry.get("maxUses", max_uses))
        entry["days"] = day_value
        entry["maxUses"] = uses_value
        entry["expiresAt"] = now + timedelta(days=day_value)
        total += int(node.size or 0)
        if farthest is None or entry["expiresAt"] > farthest:
            farthest = entry["expiresAt"]

    nodes = [entry["node"] for entry in entries]
    name, _, _ = _summary(nodes)
    code = new_code(db)
    qt = QuickTransfer(
        kind="pickup",
        owner_id=user.id,
        token=secrets.token_urlsafe(32),
        code=code,
        node_ids=json.dumps([n.id for n in nodes]),
        name=name,
        size=total,
        count=len(nodes),
        max_uses=None,
        expires_at=farthest,
    )
    db.add(qt)
    db.flush()
    for entry in entries:
        db.add(
            QuickPickupItem(
                quick_id=qt.id,
                node_id=entry["node"].id,
                max_uses=entry["maxUses"],
                uses=0,
                expires_at=entry["expiresAt"],
            )
        )
    db.flush()
    return qt


_PICKUP_PRUNE_AT = 2000


def _prune_pickup_tries(now: float) -> None:
    """兼容旧调用（共享状态按 TTL 自动过期，保留为空操作）。"""
    return None


def _read_pickup_tries(ip: str, now: float) -> list[float]:
    data = shared_state.get_json(_tries_name(ip))
    if not isinstance(data, list):
        return []
    out: list[float] = []
    for raw in data:
        try:
            stamp = float(raw)
        except (TypeError, ValueError):
            continue
        if now - stamp <= _PICKUP_WINDOW:
            out.append(stamp)
    return out


def pickup_guard(ip: str) -> None:
    now = time.time()
    with shared_state.distributed_lock(_pickup_lock_name(ip), ttl=10, timeout=5):
        q = _read_pickup_tries(ip, now)
        # 并发请求在失败记录写入前会同时看到 len(q) 没满；把「正在查询但还没结算」
        # 的请求也计入占用，保证同时猜码总数不会超过上限（多实例落库原子计数）
        inflight = shared_state.get_int(_inflight_name(ip))
        if len(q) + inflight >= _PICKUP_LIMIT:
            raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "取件码试错次数过多，请 10 分钟后再试")
        shared_state.set_int(_inflight_name(ip), inflight + 1, ttl=120)
        if q:
            shared_state.set_json(_tries_name(ip), q, _PICKUP_WINDOW)


def _pickup_release_locked(ip: str) -> None:
    left = shared_state.get_int(_inflight_name(ip)) - 1
    if left > 0:
        shared_state.set_int(_inflight_name(ip), left, ttl=120)
    else:
        shared_state.delete(_inflight_name(ip))


def pickup_miss(ip: str) -> None:
    now = time.time()
    with shared_state.distributed_lock(_pickup_lock_name(ip), ttl=10, timeout=5):
        q = _read_pickup_tries(ip, now)
        q.append(now)
        shared_state.set_json(_tries_name(ip), q, _PICKUP_WINDOW)
        _pickup_release_locked(ip)
        shared_state.limit_prefix(_PICKUP_TRIES_PREFIX, 5000)


def pickup_hit(ip: str) -> None:
    """输对时**不清空**试错桶。

    清空意味着：攻击者拿自己的一条合法取件码输一次，就能把 IP 的失败计数归零，
    然后继续猜别人的码（实测能无限 404 不触发 429）。合法用户偶尔打错几次也在
    12 次以内，不需要这个豁免；这里只顺手把窗口外的旧记录裁掉。
    """
    now = time.time()
    with shared_state.distributed_lock(_pickup_lock_name(ip), ttl=10, timeout=5):
        _pickup_release_locked(ip)
        q = _read_pickup_tries(ip, now)
        if q:
            shared_state.set_json(_tries_name(ip), q, _PICKUP_WINDOW)
        else:
            shared_state.delete(_tries_name(ip))


def normalize(code: str | None) -> str:
    return (code or "").strip().replace(" ", "").upper()


def find_pickup(db: Session, code: str, *, allow_used_up: bool = False) -> QuickTransfer:
    text = normalize(code)
    if not text:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "请输入取件码")
    # 旧实现 get 失效码可以回收复用，同码可能同时存在一条已失效记录和一条新记录；
    # 必须优先取存活的那条，不能让旧的死记录把新码挡成 410
    rows = db.scalars(
        select(QuickTransfer)
        .where(QuickTransfer.kind == "pickup", QuickTransfer.code == text)
        .order_by(QuickTransfer.id.desc())
    ).all()
    if not rows:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "取件码不存在，检查一下有没有输错")
    fallback = None
    for qt in rows:
        if _dead(qt):
            continue
        entries = pickup_entries(db, qt)
        if not entries:
            continue
        # 分段续传时整条码可能刚好用完：调用方拿续传票据来判断，这里先放行
        if not allow_used_up and not any(entry["alive"] for entry in entries):
            if fallback is None:
                fallback = qt
            continue
        return qt
    qt = fallback or next((r for r in rows if not _dead(r)), rows[0])
    if _dead(qt):
        raise HTTPException(status.HTTP_410_GONE, _expire_reason(qt))
    entries = pickup_entries(db, qt)
    if not entries:
        raise HTTPException(status.HTTP_410_GONE, "这个取件码里的文件已经失效")
    raise HTTPException(status.HTTP_410_GONE, "这个取件码已经过期或下载次数用完了")


def pickup_public(db: Session, qt: QuickTransfer) -> dict:
    owner = db.get(User, qt.owner_id)
    entries = pickup_entries(db, qt)
    alive = [entry for entry in entries if entry["alive"]]
    return {
        "code": qt.code,
        "owner": (owner.display_name or owner.username) if owner else "（已注销）",
        "name": qt.name,
        "size": qt.size,
        "count": len(entries),
        # 整条码的「最后失效时间」= 里面最晚过期的那个文件
        "expiresAt": _iso(qt.expires_at),
        "remaining": None,
        "aliveCount": len(alive),
        "items": [_entry_payload(entry) for entry in entries],
    }


def pickup_entry(
    db: Session, qt: QuickTransfer, node_id: int | None, *, allow_used_up: bool = False
) -> dict:
    entries = pickup_entries(db, qt)
    target = entries[0] if node_id is None else None
    if node_id is not None:
        for entry in entries:
            if entry["node"].id == node_id:
                target = entry
                break
    if target is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "文件不在这条取件码里")
    if target["expired"] or (not target["alive"] and not allow_used_up):
        raise HTTPException(
            status.HTTP_410_GONE,
            "这个文件已经过期" if target["expired"] else "这个文件的下载次数已用完",
        )
    node = target["node"]
    if node.deleted_at or not node.blob_sha256:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "文件已被删除")
    if is_blocked(db, node.blob_sha256):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "该文件已被举报确认，禁止下载")
    return target


def pickup_node(
    db: Session, qt: QuickTransfer, node_id: int | None, *, allow_used_up: bool = False
) -> Node:
    return pickup_entry(db, qt, node_id, allow_used_up=allow_used_up)["node"]


def consume_pickup(db: Session, qt: QuickTransfer, node: Node) -> None:
    """一次真实下载：整条码的计数 + 这个文件的计数各加一。

    两个计数都改成条件 UPDATE 原子自增：并发两条下载不会都读到同一个旧值，
    「限 1 次」不会在竞态里被下成两次。
    """
    row = db.scalars(
        select(QuickPickupItem)
        .where(QuickPickupItem.quick_id == qt.id, QuickPickupItem.node_id == node.id)
        .order_by(QuickPickupItem.id.asc())
    ).first()
    if row is None:
        # 老记录没有 per-item 行：上限就在整条码上，判断和自增一步完成
        result = db.execute(
            update(QuickTransfer)
            .where(
                QuickTransfer.id == qt.id,
                or_(
                    QuickTransfer.max_uses.is_(None),
                    QuickTransfer.uses < QuickTransfer.max_uses,
                ),
            )
            .values(uses=QuickTransfer.uses + 1, updated_at=utcnow())
        )
        if not result.rowcount:
            raise HTTPException(status.HTTP_410_GONE, "这个取件码的下载次数已经用完了")
        return
    db.execute(
        update(QuickTransfer)
        .where(QuickTransfer.id == qt.id)
        .values(uses=QuickTransfer.uses + 1, updated_at=utcnow())
    )
    result = db.execute(
        update(QuickPickupItem)
        .where(
            QuickPickupItem.id == row.id,
            or_(
                QuickPickupItem.max_uses.is_(None),
                QuickPickupItem.uses < QuickPickupItem.max_uses,
            ),
        )
        .values(uses=QuickPickupItem.uses + 1)
    )
    if not result.rowcount:
        raise HTTPException(status.HTTP_410_GONE, "这个文件的下载次数已经用完了")


# --------------------------------------------------------------------------- #
# 取件码下载计次
# --------------------------------------------------------------------------- #
# 和分享链接同一套规则：第一段 Range 计次并下发续传票据，带票据的中间分段
# 视为同一次下载；拿不出票据的（包括 `Range: bytes=1-`）一律计次，堵住绕过。
DL_TICKET_TTL = 2 * 3600


def dl_cookie_name(code: str) -> str:
    return f"cn_dl_pickup_{code}"


def _dl_extra(request: Request, qt: QuickTransfer, node: Node) -> str:
    ua = (request.headers.get("user-agent") or "")[:200]
    digest = hashlib.sha256(ua.encode("utf-8")).hexdigest()[:16]
    return f"{qt.code}|{node.id}|{client_ip(request)}|{digest}"


def has_download_ticket(request: Request, qt: QuickTransfer, node: Node) -> bool:
    raw = request.cookies.get(dl_cookie_name(qt.code))
    return bool(
        raw and verify_resource("pickup-dl", qt.id, raw, _dl_extra(request, qt, node))
    )


def _request_used(request: Request, node: Node) -> int:
    """本次响应会下发多少字节（无 Range = 整文件；非法 Range 按整文件算）。"""
    size = max(int(node.size or 0), 0)
    if size <= 0:
        return 0
    span = storage.request_span(request, size)
    if span is None:
        return size
    start, end = span
    return max(0, end - start + 1)


def is_download_continuation(request: Request, qt: QuickTransfer, node: Node) -> bool:
    """带着续传票据、从中间开始，且这张票据的字节预算还够 → 同一次下载的后续分段。"""
    raw = (request.headers.get("range") or "").strip().lower()
    if not raw.startswith("bytes="):
        return False
    size = max(int(node.size or 0), 0)
    if size <= 0:
        return False
    span = storage.request_span(request, size)
    if span is None:
        return False
    start, end = span
    if start == 0:
        return False
    ticket = request.cookies.get(dl_cookie_name(qt.code))
    if not ticket or not verify_resource("pickup-dl", qt.id, ticket, _dl_extra(request, qt, node)):
        return False
    return dl_ticket.claim(ticket, end - start + 1, DL_TICKET_TTL)


def set_download_cookie(
    response: Response, request: Request, qt: QuickTransfer, node: Node, used: int | None = None
) -> None:
    value = sign_resource(
        "pickup-dl", qt.id, ttl=DL_TICKET_TTL, extra=_dl_extra(request, qt, node)
    )
    dl_ticket.grant(
        value,
        int(node.size or 0),
        _request_used(request, node) if used is None else used,
        DL_TICKET_TTL,
    )
    response.set_cookie(
        key=dl_cookie_name(qt.code),
        value=value,
        max_age=DL_TICKET_TTL,
        httponly=True,
        samesite="lax",
        path=f"/api/public/quick/pickup/{qt.code}",
    )


def pickup_save(
    db: Session, user: User, qt: QuickTransfer, parent_id: int | None
) -> list[dict]:
    """登录用户把取件码里的文件转存到自己的网盘（正常文件，占自己的配额）。"""
    ns.require_parent(db, user.id, parent_id)
    user = quota_service.lock_user_for_quota(db, user.id) or user
    entries = [entry for entry in pickup_entries(db, qt) if entry["alive"]]
    if not entries:
        raise HTTPException(status.HTTP_410_GONE, "这条取件码里没有可取的文件了")
    total = sum(int(entry["node"].size or 0) for entry in entries)
    if (user.used_bytes or 0) + total > quota_service.limit_bytes(user):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "你的空间不够存放这些文件，先清理一下")

    created: list[Node] = []
    consumed: list[Node] = []
    for entry in entries:
        node = entry["node"]
        if not node.blob_sha256:
            continue
        if is_blocked(db, node.blob_sha256):
            raise HTTPException(status.HTTP_403_FORBIDDEN, f"「{node.name}」已被举报确认，不能转存")
        created.append(
            ns.create_file(db, user, parent_id, node.name, node.blob_sha256, int(node.size or 0), node.mime)
        )
        consumed.append(node)
    if created:
        # 转存也算一次取件：每个被转存的文件各自扣一次；
        # 只扣第一个的话，后面文件的 max_uses 永远用不掉，可以反复领取
        for node in consumed:
            consume_pickup(db, qt, node)
    ns.recalc_usage(db, user)
    return created


def overview(db: Session) -> dict:
    """管理后台的快传概况：多少条码、多少快传文件、占多少物理空间。"""
    rows = db.scalars(select(QuickTransfer).where(QuickTransfer.kind == "pickup")).all()
    alive = sum(1 for qt in rows if not _dead(qt))
    files = db.execute(
        select(func.count(Node.id), func.coalesce(func.sum(Node.size), 0)).where(
            Node.quick_owned.is_(True)
        )
    ).one()
    limit = limits(db)
    return {
        "codes": len(rows),
        "alive": alive,
        "expired": len(rows) - alive,
        "files": int(files[0] or 0),
        "bytes": int(files[1] or 0),
        **limit,
    }


def cleanup_expired(db: Session, *, retention_days: int | None = None) -> dict:
    """回收过期 / 撤销的取件码文件（含物理 blob），返回清理数量。

    只删 quick_owned 的节点：从「我的文件」里选来生成取件码的那些文件属于用户自己的网盘，
    过期只是不能再取件，绝不能连用户的文件一起删。
    """
    if retention_days is None:
        retention_days = limits(db)["retentionDays"]
    retention_days = max(0, min(365, int(retention_days)))
    now = utcnow()
    cutoff = now - timedelta(days=retention_days)

    rows = db.scalars(select(QuickTransfer).where(QuickTransfer.kind == "pickup")).all()
    removed_files = 0
    removed_bytes = 0
    removed_codes = 0
    doomed: list[Node] = []
    doomed_ids: set[int] = set()

    def _mark(node: Node) -> None:
        if node.id in doomed_ids:
            return
        doomed_ids.add(node.id)
        doomed.append(node)

    for qt in rows:
        if not _dead(qt):
            continue
        dead_since = qt.updated_at if qt.revoked else (qt.expires_at or qt.updated_at)
        if dead_since and dead_since > cutoff:
            continue
        node_ids = id_list(qt)
        # 还被别的活着的取件码引用就不动
        for node_id in node_ids:
            node = db.get(Node, node_id)
            if node is None or not node.quick_owned:
                continue
            referenced = db.scalars(
                select(QuickPickupItem.id).where(QuickPickupItem.node_id == node_id)
            ).all()
            busy = False
            for item_id in referenced:
                item = db.get(QuickPickupItem, item_id)
                if item is None or item.quick_id == qt.id:
                    continue
                other = db.get(QuickTransfer, item.quick_id)
                if other is not None and not _dead(other):
                    busy = True
                    break
            if busy:
                continue
            if node.id not in doomed_ids:
                removed_bytes += int(node.size or 0)
                removed_files += 1
            _mark(node)
        db.execute(
            delete(QuickPickupItem).where(QuickPickupItem.quick_id == qt.id)
        )
        db.delete(qt)
        removed_codes += 1

    # 上传了但没被任何取件码引用（创建中途失败）的孤儿文件，也按保留期回收。
    # 站内快传的待接收副本（pending_send_id 非空）不在此列：它们归 send 的生命周期管。
    orphans = db.scalars(
        select(Node).where(
            Node.quick_owned.is_(True),
            Node.pending_send_id.is_(None),
            Node.created_at <= cutoff,
        )
    ).all()
    for node in orphans:
        if node.id in doomed_ids:
            continue
        used = db.scalars(
            select(QuickPickupItem.id).where(QuickPickupItem.node_id == node.id).limit(1)
        ).first()
        if used is not None:
            continue
        removed_bytes += int(node.size or 0)
        removed_files += 1
        _mark(node)

    # 先删节点再减 blob 引用：node.blob_sha256 有外键，顺序反了会撞 FK 约束
    # 同一份内容可能对应多个节点：按出现次数递减，不能按哈希去重只减一次
    sha_counts = Counter(node.blob_sha256 for node in doomed if node.blob_sha256)
    for node in doomed:
        db.delete(node)
    db.flush()
    for sha, times in sha_counts.items():
        ns.release_blob(db, sha, times)
    db.flush()
    sends = cleanup_sends(db)
    return {
        "codes": removed_codes,
        "files": removed_files,
        "bytes": removed_bytes,
        "retentionDays": retention_days,
        **sends,
    }


def report_pickup(
    db: Session, qt: QuickTransfer, node: Node, *, reason: str | None, ip: str | None
) -> ShareReport:
    """取件页的举报：落在分享举报表里，管理员用同一套审核流程拉黑哈希。

    同一个取件码里的同一个文件重复举报不重复入库，避免刷屏。
    """
    sha = node.blob_sha256 or ""
    if sha:
        exists = db.scalars(
            select(ShareReport).where(
                ShareReport.quick_id == qt.id,
                ShareReport.blob_sha256 == sha,
                ShareReport.status == "pending",
            )
        ).first()
        if exists is not None:
            return exists
    report = ShareReport(
        share_id=0,
        quick_id=qt.id,
        token=qt.token,
        blob_sha256=sha or None,
        first_name=node.name,
        size=int(node.size or 0),
        is_folder=False,
        reason=(reason or "").strip()[:FLASH_MESSAGE_MAX],
        reporter_ip=ip,
    )
    db.add(report)
    db.flush()
    return report


def list_for_user(
    db: Session, user_id: int, kind: str, limit: int = 100, scope: str = "all"
) -> list[dict]:
    """scope: active 只看可用 / history 只看失效 / all 全都要（默认）。"""
    if kind == "send":
        return send_list(db, user_id, incoming=False, limit=limit)
    rows = db.scalars(
        select(QuickTransfer)
        .where(QuickTransfer.owner_id == user_id, QuickTransfer.kind == kind)
        .order_by(QuickTransfer.created_at.desc())
        .limit(limit)
    ).all()
    if scope == "active":
        rows = [row for row in rows if not _dead(row)]
    elif scope == "history":
        rows = [row for row in rows if _dead(row)]
    return [payload(db, row) for row in rows]


def counts_for(db: Session, user_id: int, kind: str) -> dict:
    """某个 kind 下「还能用 / 已失效」各有多少条，给列表上的角标用。"""
    rows = db.scalars(
        select(QuickTransfer).where(
            QuickTransfer.owner_id == user_id, QuickTransfer.kind == kind
        )
    ).all()
    dead = sum(1 for row in rows if _dead(row))
    return {"active": len(rows) - dead, "history": dead}


def get_owned(db: Session, user_id: int, qt_id: int, *, kind: str | None = None) -> QuickTransfer:
    qt = db.get(QuickTransfer, qt_id)
    if not qt or qt.owner_id != user_id or (kind and qt.kind != kind):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "记录不存在")
    return qt


def revoke(qt: QuickTransfer) -> None:
    qt.revoked = True
    qt.updated_at = utcnow()


def purge(db: Session, qt: QuickTransfer) -> None:
    """彻底删掉一条已失效的记录。

    取件码顺手回收它自己的快传暂存文件（`quick_owned`）：被别的取件码还引用着的、
    或者本来就是从「我的文件」选来的，一律不动 —— 那属于用户自己的网盘。
    """
    if qt.kind == "pickup":
        node_ids = id_list(qt)
        db.execute(delete(QuickPickupItem).where(QuickPickupItem.quick_id == qt.id))
        db.flush()
        doomed: list[Node] = []
        for node_id in node_ids:
            node = db.get(Node, node_id)
            if node is None or not node.quick_owned:
                continue
            still_used = db.scalars(
                select(QuickPickupItem.id).where(QuickPickupItem.node_id == node_id).limit(1)
            ).first()
            if still_used is not None:
                continue
            doomed.append(node)
        # 先删节点再减 blob 引用（node.blob_sha256 有外键，顺序反了会撞 FK）
        # 同一份内容可能被多个节点引用：按出现次数递减
        for node in doomed:
            db.delete(node)
        db.flush()
        for sha, times in Counter(n.blob_sha256 for n in doomed if n.blob_sha256).items():
            ns.release_blob(db, sha, times)
        db.flush()
    db.delete(qt)


def purge_dead(db: Session, user_id: int, kind: str) -> int:
    """清空历史：把某个 kind 下所有已失效的记录删掉，返回条数。"""
    rows = db.scalars(
        select(QuickTransfer).where(
            QuickTransfer.owner_id == user_id, QuickTransfer.kind == kind
        )
    ).all()
    doomed = [row for row in rows if _dead(row)]
    for row in doomed:
        purge(db, row)
    return len(doomed)
