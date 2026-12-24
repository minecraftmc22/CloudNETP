"""WebDAV 服务层：路径解析、PROPFIND 响应拼装、内存锁、子树复制。

设计取舍：
- 路径只是 nodes 树上的逻辑映射，文件名永不参与磁盘路径（磁盘按 sha256 寻址）；
- LOCK 采用「会话内假锁」：只完成协议握手（Windows 资源管理器必须有），
  不强制互斥，避免客户端异常退出后把文件永久锁死；
- 名称在 WebDAV 侧严格按客户端给的名字落库（不做 (2)(3) 改名），
  否则「另存为 / 覆盖」这类语义会变得不可预测。
"""

from __future__ import annotations

import hashlib
import hmac
import re
import time
import uuid
from datetime import datetime, timezone
from email.utils import formatdate
from urllib.parse import quote, unquote
from xml.sax.saxutils import escape

from fastapi import HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import node_service as ns
from . import shared_state
from .config import settings
from .models import DavTombstone, Node, User, utcnow

MAX_DEPTH = 8          # 递归深度保护（PROPFIND Depth: infinity 容易被滥用）
MAX_ENTRIES = 5000     # 单次 multistatus 的条目上限
LOCK_TTL = 3600        # 假锁有效期（秒）


# --------------------------------------------------------------------------- #
# 路径
# --------------------------------------------------------------------------- #
def split_path(path: str, *, encoded: bool = False) -> list[str]:
    """把路径拆成层级名。

    ASGI/FastAPI 传进来的 ``path`` 已经解码过一次（默认 ``encoded=False``），
    不能再 unquote，否则字面名 ``p%20q``（URL 里的 ``p%2520q``）会被二次解码成 ``p q``。
    Destination 头里的原始 URL 路径传 ``encoded=True``，按段做唯一一次解码：
    必须在拆分之后逐段解码，整体解码会把 %2F 变成真分隔符，产生越权路径。
    """
    segments: list[str] = []
    for part in (path or "").split("/"):
        if not part:
            continue
        name = (
            unquote(part, encoding="utf-8", errors="replace") if encoded else part
        )
        if name in ("", "."):
            continue
        if name == "..":
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "路径不能包含 ..")
        if len(name) > 255:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "路径层级名称过长")
        segments.append(name)
    if len(segments) > MAX_DEPTH:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "目录层级过深")
    return segments


def href_for(base: str, segments: list[str], is_dir: bool) -> str:
    """生成给客户端回填的 href（百分号编码，目录带尾斜杠）。"""
    path = base.rstrip("/") + "/" + "/".join(quote(seg, safe="") for seg in segments)
    if is_dir and not path.endswith("/"):
        path += "/"
    return path


def child_by_name(db: Session, user_id: int, parent_id: int | None, name: str) -> Node | None:
    stmt = select(Node).where(
        Node.user_id == user_id,
        Node.deleted_at.is_(None),
        # 快传暂存节点不属于「我的文件」：WebDAV 里也不能看到 / 改删
        Node.quick_owned.is_(False),
        func.lower(Node.name) == name.lower(),
    )
    if parent_id is None:
        stmt = stmt.where(Node.parent_id.is_(None))
    else:
        stmt = stmt.where(Node.parent_id == parent_id)
    return db.scalars(stmt.limit(1)).first()


def resolve(
    db: Session, user_id: int, segments: list[str]
) -> tuple[Node | None, Node | None, str | None]:
    """解析路径 → (父目录, 目标节点, 末段名)。

    根目录返回 (None, None, None)；中间层级缺失或不是目录时抛 404/409。
    """
    if not segments:
        return None, None, None
    parent: Node | None = None
    for index, name in enumerate(segments):
        node = child_by_name(db, user_id, parent.id if parent else None, name)
        if index == len(segments) - 1:
            return parent, node, name
        if node is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"路径不存在：{'/'.join(segments[: index + 1])}")
        if node.type != "folder":
            raise HTTPException(status.HTTP_409_CONFLICT, "路径中间层级不是文件夹")
        parent = node
    return parent, None, None


def require_collection(db: Session, user_id: int, segments: list[str]) -> Node | None:
    """解析一个已存在的目录（根目录返回 None）。"""
    parent, node, _ = resolve(db, user_id, segments)
    if not segments:
        return None
    if node is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "目标目录不存在")
    if node.type != "folder":
        raise HTTPException(status.HTTP_405_METHOD_NOT_ALLOWED, "目标不是文件夹")
    return node


