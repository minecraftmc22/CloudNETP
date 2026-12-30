"""分享链接：创建、状态判定、提取码校验与公开访问。

设计要点：
- token 用 secrets.token_urlsafe(32)（43 字符，不可枚举）
- 提取码只存 scrypt 哈希，服务端核验；连错 8 次锁 10 分钟（按 IP + 分享）
- 通过后发一个 HMAC 签名 Cookie（6 小时），下载/预览/文本/目录共用
- 文件夹分享只允许访问被分享子树内的节点，防止顺着 parent_id 越权
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import time
from datetime import timedelta

from fastapi import HTTPException, Request, Response, status
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from . import dl_ticket
from . import node_service as ns
from . import shared_state
from . import storage
from .models import BlockedBlob, Node, Share, User, utcnow
from .profile_service import author_payload
from .security import (
    client_ip,
    hash_password,
    sign_resource,
    verify_password,
    verify_resource,
)

CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"

_UNLOCK_WINDOW = 10 * 60
_UNLOCK_LIMIT = 8
_UNLOCK_PREFIX = "share:unlock:"

# 举报限流：同一 IP 对同一分享 10 分钟 1 次，全站每小时 30 次
_REPORT_WINDOW = 10 * 60
_REPORT_LIMIT = 1
_REPORT_GLOBAL_WINDOW = 3600
_REPORT_GLOBAL_LIMIT = 30
_REPORT_PREFIX = "share:report:"
_REPORT_GLOBAL_KEY = _REPORT_PREFIX + "global"


class _StateMapView:
    """测试兼容视图：旧代码直接 dict.pop / dict.clear 清理限流桶。"""

    def __init__(self, prefix: str) -> None:
        self._prefix = prefix

    def _name(self, key: str) -> str:
        return f"{self._prefix}{key}"

    def pop(self, key: str, default=None):
        shared_state.delete(self._name(key))
        return default

    def clear(self) -> None:
        shared_state.clear_prefix(self._prefix)

    def __contains__(self, key: str) -> bool:
        return shared_state.get_json(self._name(key)) is not None

    def __len__(self) -> int:
        return shared_state.count_prefix(self._prefix)


_unlock_failures = _StateMapView(_UNLOCK_PREFIX)
_report_failures = _StateMapView(_REPORT_PREFIX)


class _ReportGlobalView:
    """兼容旧测试/调用：_report_global.clear() 清空全站举报计数。"""

    def clear(self) -> None:
        shared_state.delete(_REPORT_GLOBAL_KEY)

    def __len__(self) -> int:
        data = shared_state.get_json(_REPORT_GLOBAL_KEY)
        return len(data) if isinstance(data, list) else 0


_report_global = _ReportGlobalView()


# --------------------------------------------------------------------------- #
# 工具
# --------------------------------------------------------------------------- #
def normalize_code(code: str | None) -> str:
    return (code or "").strip().replace(" ", "").upper()


def code_problem(code: str | None) -> str | None:
    text = normalize_code(code)
    if not text:
        return None
    if not 1 <= len(text) <= 8:
        return "提取码请填 1–8 位字母或数字"
    if not re.fullmatch(r"[A-Za-z0-9]{1,8}", text):
        return "提取码只能包含英文字母或数字"
    return None


def random_code(length: int = 4) -> str:
    return "".join(secrets.choice(CODE_ALPHABET) for _ in range(length))


def _iso(value) -> str | None:
    return value.isoformat() + "Z" if value else None


def cookie_name(token: str) -> str:
    return f"cnp_s_{token[:12]}"


# --------------------------------------------------------------------------- #
# 创建与展示
# --------------------------------------------------------------------------- #
def root_ids(share: Share) -> list[int]:
    """分享的根节点 id 列表：合集取 node_ids，单节点回退 node_id。"""
    if share.node_ids:
        try:
            data = json.loads(share.node_ids)
        except (TypeError, ValueError):
            data = None
        if isinstance(data, list):
            ids = [
                int(x)
                for x in data
                if isinstance(x, (int, str)) and str(x).isascii() and str(x).isdigit()
            ]
            if ids:
                return ids
    return [share.node_id]


def is_multi(share: Share) -> bool:
    return len(root_ids(share)) > 1


def create_share(
    db: Session,
    user: User,
    node: Node,
    *,
    days: int | None = None,
    code: str | None = None,
    max_downloads: int | None = None,
    nodes: list[Node] | None = None,
) -> Share:
    """创建分享：nodes 多于一项时生成「合集分享」，否则就是普通的单节点分享。"""
    items = nodes or [node]
    for item in items:
        assert_shareable(db, item)
    text = normalize_code(code)
    share = Share(
        user_id=user.id,
        node_id=items[0].id,
        node_ids=json.dumps([i.id for i in items]) if len(items) > 1 else None,
        token=secrets.token_urlsafe(32),
        extract_code=hash_password(text) if text else None,
        expires_at=utcnow() + timedelta(days=days) if days else None,
        max_downloads=max_downloads,
        download_count=0,
        revoked=False,
    )
    db.add(share)
    db.flush()
    return share


def _status_from(share: Share, alive: bool) -> str:
    if share.revoked:
        return "revoked"
    if share.expires_at and share.expires_at <= utcnow():
        return "expired"
    if share.max_downloads is not None and share.download_count >= share.max_downloads:
        return "exhausted"
    return "active" if alive else "missing"


def status_of(db: Session, share: Share, node: Node | None = None) -> str:
    ids = root_ids(share)
    if node is not None and len(ids) == 1:
        alive = not node.deleted_at
    else:
        alive = any(
            target is not None and not target.deleted_at
            for target in (db.get(Node, i) for i in ids)
        )
    return _status_from(share, alive)


def share_payload(
    db: Session, share: Share, node: Node | None = None, nodes: dict[int, Node] | None = None
) -> dict:
    ids = root_ids(share)
    multi = len(ids) > 1
    if nodes is None:
        nodes = {}
    if node is not None and node.user_id == share.user_id and not node.quick_owned:
        nodes[ids[0]] = node
    if multi:
        for rid in ids:
            if rid not in nodes:
                found = db.get(Node, rid)
                if found is not None and (found.user_id != share.user_id or found.quick_owned):
                    found = None
                nodes[rid] = found
    alive_nodes = [
        n
        for n in (
            nodes.get(i) for i in ids
        )
        if n is not None
        and not n.deleted_at
        and n.user_id == share.user_id
        and not n.quick_owned
    ]

    if multi:
        total = sum(int(n.size or 0) for n in alive_nodes if n.type == "file")
        alive_count = len(alive_nodes)
        return {
            "id": share.id,
            "token": share.token,
            "url": f"/s/{share.token}",
            "nodeId": share.node_id,
            "nodeIds": ids,
            "itemCount": alive_count,
            "name": f"{alive_count} 个项目",
            "type": "multi",
            "size": total,
            "icon": "i-folder",
            "previewKind": "none",
            "hasCode": bool(share.extract_code),
            "status": _status_from(share, bool(alive_nodes)),
            "expiresAt": _iso(share.expires_at),
            "maxDownloads": share.max_downloads,
            "downloadCount": share.download_count,
            "createdAt": _iso(share.created_at),
        }

    target = nodes.get(ids[0])
    if target is not None and (target.user_id != share.user_id or target.quick_owned):
        target = None
    alive = bool(target and not target.deleted_at)
    return {
        "id": share.id,
        "token": share.token,
        "url": f"/s/{share.token}",
        "nodeId": share.node_id,
        "nodeIds": ids,
        "itemCount": 1,
        "name": target.name if target else "（已删除）",
        "type": target.type if target else "file",
        "size": target.size if target else 0,
        "icon": ns.icon_for(target) if alive else "i-file",
        "previewKind": ns.preview_kind(target) if alive else "none",
        "hasCode": bool(share.extract_code),
        "status": status_of(db, share, target),
        "expiresAt": _iso(share.expires_at),
        "maxDownloads": share.max_downloads,
        "downloadCount": share.download_count,
        "createdAt": _iso(share.created_at),
    }


def _payloads(db: Session, shares: list[Share]) -> list[dict]:
    """批量算出分享列表项：一次取齐节点，避免远程库逐条往返。"""
    if not shares:
        return []
    ids: set[int] = set()
    for s in shares:
        ids.update(root_ids(s))
    nodes = {n.id: n for n in db.scalars(select(Node).where(Node.id.in_(ids))).all()}
    return [share_payload(db, s, nodes.get(s.node_id), nodes) for s in shares]


def is_live(payload: dict) -> bool:
    """还能用的分享（未过期、未取消、次数没用完、文件还在）。"""
    return payload.get("status") == "active"


# 单次最多扫这么多条：状态是靠节点存活 + 时间算出来的，没法直接用 SQL 过滤
SCAN_LIMIT = 2000


def split_items(db: Session, user_id: int) -> tuple[list[dict], list[dict]]:
    """把某人的全部分享拆成（还有效, 历史过期）两组，新的在前。"""
    shares = db.scalars(
        select(Share)
        .where(Share.user_id == user_id)
        .order_by(Share.created_at.desc())
        .limit(SCAN_LIMIT)
    ).all()
    items = _payloads(db, shares)
    live = [i for i in items if is_live(i)]
    dead = [i for i in items if not is_live(i)]
    return live, dead


def list_page(
    db: Session, user_id: int, *, page: int = 1, page_size: int = 10, scope: str = "all"
) -> dict:
    """分享列表分页。

    scope: active 只看还能用的 / history 只看过期与已取消 / all 全都要（老调用方默认）。
    状态是算出来的，所以先在内存里分组再分页，顺带返回两边的条数给按钮上的角标用。
    """
    page_size = max(1, min(100, int(page_size or 10)))
    live, dead = split_items(db, user_id)
    if scope == "active":
        pool = live
    elif scope == "history":
        pool = dead
    else:
        # 不分组时仍然按创建时间倒序（老接口的行为）
        pool = sorted(live + dead, key=lambda i: i.get("createdAt") or "", reverse=True)
    total = len(pool)
    pages = max(1, (total + page_size - 1) // page_size)
    page = max(1, min(pages, int(page or 1)))
    start = (page - 1) * page_size
    return {
        "items": pool[start : start + page_size],
        "total": total,
        "page": page,
        "pageSize": page_size,
        "pages": pages,
        "scope": scope if scope in {"active", "history"} else "all",
        "counts": {"active": len(live), "history": len(dead)},
    }


def purge_history(db: Session, user_id: int) -> int:
    """删掉某人所有已失效的分享记录（不动文件本体），返回条数。"""
    shares = db.scalars(
        select(Share).where(Share.user_id == user_id).limit(SCAN_LIMIT)
    ).all()
    doomed = [s for s, item in zip(shares, _payloads(db, shares)) if not is_live(item)]
    for share in doomed:
        db.delete(share)
    return len(doomed)


def list_for_user(db: Session, user_id: int, limit: int = 200) -> list[dict]:
    shares = db.scalars(
        select(Share)
        .where(Share.user_id == user_id)
        .order_by(Share.created_at.desc())
        .limit(limit)
    ).all()
    if not shares:
        return []
    # 一次批量取节点，避免远程库逐条往返（每条 0.5s 会拖到几十秒）
    ids: set[int] = set()
    for s in shares:
        ids.update(root_ids(s))
    nodes = {n.id: n for n in db.scalars(select(Node).where(Node.id.in_(ids))).all()}
    return [share_payload(db, s, nodes.get(s.node_id), nodes) for s in shares]


# --------------------------------------------------------------------------- #
# 公开访问
# --------------------------------------------------------------------------- #
def load_share(db: Session, token: str, *, allow_exhausted: bool = False) -> Share:
    share = db.scalars(select(Share).where(Share.token == token)).first()
    if not share:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "分享不存在，链接可能有误")
    if share.revoked:
        raise HTTPException(status.HTTP_410_GONE, "该分享已被取消")
    if share.expires_at and share.expires_at <= utcnow():
        raise HTTPException(status.HTTP_410_GONE, "该分享已过期")
    if (
        not allow_exhausted
        and share.max_downloads is not None
        and share.download_count >= share.max_downloads
    ):
        raise HTTPException(status.HTTP_410_GONE, "该分享的下载次数已用完")
    return share


def within_share(db: Session, share: Share, node: Node) -> bool:
    """节点是否落在任一被分享的子树内（防止越权访问同用户其它文件）。"""
    roots = set(root_ids(share))
    current: Node | None = node
    for _ in range(512):
        if current is None:
            return False
        if current.id in roots:
            return True
        if current.parent_id is None:
            return False
        current = db.get(Node, current.parent_id)
    return False


def node_of(db: Session, share: Share, node_id: int | None = None) -> Node:
    roots = root_ids(share)
    target_id = roots[0] if node_id is None else node_id
    node = db.get(Node, target_id)
    if not node or node.user_id != share.user_id or node.deleted_at or node.quick_owned:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "文件不存在或已被删除")
    if node.id not in roots and not within_share(db, share, node):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "文件不存在或已被删除")
    if node.type == "file" and node.blob_sha256 and is_blocked(db, node.blob_sha256):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "该文件已被举报确认，禁止分享")
    return node


def root_node(db: Session, share: Share) -> Node:
    """分享的代表节点：合集里首项被删/被拉黑时顺延到下一项。"""
    for rid in root_ids(share):
        node = db.get(Node, rid)
        if not node or node.user_id != share.user_id or node.deleted_at or node.quick_owned:
            continue
        if node.type == "file" and node.blob_sha256 and is_blocked(db, node.blob_sha256):
            continue
        return node
    raise HTTPException(status.HTTP_404_NOT_FOUND, "分享的内容已被删除")


# --------------------------------------------------------------------------- #
# 哈希黑名单（举报审核通过后生效）
# --------------------------------------------------------------------------- #
def is_blocked(db: Session, sha256: str) -> bool:
    return db.get(BlockedBlob, sha256) is not None


def blocked_in_subtree(db: Session, node: Node) -> list[str]:
    """返回节点子树里被拉黑的 blob 哈希（文件夹分享创建前检查用）。"""
    if node.type == "file":
        return [node.blob_sha256] if node.blob_sha256 and is_blocked(db, node.blob_sha256) else []
    ids = ns.subtree_ids(db, node.user_id, node.id)
    if not ids:
        return []
    tree_shas = set(
        db.scalars(
            select(Node.blob_sha256).where(
                Node.id.in_(ids), Node.blob_sha256.is_not(None)
            )
        ).all()
    )
    if not tree_shas:
        return []
    blocked = set(db.scalars(select(BlockedBlob.sha256)).all())
    return sorted(tree_shas & blocked)


def subtree_has_blocked(db: Session, user_id: int, root_id: int) -> bool:
    """整夹转存前的拦截：子树里只要有一个被拉黑的文件就拒绝。

    公开列表会剔除被拉黑的文件，但整夹转存直接走 copy_subtree，
    不查一层就等于绕过了举报审核。

    和 ``blocked_in_subtree(db, node)`` 是两件事：那个给「创建分享」返回哈希
    列表，这个只回答「整棵树里有没有」。**别用同一个名字**——重名会互相覆盖，
    ``assert_shareable`` 按两参数调用会直接 TypeError。
    """
    ids = ns.subtree_ids(db, user_id, root_id)
    if not ids:
        return False
    hit = db.scalar(
        select(Node.id)
        .join(BlockedBlob, BlockedBlob.sha256 == Node.blob_sha256)
        .where(
            Node.user_id == user_id,
            Node.id.in_(ids),
            Node.type == "file",
        )
        .limit(1)
    )
    return hit is not None


def assert_shareable(db: Session, node: Node) -> None:
    """创建分享前的黑名单 / 暂存区拦截（含文件夹子树）。"""
    if node.quick_owned:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, "待接收或快传暂存文件不能分享，请先保存到我的文件"
        )
    if blocked_in_subtree(db, node):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "包含已被举报确认的文件，禁止分享")


def filter_blocked(db: Session, items: list[dict]) -> list[dict]:
    """文件夹公开列表里剔除被拉黑的文件。"""
    file_ids = [int(i["id"]) for i in items if i.get("type") == "file"]
    if not file_ids:
        return items
    shas = {
        sha
        for sha in db.scalars(
            select(Node.blob_sha256).where(Node.id.in_(file_ids), Node.blob_sha256.is_not(None))
        ).all()
        if sha
    }
    if not shas:
        return items
    blocked = set(
        db.scalars(select(BlockedBlob.sha256).where(BlockedBlob.sha256.in_(shas))).all()
    )
    if not blocked:
        return items
    blocked_nodes = set(
        db.scalars(
            select(Node.id).where(Node.id.in_(file_ids), Node.blob_sha256.in_(blocked))
        ).all()
    )
    return [i for i in items if int(i["id"]) not in blocked_nodes]


# --------------------------------------------------------------------------- #
# 举报限流
# --------------------------------------------------------------------------- #
_GUARD_PRUNE_AT = 2000


def _prune_guard(bucket, now: float, window: float) -> None:
    """兼容旧调用（共享状态按 TTL 自动过期，保留为空操作）。"""
    return None


def _window_stamps(name: str, window: float, now: float) -> list[float]:
    data = shared_state.get_json(name)
    if not isinstance(data, list):
        return []
    out: list[float] = []
    for raw in data:
        try:
            stamp = float(raw)
        except (TypeError, ValueError):
            continue
        if now - stamp <= window:
            out.append(stamp)
    return out


def report_guard(ip: str, token: str) -> None:
    """检查并原子记录一次举报：多实例并发同样不会同时通过。"""
    now = time.time()
    per_key = f"{ip}|{token}"
    name = f"{_REPORT_PREFIX}{per_key}"
    with shared_state.distributed_lock(
        "share:report:lock:" + hashlib.sha256(per_key.encode()).hexdigest()[:20],
        ttl=10,
        timeout=5,
    ):
        q = _window_stamps(name, _REPORT_WINDOW, now)
        g = _window_stamps(_REPORT_GLOBAL_KEY, _REPORT_GLOBAL_WINDOW, now)
        if len(q) >= _REPORT_LIMIT or len(g) >= _REPORT_GLOBAL_LIMIT:
            raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "举报太频繁，请稍后再试")
        q.append(now)
        g.append(now)
        shared_state.set_json(name, q, _REPORT_WINDOW)
        shared_state.set_json(_REPORT_GLOBAL_KEY, g, _REPORT_GLOBAL_WINDOW)
        shared_state.limit_prefix(_REPORT_PREFIX, 5000)


def report_hit(ip: str, token: str) -> None:
    # 兼容旧调用：report_guard 已在锁内记录本次举报
    return None


def _has_access(request: Request, share: Share) -> bool:
    if not share.extract_code:
        return True
    raw = request.cookies.get(cookie_name(share.token))
    return bool(raw and verify_resource("share", share.id, raw, share.token))


def _set_access_cookie(response: Response, share: Share) -> None:
    value = sign_resource("share", share.id, ttl=6 * 3600, extra=share.token)
    response.set_cookie(
        key=cookie_name(share.token),
        value=value,
        max_age=6 * 3600,
        httponly=True,
        samesite="lax",
        path=f"/api/public/shares/{share.token}",
    )


def set_access_cookie(response: Response, share: Share) -> None:
    """外部入口：用提取码换来的授权写到响应上。"""
    _set_access_cookie(response, share)


# --------------------------------------------------------------------------- #
# 下载计次
# --------------------------------------------------------------------------- #
# 一次下载可能被拆成很多段 Range（播放器拖动、下载器多线程、断点续传）。
# 只给「第一段」计次有漏洞（`Range: bytes=0-` 直接拿整文件），逐段都计次又会把
# 「限 10 次」在几个分段里烧完。折中：第一段计次并下发一张续传票据，后续带上
# 这张票据、从中间开始的 Range 视为同一段下载；拿不出票据的一律计次，
# 所以 `bytes=1-` 这种绕过也只会消耗一次真实额度，不会白拿。
DL_TICKET_TTL = 2 * 3600


def dl_cookie_name(token: str) -> str:
    return f"cn_dl_{token[:12]}"


def _dl_extra(request: Request, share: Share, node: Node) -> str:
    """票据绑定到分享 + 节点 + 来源 IP + UA，拷给别人也用不了。"""
    ua = (request.headers.get("user-agent") or "")[:200]
    digest = hashlib.sha256(ua.encode("utf-8")).hexdigest()[:16]
    return f"{share.token}|{node.id}|{client_ip(request)}|{digest}"


def has_download_ticket(request: Request, share: Share, node: Node) -> bool:
    raw = request.cookies.get(dl_cookie_name(share.token))
    return bool(
        raw and verify_resource("share-dl", share.id, raw, _dl_extra(request, share, node))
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


def is_download_continuation(request: Request, share: Share, node: Node) -> bool:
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
    ticket = request.cookies.get(dl_cookie_name(share.token))
    if not ticket or not verify_resource("share-dl", share.id, ticket, _dl_extra(request, share, node)):
        return False
    # 票据只能覆盖一份文件的传输量：重放 bytes=1- 会很快把预算花光
    return dl_ticket.claim(ticket, end - start + 1, DL_TICKET_TTL)


def set_download_cookie(
    response: Response, request: Request, share: Share, node: Node, used: int | None = None
) -> None:
    value = sign_resource(
        "share-dl", share.id, ttl=DL_TICKET_TTL, extra=_dl_extra(request, share, node)
    )
    # 新票据的预算 = 文件大小 - 本次已经发出去的字节；后续续传从这里扣
    dl_ticket.grant(
        value,
        int(node.size or 0),
        _request_used(request, node) if used is None else used,
        DL_TICKET_TTL,
    )
    response.set_cookie(
        key=dl_cookie_name(share.token),
        value=value,
        max_age=DL_TICKET_TTL,
        httponly=True,
        samesite="lax",
        path=f"/api/public/shares/{share.token}",
    )


def count_download(db: Session, share: Share) -> None:
    """给这次下载记一次；带次数上限时用条件 UPDATE 原子扣，不会被并发绕过。"""
    if share.max_downloads is not None:
        result = db.execute(
            update(Share)
            .where(Share.id == share.id, Share.download_count < Share.max_downloads)
            .values(download_count=Share.download_count + 1)
        )
        if not result.rowcount:
            db.rollback()
            raise HTTPException(status.HTTP_410_GONE, "该分享的下载次数已用完")
    else:
        db.execute(
            update(Share)
            .where(Share.id == share.id)
            .values(download_count=Share.download_count + 1)
        )


def count_content_access(
    db: Session,
    request: Request,
    share: Share,
    node: Node,
    *,
    allow_continuation: bool = True,
) -> bool:
    """预览 / 读文本也算一次访问。

    有次数上限的分享不能靠 ``/preview``、``/text`` 无限取全文（审计发现：
    只调这两个接口时 download_count 永远是 0）。没有上限的分享不计次，
    ``downloadCount`` 保持「下载」语义。返回这次是否计了次，调用方据此下发
    续传票据，视频分段 / 后续请求不重复扣。

    ``allow_continuation=False`` 用于忽略请求头 Range 的接口（如 /text）：
    那里不看 Range、返回的是 max_bytes 前缀，不能拿一个很小的 bytes 区间冒充
    续传去消耗票据预算、却拿走几 MB 正文。
    """
    if share.max_downloads is None:
        return False
    if allow_continuation and is_download_continuation(request, share, node):
        return False
    count_download(db, share)
    return True


def _unlock_name(key: str) -> str:
    return f"{_UNLOCK_PREFIX}{key}"


def _unlock_lock_name(key: str) -> str:
    slug = hashlib.sha256(key.encode("utf-8", "replace")).hexdigest()[:24]
    return f"share:unlock:lock:{slug}"


def _guard(key: str) -> None:
    now = time.time()
    q = _window_stamps(_unlock_name(key), _UNLOCK_WINDOW, now)
    if len(q) >= _UNLOCK_LIMIT:
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "提取码错误次数过多，请 10 分钟后再试")


def check_access(request: Request, share: Share, code: str | None = None) -> bool:
    """校验访问权：免密直接过；有提取码则认 Cookie 或本次传入的 code。

    返回 True 表示本次是「用 code 换来的新授权」，调用方应调用 set_access_cookie 落 Cookie。
    尝试次数在验密码前就于锁内预占：并发猜码不能都在失败记录写入前同时通过；
    多实例下预占记录写 runtime_state，跨实例同样原子。
    """
    if _has_access(request, share):
        return False
    key = f"{client_ip(request)}|{share.id}"
    name = _unlock_name(key)
    now = time.time()
    with shared_state.distributed_lock(_unlock_lock_name(key), ttl=10, timeout=5):
        q = _window_stamps(name, _UNLOCK_WINDOW, now)
        if len(q) >= _UNLOCK_LIMIT:
            raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "提取码错误次数过多，请 10 分钟后再试")
        q.append(now)
        shared_state.set_json(name, q, _UNLOCK_WINDOW)
    if code and share.extract_code and verify_password(normalize_code(code), share.extract_code):
        with shared_state.distributed_lock(_unlock_lock_name(key), ttl=10, timeout=5):
            shared_state.delete(name)
        return True
    if not code:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "需要提取码")
    raise HTTPException(status.HTTP_401_UNAUTHORIZED, "提取码不正确")


def public_payload(
    request: Request, share: Share, node: Node, db: Session, *, unlocked: bool | None = None
) -> dict:
    ids = root_ids(share)
    has_code = bool(share.extract_code)
    if unlocked is None:
        unlocked = _has_access(request, share)
    # 带提取码且还没解锁时，不能把文件名 / 大小 / 清单泄露出去；只给页面渲染
    # 提取码门槛所需的元数据（是否要码、项数、分享者）。解锁后（cookie 或本次 code）
    # 才返回完整信息。合集尤其不能在这种状态下返回 items。
    locked = has_code and not unlocked
    base = {
        "token": share.token,
        "hasCode": has_code,
        "unlocked": unlocked,
        "expiresAt": _iso(share.expires_at),
        "maxDownloads": share.max_downloads,
        "downloadCount": share.download_count,
        "createdAt": _iso(share.created_at),
        "author": author_payload(db, share),
        "remainingDownloads": (
            None if share.max_downloads is None else max(0, share.max_downloads - share.download_count)
        ),
    }

    if len(ids) == 1:
        if locked:
            alive = bool(node and not node.deleted_at)
            base.update(
                {
                    "name": "",
                    "type": node.type if alive else "file",
                    "size": 0,
                    "mime": None,
                    "icon": "i-file",
                    "previewKind": "none",
                    "itemCount": 1,
                    "items": None,
                    "locked": True,
                }
            )
            return base
        base.update(
            {
                "name": node.name,
                "type": node.type,
                "size": node.size,
                "mime": node.mime,
                "icon": ns.icon_for(node),
                "previewKind": ns.preview_kind(node),
                "itemCount": 1,
                "items": None,
                "locked": False,
            }
        )
        return base

    # 合集分享：一次取全部根节点，按创建时选择的顺序排列。
    # 必须限定属于分享者：SQLite 主键未启用 AUTOINCREMENT，旧 root_ids 可能
    # 在节点被删后复用成别人的新节点，不校验会把他人文件名/大小泄露到公开页。
    nodes = db.scalars(
        select(Node).where(
            Node.id.in_(ids),
            Node.user_id == share.user_id,
            Node.quick_owned.is_(False),
            Node.deleted_at.is_(None),
        )
    ).all()
    order = {rid: idx for idx, rid in enumerate(ids)}
    nodes.sort(key=lambda n: order.get(n.id, len(order)))
    if locked:
        # 未解锁：只告诉有 N 项（用于门页文案），不返回 itemCount 之外的文件信息
        base.update(
            {
                "name": "",
                "type": "multi",
                "size": 0,
                "mime": None,
                "icon": "i-folder",
                "previewKind": "none",
                "itemCount": len(nodes),
                "items": None,
                "locked": True,
            }
        )
        return base
    folder_ids = [n.id for n in nodes if n.type == "folder"]
    counts: dict[int, int] = {}
    if folder_ids:
        for pid, cnt in db.execute(
            select(Node.parent_id, func.count())
            .where(
                Node.parent_id.in_(folder_ids),
                Node.user_id == share.user_id,
                Node.quick_owned.is_(False),
                Node.deleted_at.is_(None),
            )
            .group_by(Node.parent_id)
        ).all():
            counts[int(pid)] = int(cnt)

    items = [
        ns.node_payload(n, counts.get(n.id) if n.type == "folder" else None) for n in nodes
    ]
    items = filter_blocked(db, items)
    base.update(
        {
            "name": f"{len(items)} 个项目",
            "type": "multi",
            "size": sum(i["size"] for i in items if i["type"] == "file"),
            "mime": None,
            "icon": "i-folder",
            "previewKind": "none",
            "itemCount": len(items),
            "items": items,
            "locked": False,
        }
    )
    return base


def is_finished(db: Session, share: Share) -> bool:
    """已取消 / 已过期 / 下载次数用完：这种记录才能「删除记录」。"""
    return status_of(db, share) in {"revoked", "expired", "exhausted", "missing"}


def delete_record(db: Session, share: Share) -> None:
    """把已失效的分享记录删掉（不动文件本体）。"""
    db.delete(share)


def renew(
    db: Session, user: User, share: Share
) -> tuple[Share, str | None]:
    """按原分享的节点与时长重新生成一条链接；原来是带提取码的，换一个新的提取码。"""
    ids = root_ids(share)
    nodes = [db.get(Node, i) for i in ids]
    nodes = [n for n in nodes if n is not None and not n.deleted_at]
    if not nodes:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "原来的文件已经不在了，没法重新分享")
    days = None
    if share.expires_at:
        span = share.expires_at - share.created_at
        # 与分享接口 schema 的上限一致（le=3650），别把合法的长时长静默截成 1 年
        days = max(1, min(3650, round(span.total_seconds() / 86400) or 1))
    code = random_code(4) if share.extract_code else None
    fresh = create_share(
        db,
        user,
        nodes[0],
        days=days,
        code=code,
        max_downloads=share.max_downloads,
        nodes=nodes,
    )
    return fresh, code