def children(db: Session, user_id: int, parent_id: int | None) -> list[Node]:
    stmt = select(Node).where(
        Node.user_id == user_id,
        Node.deleted_at.is_(None),
        # 快传暂存节点不属于「我的文件」：WebDAV 目录列表里也不显示
        Node.quick_owned.is_(False),
    )
    if parent_id is None:
        stmt = stmt.where(Node.parent_id.is_(None))
    else:
        stmt = stmt.where(Node.parent_id == parent_id)
    return list(db.scalars(stmt.order_by(Node.type.desc(), func.lower(Node.name))).all())


# --------------------------------------------------------------------------- #
# XML 属性
# --------------------------------------------------------------------------- #
def http_date(value: datetime | None) -> str:
    stamp = (value or utcnow()).replace(tzinfo=timezone.utc).timestamp()
    return formatdate(stamp, usegmt=True)


def iso_date(value: datetime | None) -> str:
    return (value or utcnow()).strftime("%Y-%m-%dT%H:%M:%SZ")


def etag(node: Node | None) -> str:
    if node is None:
        return '"root"'
    if node.type == "folder":
        return f'"d{node.id}-{int(node.updated_at.timestamp())}"'
    return f'"{(node.blob_sha256 or "none")[:20]}-{node.size}"'


SUPPORTED_LOCK = (
    "<D:supportedlock>"
    "<D:lockentry><D:lockscope><D:exclusive/></D:lockscope><D:locktype><D:write/></D:locktype></D:lockentry>"
    "<D:lockentry><D:lockscope><D:shared/></D:lockscope><D:locktype><D:write/></D:locktype></D:lockentry>"
    "</D:supportedlock>"
)


def prop_xml(node: Node | None, quota: tuple[int, int] | None = None) -> str:
    """单个资源的全部属性。客户端只认自己需要的，多余的会被忽略。"""
    if node is None:
        props = [
            "<D:displayname>我的文件</D:displayname>",
            "<D:resourcetype><D:collection/></D:resourcetype>",
            f"<D:creationdate>{iso_date(None)}</D:creationdate>",
            f"<D:getlastmodified>{http_date(None)}</D:getlastmodified>",
            f"<D:getetag>{etag(None)}</D:getetag>",
        ]
    else:
        props = [
            f"<D:displayname>{escape(node.name)}</D:displayname>",
            f"<D:creationdate>{iso_date(node.created_at)}</D:creationdate>",
            f"<D:getlastmodified>{http_date(node.updated_at)}</D:getlastmodified>",
            f"<D:getetag>{etag(node)}</D:getetag>",
        ]
        if node.type == "folder":
            props.append("<D:resourcetype><D:collection/></D:resourcetype>")
            props.append("<D:getcontentlength>0</D:getcontentlength>")
        else:
            props.append("<D:resourcetype/>")
            props.append(f"<D:getcontentlength>{int(node.size or 0)}</D:getcontentlength>")
            props.append(
                f"<D:getcontenttype>{escape(node.mime or 'application/octet-stream')}</D:getcontenttype>"
            )
    props.append(SUPPORTED_LOCK)
    props.append("<D:lockdiscovery/>")
    if quota is not None:
        props.append(f"<D:quota-available-bytes>{max(0, quota[0])}</D:quota-available-bytes>")
        props.append(f"<D:quota-used-bytes>{max(0, quota[1])}</D:quota-used-bytes>")
    return "".join(props)


def response_xml(base: str, segments: list[str], node: Node | None, quota=None) -> str:
    is_dir = node is None or node.type == "folder"
    href = href_for(base, segments, is_dir)
    return (
        "<D:response>"
        f"<D:href>{escape(href)}</D:href>"
        f"<D:propstat><D:prop>{prop_xml(node, quota)}</D:prop>"
        "<D:status>HTTP/1.1 200 OK</D:status></D:propstat>"
        "</D:response>"
    )


def multistatus(entries: list[str]) -> str:
    return (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<D:multistatus xmlns:D="DAV:">' + "".join(entries) + "</D:multistatus>"
    )


# --------------------------------------------------------------------------- #
# 遍历
# --------------------------------------------------------------------------- #
def walk(
    db: Session,
    user_id: int,
    node: Node | None,
    segments: list[str],
    depth: int,
    quota: tuple[int, int] | None,
    base: str = "/dav",
) -> list[str]:
    """按 Depth 展开一个资源，返回已拼好的 <D:response> 列表。"""
    base_entries = [response_xml(base, segments, node, quota)]
    if depth <= 0:
        return base_entries
    if node is not None and node.type != "folder":
        return base_entries

    limit = MAX_ENTRIES
    frontier: list[tuple[Node | None, list[str], int]] = [(node, segments, depth)]
    while frontier and len(base_entries) < limit:
        current, current_segments, remaining = frontier.pop(0)
        if remaining <= 0:
            continue
        for child in children(db, user_id, current.id if current else None):
            child_segments = [*current_segments, child.name]
            base_entries.append(response_xml(base, child_segments, child))
            if child.type == "folder" and remaining > 1:
                frontier.append((child, child_segments, remaining - 1))
            if len(base_entries) >= limit:
                break
    return base_entries


# --------------------------------------------------------------------------- #
# sync-collection（RFC 6578 增量同步）
# --------------------------------------------------------------------------- #
SYNC_TOKEN_PREFIX = "http://cloudnetp.local/ns/sync/"


def _sync_sig(uid: int, stamp: int) -> str:
    raw = f"davsync:{uid}:{stamp}".encode("utf-8")
    return hmac.new(settings.SECRET_KEY.encode("utf-8"), raw, hashlib.sha256).hexdigest()[:32]


def make_sync_token(user_id: int, stamp: int | None = None) -> str:
    stamp = int(time.time()) if stamp is None else int(stamp)
    return f"{SYNC_TOKEN_PREFIX}{int(user_id)}/{stamp}/{_sync_sig(int(user_id), stamp)}"


def parse_sync_token(token: str, user_id: int) -> datetime:
    """解析客户端回传的 sync-token，返回上次同步时间（UTC naive）；非法抛 403。"""
    raw = (token or "").strip()
    if raw.startswith(SYNC_TOKEN_PREFIX):
        raw = raw[len(SYNC_TOKEN_PREFIX) :]
    parts = raw.split("/")
    if len(parts) != 3:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "同步令牌无效，请重新完整同步")
    uid_s, stamp_s, sig = parts
    if not (uid_s.isascii() and uid_s.isdigit() and stamp_s.isascii() and stamp_s.isdigit()):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "同步令牌无效，请重新完整同步")
    if int(uid_s) != int(user_id):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "同步令牌无效，请重新完整同步")
    stamp = int(stamp_s)
    expected = _sync_sig(int(user_id), stamp)
    if not hmac.compare_digest(expected.encode("utf-8"), sig.encode("utf-8")):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "同步令牌无效，请重新完整同步")
    if stamp > time.time() + 600:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "同步令牌无效，请重新完整同步")
    return datetime.fromtimestamp(stamp, tz=timezone.utc).replace(tzinfo=None)


def _node_segments(db: Session, user_id: int, node: Node) -> list[str] | None:
    """从节点回溯到根得到相对路径；祖先链断裂/成环返回 None。"""
    segments: list[str] = []
    seen: set[int] = set()
    current: Node | None = node
    while current is not None:
        if current.id in seen or len(segments) > 64:
            return None
        seen.add(current.id)
        segments.append(current.name)
        if current.parent_id is None:
            break
        parent = db.get(Node, current.parent_id)
        if parent is None or parent.user_id != user_id:
            return None
        current = parent
    segments.reverse()
    return segments


def _deleted_xml(base: str, segments: list[str], is_dir: bool = False) -> str:
    href = href_for(base, segments, bool(is_dir))
    return (
        "<D:response>"
        f"<D:href>{escape(href)}</D:href>"
        "<D:status>HTTP/1.1 404 Not Found</D:status>"
        "</D:response>"
    )


def sync_collection(
    db: Session,
    user_id: int,
    node: Node | None,
    segments: list[str],
    since: datetime | None,
    quota: tuple[int, int] | None,
    base: str = "/dav",
) -> str:
    """生成 sync-collection 的 multistatus。

    - ``since is None``：完整同步当前集合子树（深度 MAX_DEPTH，最多 MAX_ENTRIES 条）；
    - 带 since：返回该集合下 updated_at >= since 的变更（新建/修改给当前属性，
      软删除给 404 状态）；查询含边界秒，宁可重复也不漏变更。
    token 用 HMAC 绑定 user_id + 时间戳，防伪造；每次响应末尾带新 token。
    """
    prefix_len = len(segments)
    now = time.time()
    # 用查询前的时间戳（向下取整到秒）做新 token：查询期间/同秒内的提交下次会被 >= 带上
    stamp = int(now)
    entries: list[str] = []

    if since is None:
        entries = walk(db, user_id, node, segments, MAX_DEPTH, quota, base)
        token = make_sync_token(user_id, stamp)
        return sync_multistatus(entries, token)

    rows = db.scalars(
        select(Node)
        .where(
            Node.user_id == user_id,
            Node.quick_owned.is_(False),
            Node.updated_at >= since,
        )
        .order_by(Node.updated_at.asc(), Node.id.asc())
        .limit(MAX_ENTRIES + 1)
    ).all()
    if len(rows) > MAX_ENTRIES:
        raise HTTPException(
            status.HTTP_507_INSUFFICIENT_STORAGE,
            "本次同步变更过多，请重新完整同步目录",
        )
    seen_xml: set[str] = set()
    active_paths: set[tuple[str, ...]] = set()
    for item in rows:
        full = _node_segments(db, user_id, item)
        if full is None:
            continue
        # 只报告位于当前同步根集合内的节点（含根自身）
        if prefix_len and full[:prefix_len] != segments:
            continue
        if not prefix_len and not full:
            continue
        if item.deleted_at is not None:
            xml = _deleted_xml(base, full, item.type == "folder")
        else:
            xml = response_xml(base, full, item)
            active_paths.add(tuple(full))
        if xml in seen_xml:
            continue
        seen_xml.add(xml)
        entries.append(xml)
    # 已彻底 purge 的节点没有 Node 行了，用墓碑补 404；同路径若已重建则以现存节点为准
    tombs = db.scalars(
        select(DavTombstone)
        .where(DavTombstone.user_id == user_id, DavTombstone.deleted_at >= since)
        .order_by(DavTombstone.id.asc())
        .limit(MAX_ENTRIES + 1)
    ).all()
    if len(tombs) > MAX_ENTRIES:
        raise HTTPException(
            status.HTTP_507_INSUFFICIENT_STORAGE,
            "本次同步变更过多，请重新完整同步目录",
        )
    for tomb in tombs:
        full = [seg for seg in (tomb.path or "").split("/") if seg]
        if not full:
            continue
        if prefix_len and full[:prefix_len] != segments:
            continue
        if tuple(full) in active_paths:
            continue
        xml = _deleted_xml(base, full, bool(tomb.is_dir))
        if xml in seen_xml:
            continue
        seen_xml.add(xml)
        entries.append(xml)
    token = make_sync_token(user_id, stamp)
    return sync_multistatus(entries, token)


def sync_multistatus(entries: list[str], token: str) -> str:
    return (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<D:multistatus xmlns:D="DAV:">'
        + "".join(entries)
        + f"<D:sync-token>{escape(token)}</D:sync-token>"
        + "</D:multistatus>"
    )


# --------------------------------------------------------------------------- #
# 写锁（跨实例）：LOCK 真正生效，持锁期间其他客户端写入返回 423 Locked
# --------------------------------------------------------------------------- #
_LOCK_PREFIX = "dav:lock:"


class LockedError(RuntimeError):
    """目标路径被其他客户端锁定。"""


def _lock_key(user_id: int, segments: list[str]) -> str:
    path = "/".join(segments).encode("utf-8", "replace")
    digest = hashlib.sha256(path).hexdigest()[:32]
    return f"{_LOCK_PREFIX}{user_id}:{digest}"


def _now() -> float:
    import time

    return time.time()


def _token_id(token: str | None) -> str:
    """把 Lock-Token 统一成可比较的 UUID 文本（去尖括号、去 opaquelocktoken: 前缀）。"""
    text = (token or "").strip().strip("<>").strip()
    prefix = "opaquelocktoken:"
    if text.lower().startswith(prefix):
        text = text[len(prefix) :]
    return text.strip().lower()


def acquire_lock(
    user_id: int,
    segments: list[str],
    ttl: int = LOCK_TTL,
    *,
    token_hint: str | None = None,
    depth: str = "infinity",
) -> str:
    """申请/续期独占写锁。

    - ``token_hint`` 为 None：旧的「同路径重复 LOCK 直接续期返回同一 token」兼容语义；
    - ``token_hint`` 为字符串（路由层传当前 If 头里的 token，空串表示没带）：
      已有未过期锁时，只有匹配的 token 才能续期，否则抛 `LockedError`（423）。
    锁写进 shared_state：多实例下 A 实例 LOCK、B 实例 PUT 同样会看到这把锁。
    """
    key = _lock_key(user_id, segments)
    existing = shared_state.get_json(key)
    if isinstance(existing, dict) and existing.get("token"):
        old_token = str(existing["token"])
        if token_hint is None or _token_id(token_hint) == _token_id(old_token):
            shared_state.set_json(
                key,
                {"token": old_token, "depth": depth or "infinity"},
                max(1, int(ttl)),
            )
            return old_token
        raise LockedError("资源已被其他客户端锁定")
    token = f"opaquelocktoken:{uuid.uuid4()}"
    # add_json 原子抢占：并发 LOCK 只有一个实例成功
    if not shared_state.add_json(
        key, {"token": token, "depth": depth or "infinity"}, max(1, int(ttl))
    ):
        current = shared_state.get_json(key)
        if isinstance(current, dict) and current.get("token"):
            if token_hint is None or _token_id(token_hint) == _token_id(str(current["token"])):
                shared_state.set_json(key, current, max(1, int(ttl)))
                return str(current["token"])
        raise LockedError("资源已被其他客户端锁定")
    return token


def release_lock(user_id: int, segments: list[str], token: str | None) -> bool:
    """释放锁。token 不匹配时返回 False（客户端会当成 409 处理）。"""
    key = _lock_key(user_id, segments)
    existing = shared_state.get_json(key)
    if not isinstance(existing, dict) or not existing.get("token"):
        return True  # 幂等：客户端可能重复 UNLOCK
    given = _token_id(token)
    expected = _token_id(str(existing["token"]))
    # 有锁时必须给出匹配的 token；空的、带错 UUID 的、只有前缀的都不能放行
    if not given or given != expected:
        return False
    shared_state.delete(key)
    return True


def purge_expired_locks() -> None:
    """共享状态按 TTL 自动过期，无需主动扫描（保留旧入口供调用方兼容）。"""
    return None


def lock_holder(user_id: int, segments: list[str]) -> dict | None:
    """当前路径的锁信息（token / depth），无锁返回 None。"""
    lock = shared_state.get_json(_lock_key(user_id, segments))
    return lock if isinstance(lock, dict) and lock.get("token") else None


def assert_unlocked(
    user_id: int, segments: list[str], request_tokens: list[str] | None = None
) -> None:
    """写操作前检查目标路径及其祖先是否被别的客户端锁住。

    持锁请求必须带 ``If: (<opaquelocktoken:...>)``（或 Lock-Token）；
    缺少/不匹配时抛 423。集合上的 infinity 锁保护整棵子树，Depth: 0 只锁集合本身。
    """
    given = {_token_id(t) for t in (request_tokens or []) if _token_id(t)}
    # 根目录上的 infinity 锁保护整棵用户目录
    root_lock = lock_holder(user_id, [])
    if root_lock and _token_id(str(root_lock.get("token"))) not in given:
        if str(root_lock.get("depth") or "infinity").strip().lower() != "0":
            raise HTTPException(
                status.HTTP_423_LOCKED, "资源被其他客户端锁定，请先解锁或携带正确的 If 锁令牌"
            )
    for index in range(1, len(segments) + 1):
        lock = lock_holder(user_id, segments[:index])
        if not lock:
            continue
        if _token_id(str(lock.get("token"))) in given:
            continue
        depth = str(lock.get("depth") or "infinity").strip().lower()
        if index == len(segments) or depth != "0":
            raise HTTPException(
                status.HTTP_423_LOCKED, "资源被其他客户端锁定，请先解锁或携带正确的 If 锁令牌"
            )


def lock_xml(token: str, href: str, depth: str, ttl: int = LOCK_TTL) -> str:
    return (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<D:prop xmlns:D="DAV:"><D:lockdiscovery><D:activelock>'
        "<D:locktype><D:write/></D:locktype>"
        "<D:lockscope><D:exclusive/></D:lockscope>"
        f"<D:depth>{escape(depth or 'infinity')}</D:depth>"
        "<D:owner/>"
        f"<D:timeout>Second-{ttl}</D:timeout>"
        f"<D:locktoken><D:href>{escape(token)}</D:href></D:locktoken>"
        f"<D:lockroot><D:href>{escape(href)}</D:href></D:lockroot>"
        "</D:activelock></D:lockdiscovery></D:prop>"
    )


# --------------------------------------------------------------------------- #
# 写入辅助
# --------------------------------------------------------------------------- #
_INVALID_NAME = re.compile(r'[\\/:*?"<>|\x00-\x1f]')


def valid_name(name: str) -> str:
    name = (name or "").strip()
    if not name:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "名称不能为空")
    if len(name) > 255:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "名称过长（上限 255 字符）")
    if _INVALID_NAME.search(name):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, r'名称不能包含 \ / : * ? " < > | 等字符')
    return name


def quota_of(user: User) -> tuple[int, int]:
    from . import quota_service

    return quota_service.limit_bytes(user) - int(user.used_bytes or 0), int(user.used_bytes or 0)


def make_file(
    db: Session,
    user: User,
    parent_id: int | None,
    name: str,
    sha256: str,
    size: int,
    mime: str | None,
    *,
    replace: Node | None = None,
) -> Node:
    """PUT 落库：同名覆盖时复用节点行；旧内容保留为历史版本（仍持有旧 blob 引用）。"""
    now = utcnow()
    if replace is None:
        ns.retain_blob(db, sha256, size)
        node = Node(
            user_id=user.id,
            parent_id=parent_id,
            type="file",
            name=name,
            blob_sha256=sha256,
            size=size,
            mime=mime,
            created_at=now,
            updated_at=now,
        )
        db.add(node)
        db.flush()
        return node

    old_sha = replace.blob_sha256
    if old_sha != sha256:
        if old_sha:
            # 节点对旧 blob 的引用转交给版本记录：不 release_blob，ref_count 不变
            ns.add_version(
                db,
                user.id,
                replace,
                old_sha,
                int(replace.size or 0),
                replace.mime,
                replace.name,
            )
        ns.retain_blob(db, sha256, size)
        replace.blob_sha256 = sha256
    replace.size = size
    replace.mime = mime
    replace.name = name
    replace.updated_at = now
    return replace


def make_folder(db: Session, user: User, parent_id: int | None, name: str) -> Node:
    now = utcnow()
    node = Node(
        user_id=user.id,
        parent_id=parent_id,
        type="folder",
        name=name,
        size=0,
        created_at=now,
        updated_at=now,
    )
    db.add(node)
    db.flush()
    return node


def copy_subtree(db: Session, user: User, source: Node, dest_parent_id: int | None, dest_name: str) -> Node:
    """递归复制（文件夹含全部子项）；文件走 blob 引用，不复制字节。"""
    # 目标目录深度 + 源子树高度必须落在 MAX_DEPTH 内（只查相对深度会造出 >64 层）
    base_depth = (
        0
        if dest_parent_id is None
        else ns.node_depth(db, user.id, int(dest_parent_id)) + 1
    )
    if base_depth > ns.MAX_DEPTH or base_depth + ns.subtree_height(
        db, user.id, source.id, ns.MAX_DEPTH - base_depth
    ) > ns.MAX_DEPTH:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "目录层级过深，无法复制")
    if source.type == "file":
        ns.retain_blob(db, source.blob_sha256, source.size)
        now = utcnow()
        clone = Node(
            user_id=user.id,
            parent_id=dest_parent_id,
            type="file",
            name=dest_name,
            blob_sha256=source.blob_sha256,
            size=source.size,
            mime=source.mime,
            created_at=now,
            updated_at=now,
        )
        db.add(clone)
        db.flush()
        return clone

    root = make_folder(db, user, dest_parent_id, dest_name)
    queue: list[tuple[Node, Node]] = [(source, root)]
    guard = 0
    while queue and guard < MAX_ENTRIES:
        src_dir, dst_dir = queue.pop(0)
        for child in children(db, user.id, src_dir.id):
            guard += 1
            if child.type == "folder":
                new_dir = make_folder(db, user, dst_dir.id, child.name)
                queue.append((child, new_dir))
            else:
                ns.retain_blob(db, child.blob_sha256, child.size)
                now = utcnow()
                db.add(
                    Node(
                        user_id=user.id,
                        parent_id=dst_dir.id,
                        type="file",
                        name=child.name,
                        blob_sha256=child.blob_sha256,
                        size=child.size,
                        mime=child.mime,
                        created_at=now,
                        updated_at=now,
                    )
                )
    return root
