"""节点树业务逻辑：目录浏览、重名处理、移动环检测、级联软删、配额统计。

约定：
- 所有查询都带 user_id，天然多租户隔离；
- 文件名只做展示，永不参与磁盘路径（磁盘用的是 sha256）；
- used_bytes 统计包含回收站内的文件（空间确实还被占着）。
"""

from __future__ import annotations

import difflib
from collections import Counter
from collections.abc import Iterable
from datetime import datetime, timedelta

from fastapi import HTTPException, status
from sqlalchemy import delete, func, select, update
from sqlalchemy.orm import Session

from .models import AppealAttachment, Blob, BlockedBlob, DavTombstone, Node, NodeVersion, QuickTransfer, User, utcnow
from .storage import blob_exists, blob_path, defer_delete_blob, delete_blob
from .fuzzy import matches as fuzzy_match
from .fuzzy import normalize as fuzzy_normalize
from .fuzzy import rank as fuzzy_rank
from .fuzzy import split_tokens as fuzzy_tokens

MAX_DEPTH = 64  # 目录层级保护，同时防止异常数据造成死循环

IMAGE_EXT = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".svg", ".avif", ".ico"}
VIDEO_EXT = {".mp4", ".webm", ".mkv", ".mov", ".avi", ".m4v", ".m3u8", ".mpd"}
AUDIO_EXT = {
    ".mp3", ".flac", ".wav", ".ogg", ".oga", ".m4a", ".aac", ".opus",
    ".wma", ".ape", ".aiff", ".aif", ".dsf", ".wv",
}
ARCHIVE_EXT = {".zip", ".rar", ".7z", ".tar", ".gz", ".xz", ".bz2", ".tgz"}
DOC_EXT = {".doc", ".docx", ".odt", ".rtf", ".pdf", ".pages"}
SHEET_EXT = {".xls", ".xlsx", ".csv", ".tsv", ".ods", ".numbers"}
SLIDE_EXT = {".ppt", ".pptx", ".pps", ".ppsx", ".odp", ".key"}
TEXT_EXT = {".txt", ".md", ".markdown", ".log", ".srt", ".vtt", ".ass", ".sub", ".nfo"}
CODE_EXT = {
    ".py", ".js", ".ts", ".jsx", ".tsx", ".json", ".html", ".css", ".scss", ".vue",
    ".java", ".c", ".h", ".cpp", ".cs", ".go", ".rs", ".rb", ".php", ".sh", ".sql",
    ".yml", ".yaml", ".toml", ".ini", ".md", ".txt", ".log", ".xml",
    # 字幕与伴生资源也要能取到原始文本（播放器插件直接 fetch）
    ".vtt", ".srt", ".ass",
}

# 能在线预览的 Office 格式：
# - OOXML（docx/xlsx/pptx）：前端用 docx-preview / SheetJS / 自带解析器直接读 zip
# - ODF（odt/ods/odp）：同样是 zip，读 content.xml 就能还原
# - .doc/.ppt 是老的 OLE2 二进制，前端只能做文本级提取（保留文字、丢格式）
# - .rtf 是纯文本控制的富文本，自己写个小解析器足够
PREVIEW_DOCX_EXT = {".docx", ".docm"}
PREVIEW_SHEET_EXT = {".xlsx", ".xlsm", ".xls", ".csv", ".tsv"}
# 放映（.ppsx）和模板（.potx）跟 .pptx 是同一套 OOXML 结构，只差 presentation.xml
# 里的 show 标记，解析器照常读 ppt/presentation.xml + slideN.xml 即可。
PREVIEW_SLIDE_EXT = {".pptx", ".pptm", ".ppsx", ".ppsm", ".potx", ".potm"}
PREVIEW_MD_EXT = {".md", ".markdown"}
PREVIEW_ODOC_EXT = {".odt", ".ott", ".fodt"}
PREVIEW_OSHEET_EXT = {".ods", ".ots"}
PREVIEW_OSLIDE_EXT = {".odp", ".otp"}
PREVIEW_RTF_EXT = {".rtf"}
PREVIEW_LEGACY_DOC_EXT = {".doc"}
PREVIEW_LEGACY_PPT_EXT = {".ppt", ".pps", ".pot"}


def extension(name: str) -> str:
    dot = name.rfind(".")
    return name[dot:].lower() if dot > 0 else ""


def icon_for(node: Node) -> str:
    """列表/网格里显示的文件类型图标（对应 index.html icon-sprite 里的 symbol id）。

    先按扩展名判定，认不出再按 MIME 兜底（无扩展名的文件也能有个像样的图标）。
    """
    if node.type == "folder":
        return "i-folder"
    ext = extension(node.name)
    if ext in IMAGE_EXT:
        return "i-image"
    if ext in VIDEO_EXT:
        return "i-video"
    if ext in AUDIO_EXT:
        return "i-music"
    if ext == ".pdf" or (node.mime or "").lower() == "application/pdf":
        return "i-pdf"
    if ext in DOC_EXT:
        return "i-doc"
    if ext in SHEET_EXT:
        return "i-sheet"
    if ext in SLIDE_EXT:
        return "i-slide"
    if ext in ARCHIVE_EXT:
        return "i-archive"
    if ext in TEXT_EXT:
        return "i-text"
    if ext in CODE_EXT:
        return "i-code"

    mime = (node.mime or "").lower()
    if mime.startswith("image/"):
        return "i-image"
    if mime.startswith("video/"):
        return "i-video"
    if mime.startswith("audio/"):
        return "i-music"
    if mime == "application/pdf":
        return "i-pdf"
    if mime.startswith("text/"):
        return "i-text"
    return "i-file"


# 预览下发的 Content-Type 以扩展名为准，不用上传时客户端填的 MIME。
# 客户端把 invoice.pdf 的 X-File-Mime 写成 text/html，再打开预览，响应就会
# 在站点同源下被当成 HTML 执行（存储型 XSS）；PDF 预览还会为了内置查看器
# 去掉 CSP，等于把沙箱也一起关了。
_PREVIEW_MIME = {
    # 图片
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".bmp": "image/bmp",
    ".svg": "image/svg+xml",
    ".avif": "image/avif",
    ".ico": "image/x-icon",
    # 视频
    ".mp4": "video/mp4",
    ".webm": "video/webm",
    ".mkv": "video/x-matroska",
    ".mov": "video/quicktime",
    ".avi": "video/x-msvideo",
    ".m4v": "video/x-m4v",
    ".m3u8": "application/vnd.apple.mpegurl",
    ".mpd": "application/dash+xml",
    # 音频
    ".mp3": "audio/mpeg",
    ".flac": "audio/flac",
    ".wav": "audio/wav",
    ".ogg": "audio/ogg",
    ".oga": "audio/ogg",
    ".m4a": "audio/mp4",
    ".aac": "audio/aac",
    ".opus": "audio/opus",
    ".wma": "audio/x-ms-wma",
    ".ape": "audio/x-ape",
    ".aiff": "audio/aiff",
    ".aif": "audio/aiff",
    ".dsf": "audio/dsf",
    ".wv": "audio/x-wavpack",
}


def preview_mime(kind: str, mime: str | None = None, name: str = "") -> str | None:
    """预览下发的 Content-Type：按预览类型 + 扩展名给安全值。

    - Office 统一 application/octet-stream：前端只读字节自己解析，Chrome 遇到
      application/vnd.ms-powerpoint 这类插件 MIME 会把 fetch 响应吞成 204（实测）；
    - PDF 强制 application/pdf：浏览器内置查看器需要，但绝不能沿用客户端 MIME；
    - 图片/音视频按扩展名映射，认不出的扩展名一律按二进制流下发。
    """
    ext = extension(name)
    if kind in {
        "docx", "doc", "odoc", "rtf",
        "sheet", "osheet",
        "slide", "ppt", "oslide",
    }:
        return "application/octet-stream"
    if kind == "pdf":
        return "application/pdf"
    if kind in ("text", "markdown"):
        return "text/plain; charset=utf-8"
    return _PREVIEW_MIME.get(ext, "application/octet-stream")


# 文档类的在线预览上限：这些格式要把整个文件读进内存再解析，体积一大浏览器就卡死，
# 不如干脆让用户下载。图片/音视频/PDF 是流式或浏览器原生渲染，不受此限。
PREVIEW_MAX_BYTES = 50 * 1024 * 1024
PREVIEW_SIZE_LIMITED = {
    "docx", "doc", "odoc", "rtf",
    "sheet", "osheet",
    "slide", "ppt", "oslide",
    "markdown", "text",
}


def preview_kind(node: Node, *, is_admin: bool = False) -> str:
    """前端预览器类型。

    取值：image / video / audio / pdf / markdown / text /
          docx / sheet / slide（OOXML）/ odoc / osheet / oslide（OpenDocument）/
          rtf / doc / ppt（旧二进制，文本级提取）/
          toolarge（文档类超 50 MB，只提示下载）/ none。

    管理员不受 50 MB 体积限制（admin 预览大文件不走 toolarge 分支）。
    HTML、SVG 一律按文本处理，不给它们在同源下当文档执行的机会。
    所有 Office 解析都在浏览器里做，服务端只把二进制流出去。
    """
    kind = _preview_kind_raw(node)
    if kind in PREVIEW_SIZE_LIMITED and (node.size or 0) > PREVIEW_MAX_BYTES and not is_admin:
        return "toolarge"
    return kind


def _preview_kind_raw(node: Node) -> str:
    if node.type != "file" or not node.blob_sha256:
        return "none"
    ext = extension(node.name)
    mime = (node.mime or "").lower()

    if ext == ".pdf":
        return "pdf"
    if ext in IMAGE_EXT:
        return "image"
    if ext in VIDEO_EXT:
        return "video"
    if ext in AUDIO_EXT:
        return "audio"
    if ext in PREVIEW_MD_EXT:
        return "markdown"
    if ext in PREVIEW_DOCX_EXT:
        return "docx"
    if ext in PREVIEW_SHEET_EXT:
        return "sheet"
    if ext in PREVIEW_SLIDE_EXT:
        return "slide"
    if ext in PREVIEW_ODOC_EXT:
        return "odoc"
    if ext in PREVIEW_OSHEET_EXT:
        return "osheet"
    if ext in PREVIEW_OSLIDE_EXT:
        return "oslide"
    if ext in PREVIEW_RTF_EXT:
        return "rtf"
    if ext in PREVIEW_LEGACY_DOC_EXT:
        return "doc"
    if ext in PREVIEW_LEGACY_PPT_EXT:
        return "ppt"
    if ext in CODE_EXT or mime.startswith("text/"):
        return "text"
    return "none"


def node_payload(node: Node, child_count: int | None = None, *, is_admin: bool = False) -> dict:
    return {
        "id": node.id,
        "type": node.type,
        "name": node.name,
        "size": node.size,
        "mime": node.mime,
        "icon": icon_for(node),
        "ext": extension(node.name),
        "previewKind": preview_kind(node, is_admin=is_admin),
        "parentId": node.parent_id,
        "createdAt": node.created_at.isoformat() + "Z" if node.created_at else None,
        "updatedAt": node.updated_at.isoformat() + "Z" if node.updated_at else None,
        "deletedAt": node.deleted_at.isoformat() + "Z" if node.deleted_at else None,
        "childCount": child_count,
    }


# --------------------------------------------------------------------------- #
# 读取
# --------------------------------------------------------------------------- #
def pending_send_node(db: Session, node: Node, user_id: int) -> bool:
    """这个快传文件是不是「发给我的、还没同意」的那一份。

    待接收副本挂在接收方名下（预览、下载全部走现有的节点接口），但它属于暂存区，
    默认对 `get_node` 不可见 —— 只有接收方本人、且这条快传还在待接收状态（未过期、
    未取消、未删除）时放行，这样双击预览不用另造一套接口。
    只读：任何改名 / 移动 / 复制 / 删除 / 分享都必须带 writable=True 被挡掉。
    """
    if not node.pending_send_id or node.deleted_at:
        return False
    qt = db.get(QuickTransfer, node.pending_send_id)
    if qt is None or qt.kind != "send" or qt.peer_id != user_id:
        return False
    if qt.revoked or qt.send_status != "pending":
        return False
    if qt.expires_at and qt.expires_at <= utcnow():
        return False
    return True


def get_node(
    db: Session,
    user_id: int,
    node_id: int,
    *,
    allow_deleted: bool = False,
    writable: bool = False,
) -> Node:
    node = db.get(Node, node_id)
    if not node or node.user_id != user_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "文件不存在或无权访问")
    if node.deleted_at and not allow_deleted:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "该文件在回收站中")
    # 快传专用文件只能通过取件码访问（待接收的站内快传除外，接收方要能先看内容）；
    # 待接收副本只给只读预览/下载，写操作（改名/移动/复制/删除/分享/生成取件码）一律拒绝。
    if node.quick_owned:
        if not pending_send_node(db, node, user_id):
            raise HTTPException(status.HTTP_404_NOT_FOUND, "文件不存在或无权访问")
        if writable:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST, "待接收的快传文件在同意接收前不能修改或分享"
            )
    return node


def require_parent(db: Session, user_id: int, parent_id: int | None) -> Node | None:
    """校验目标文件夹：必须存在、属于自己、是文件夹、不在回收站。

    快传暂存副本（quick_owned）对外不可见，也不能被当成上传/复制/建目录的目标：
    它们会在接收/拒绝/过期时整棵删除，往里写东西等于把文件放进定时炸弹。
    """
    if parent_id is None:
        return None
    parent = get_node(db, user_id, parent_id)
    if parent.type != "folder" or parent.quick_owned:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "目标不是文件夹")
    return parent


def breadcrumb(db: Session, user_id: int, parent_id: int | None) -> list[dict]:
    """从根到当前目录的路径，第一项固定是根。"""
    trail: list[dict] = []
    current = parent_id
    seen: set[int] = set()
    while current is not None and current not in seen:
        seen.add(current)
        node = db.get(Node, current)
        if not node or node.user_id != user_id:
            break
        trail.append({"id": node.id, "name": node.name})
        current = node.parent_id
    trail.reverse()
    return [{"id": None, "name": "我的文件"}, *trail]


def _children_filters(user_id: int, parent_id: int | None):
    return (
        Node.user_id == user_id,
        Node.parent_id.is_(None) if parent_id is None else Node.parent_id == parent_id,
        Node.deleted_at.is_(None),
        # 快传文件不属于「我的文件」，只在快传里出现
        Node.quick_owned.is_(False),
    )


def count_children(db: Session, user_id: int, parent_id: int | None) -> int:
    """某目录下的可见子项总数（分页接口用，不加载行）。"""
    return int(
        db.scalar(
            select(func.count()).select_from(Node).where(*_children_filters(user_id, parent_id))
        )
        or 0
    )


def list_children(
    db: Session,
    user_id: int,
    parent_id: int | None,
    sort: str = "name",
    order: str = "asc",
    *,
    is_admin: bool = False,
    limit: int | None = None,
    offset: int = 0,
) -> list[dict]:
    sort_column = {
        "name": Node.name,
        "size": Node.size,
        "updated": Node.updated_at,
        "created": Node.created_at,
    }.get(sort, Node.name)
    ordering = sort_column.desc() if order == "desc" else sort_column.asc()

    stmt = (
        select(Node)
        .where(*_children_filters(user_id, parent_id))
        # 文件夹永远排在文件前面（'folder' > 'file'，倒序即文件夹在前）
        .order_by(Node.type.desc(), ordering, Node.id.asc())
    )
    if offset:
        stmt = stmt.offset(max(0, int(offset)))
    if limit is not None:
        stmt = stmt.limit(max(1, int(limit)))
    rows = db.scalars(stmt).all()

    counts = child_counts(db, user_id, [n.id for n in rows if n.type == "folder"])
    return [node_payload(n, counts.get(n.id), is_admin=is_admin) for n in rows]


def child_counts(db: Session, user_id: int, folder_ids: Iterable[int]) -> dict[int, int]:
    ids = [i for i in folder_ids]
    if not ids:
        return {}
    rows = db.execute(
        select(Node.parent_id, func.count(Node.id))
        .where(
            Node.user_id == user_id,
            Node.parent_id.in_(ids),
            Node.deleted_at.is_(None),
        )
        .group_by(Node.parent_id)
    ).all()
    return {int(pid): int(count) for pid, count in rows if pid is not None}


def _norm_name_column():
    """把 name 变成「小写 + 去掉分隔符」的 SQL 表达式。

    跟 fuzzy.normalize 的口径保持一致，这样「年度报告」能匹配「2024-年度_报告.pdf」。
    SQLite 与 MySQL 都有 replace()，不用为此分家。
    """
    col = func.lower(Node.name)
    for ch in (" ", "-", "_", ".", "·", "・"):
        col = func.replace(col, ch, "")
    return col


# 子序列兜底时最多扫这么多行：个人网盘够用，也挡住超大库把搜索拖死
FUZZY_SCAN_LIMIT = 3000


def search(db: Session, user_id: int, keyword: str, limit: int = 200, *, is_admin: bool = False) -> list[dict]:
    text = (keyword or "").strip()
    tokens = fuzzy_tokens(text)
    if not tokens:
        return []

    base = [
        Node.user_id == user_id,
        Node.deleted_at.is_(None),
        Node.quick_owned.is_(False),
    ]
    norm_name = _norm_name_column()
    # 每个词都要命中（AND），词之间用归一化后的名字做 LIKE
    conds = base + [norm_name.like(f"%{word}%") for word in tokens]
    rows = db.scalars(
        select(Node)
        .where(*conds)
        .order_by(Node.type.desc(), Node.updated_at.desc())
        .limit(limit * 2)
    ).all()

    # 一个都没命中时补一次「子序列」兜底：把整库名字扫一遍，让 rpt 也能找到 report.txt
    if not rows and len(fuzzy_normalize(text)) <= 10:
        candidates = db.scalars(
            select(Node)
            .where(*base)
            .order_by(Node.updated_at.desc())
            .limit(FUZZY_SCAN_LIMIT)
        ).all()
        rows = [node for node in candidates if fuzzy_match(node.name, text)]

    rows = fuzzy_rank(rows, text, key=lambda node: node.name)[:limit]

    # 补上面包屑，搜索结果也能看出文件在哪
    paths: dict[int, str] = {}

    def path_of(node: Node) -> str:
        if node.parent_id is None:
            return "我的文件"
        if node.parent_id in paths:
            return paths[node.parent_id]
        trail = breadcrumb(db, user_id, node.parent_id)
        label = " / ".join(part["name"] for part in trail)
        paths[node.parent_id] = label
        return label

    counts = child_counts(db, user_id, [n.id for n in rows if n.type == "folder"])
    items = []
    for node in rows:
        payload = node_payload(node, counts.get(node.id), is_admin=is_admin)
        payload["path"] = path_of(node)
        items.append(payload)
    return items


# --------------------------------------------------------------------------- #
# 名称
# --------------------------------------------------------------------------- #
def name_conflict(
    db: Session, user_id: int, parent_id: int | None, name: str, exclude_id: int | None = None
) -> bool:
    stmt = select(Node.id).where(
        Node.user_id == user_id,
        Node.parent_id.is_(None) if parent_id is None else Node.parent_id == parent_id,
        Node.deleted_at.is_(None),
        # 快传文件不在「我的文件」里，不参与同名判断
        Node.quick_owned.is_(False),
        func.lower(Node.name) == name.lower(),
    )
    if exclude_id is not None:
        stmt = stmt.where(Node.id != exclude_id)
    return db.scalar(stmt.limit(1)) is not None


def unique_name(
    db: Session, user_id: int, parent_id: int | None, name: str, exclude_id: int | None = None
) -> str:
    """同名时自动加 (1) (2) (3)…，从第一份副本起就带序号。

    以前是从 (2) 起编号（Windows 资源管理器的习惯），但用户对「第一份副本」
    的预期就是 `名字 (1)`，所以统一从 1 开始。
    """
    if not name_conflict(db, user_id, parent_id, name, exclude_id):
        return name
    stem, dot, suffix = name.rpartition(".")
    if not dot or len(stem) < 1:
        stem, suffix = name, ""
    index = 1
    while index < 1000:
        candidate = f"{stem} ({index})" + (f".{suffix}" if suffix else "")
        if not name_conflict(db, user_id, parent_id, candidate, exclude_id):
            return candidate
        index += 1
    raise HTTPException(status.HTTP_409_CONFLICT, "同名文件过多，请换个名字")


# --------------------------------------------------------------------------- #
# 写入
# --------------------------------------------------------------------------- #
def node_depth(db: Session, user_id: int, node_id: int) -> int:
    """节点深度（根节点为 0）。用 visited 防异常环。"""
    depth = 0
    current: int | None = int(node_id)
    seen: set[int] = set()
    while current is not None and current not in seen:
        seen.add(current)
        parent = db.scalar(
            select(Node.parent_id).where(Node.id == current, Node.user_id == user_id)
        )
        if parent is None:
            break
        current = int(parent)
        depth += 1
    return depth


def subtree_height(db: Session, user_id: int, root_id: int, limit: int = MAX_DEPTH) -> int:
    """子树最大相对深度（根自身 0，叶子 0）。超过 limit 就提前返回，避免为判超限扫全树。"""
    height = 0
    frontier: list[tuple[int, int]] = [(int(root_id), 0)]
    seen: set[int] = {int(root_id)}
    while frontier:
        depths = {nid: depth for nid, depth in frontier}
        rows = db.execute(
            select(Node.id, Node.parent_id).where(
                Node.user_id == user_id,
                Node.parent_id.in_(list(depths)),
                Node.deleted_at.is_(None),
            )
        ).all()
        next_frontier: list[tuple[int, int]] = []
        for child_id, parent_id in rows:
            cid = int(child_id)
            if cid in seen:
                continue
            seen.add(cid)
            depth = depths.get(int(parent_id), 0) + 1 if parent_id is not None else 1
            if depth > height:
                height = depth
            if height > limit:
                return height
            next_frontier.append((cid, depth))
        frontier = next_frontier
    return height


def create_folder(db: Session, user: User, parent_id: int | None, name: str) -> Node:
    require_parent(db, user.id, parent_id)
    depth = 0 if parent_id is None else node_depth(db, user.id, int(parent_id)) + 1
    if depth > MAX_DEPTH:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "目录层级过深，请先整理一下目录")
    node = Node(
        user_id=user.id,
        parent_id=parent_id,
        type="folder",
        name=unique_name(db, user.id, parent_id, name),
        size=0,
    )
    db.add(node)
    db.flush()
    return node


def copy_subtree(
    db: Session,
    user: User,
    node: Node,
    parent_id: int | None,
    *,
    _depth: int = 0,
) -> tuple[Node, int]:
    """把节点（含子树）复制为 user 名下 parent_id 的副本。

    文件复用同一 blob（retain_blob），不复制物理数据。
    返回 (新根节点, 新增逻辑字节数)。
    """
    if _depth > 64:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "目录层级过深，无法转存")
    require_parent(db, user.id, parent_id)
    if _depth == 0:
        # 校验「落点目录深度 + 源子树高度」而不是只看源子树自身高度
        base_depth = (
            0
            if parent_id is None
            else node_depth(db, user.id, int(parent_id)) + 1
        )
        if base_depth > MAX_DEPTH or base_depth + subtree_height(
            db, user.id, node.id, MAX_DEPTH - base_depth
        ) > MAX_DEPTH:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST, "目录层级过深，无法复制或转存"
            )
    if node.type == "folder":
        clone = Node(
            user_id=user.id,
            parent_id=parent_id,
            type="folder",
            name=unique_name(db, user.id, parent_id, node.name),
            size=0,
        )
        db.add(clone)
        db.flush()
        added = 0
        children = db.scalars(
            select(Node).where(
                Node.user_id == node.user_id,
                Node.parent_id == node.id,
                Node.deleted_at.is_(None),
            )
        ).all()
        for child in children:
            _, child_added = copy_subtree(
                db, user, child, clone.id, _depth=_depth + 1
            )
            added += child_added
        return clone, added
    # 文件：blob 引用 +1，名字落到目标目录（重名自动 (2)）
    if node.blob_sha256:
        retain_blob(db, node.blob_sha256, node.size)
    clone = Node(
        user_id=user.id,
        parent_id=parent_id,
        type="file",
        name=unique_name(db, user.id, parent_id, node.name),
        blob_sha256=node.blob_sha256,
        size=node.size,
        mime=node.mime,
    )
    db.add(clone)
    db.flush()
    return clone, int(node.size or 0)


def rename_node(db: Session, user: User, node: Node, name: str) -> Node:
    if node.name == name:
        return node
    node.name = unique_name(db, user.id, node.parent_id, name, exclude_id=node.id)
    node.updated_at = utcnow()
    return node


def move_node(db: Session, user: User, node: Node, target_parent: int | None) -> Node:
    if target_parent == node.parent_id:
        return node
    if node.type == "folder" and target_parent is not None:
        if target_parent == node.id:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "不能移动到自身内部")
        # 目标不能是自己的子孙，否则会形成环
        if node.id in ancestor_ids(db, user.id, target_parent):
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "不能移动到自己的子文件夹里")
    require_parent(db, user.id, target_parent)
    if node.type == "folder":
        new_depth = (
            0
            if target_parent is None
            else node_depth(db, user.id, int(target_parent)) + 1
        )
        if new_depth > MAX_DEPTH or new_depth + subtree_height(
            db, user.id, node.id, MAX_DEPTH - new_depth
        ) > MAX_DEPTH:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "目录层级过深，无法移动")
    node.parent_id = target_parent
    node.name = unique_name(db, user.id, target_parent, node.name, exclude_id=node.id)
    node.updated_at = utcnow()
    return node


def ancestor_ids(db: Session, user_id: int, node_id: int | None) -> set[int]:
    """自身 + 所有上级 id。

    用 visited 集合防环，而不是 MAX_DEPTH 截断：截断会把 64 层以上的祖先漏掉，
    「把顶层目录移进自己的深层子目录」就查不出环了。环上走到重复节点即停。
    """
    result: set[int] = set()
    current = node_id
    while current is not None and current not in result:
        result.add(current)
        parent = db.scalar(select(Node.parent_id).where(Node.id == current, Node.user_id == user_id))
        current = int(parent) if parent is not None else None
    return result


def subtree_ids(
    db: Session, user_id: int, root_id: int, *, include_deleted: bool = False
) -> list[int]:
    """广度优先收集整棵子树（含自身）。

    visited 集合既防环也免掉了 MAX_DEPTH 截断：正常但很深的目录树不会被漏掉，
    异常数据里的环也能停下来。``include_deleted`` 给彻底删除用（活跃节点也要带走）。
    """
    collected = [root_id]
    seen = {root_id}
    frontier = [root_id]
    while frontier:
        stmt = select(Node.id).where(
            Node.user_id == user_id,
            Node.parent_id.in_(frontier),
        )
        if not include_deleted:
            stmt = stmt.where(Node.deleted_at.is_(None))
        children = [int(i) for i in db.scalars(stmt).all()]
        frontier = [i for i in children if i not in seen]
        seen.update(frontier)
        collected.extend(frontier)
    return collected


def detach_trashed_children(db: Session, user_id: int, parent_ids: list[int]) -> int:
    """把挂在本次要删的节点下、但早就单独进过回收站的条目摘出来。

    不然「先删 1/文件1、再删整个 1」时，文件1 会因为父节点也在回收站里而被当成
    这次删除的一部分（``trash_list`` 正是按这个规则过滤子项的），用户单独删的那一条
    就消失了 —— 表现就是"文件1 被放回了 1 里"。

    摘出来只是把 ``parent_id`` 置空，``restore_parent_id`` 仍是它当初的原父：
    于是它成为回收站里的独立顶层条目，清空 1、还原 1 都不会带走它；
    单独还原它时若原目录已不在，照旧回根目录。
    """
    rows = db.scalars(
        select(Node).where(
            Node.user_id == user_id,
            Node.parent_id.in_(parent_ids),
            Node.deleted_at.is_not(None),
        )
    ).all()
    for row in rows:
        row.parent_id = None
    return len(rows)


def soft_delete(db: Session, user: User, node: Node) -> int:
    ids = subtree_ids(db, user.id, node.id) if node.type == "folder" else [node.id]
    now = utcnow()
    if node.type == "folder" and ids:
        # 先摘再标删：ids 只含还没删过的节点，两者不重叠
        detach_trashed_children(db, user.id, ids)
    db.execute(
        update(Node)
        .where(Node.id.in_(ids))
        .values(deleted_at=now, restore_parent_id=node.parent_id, updated_at=now)
    )
    return len(ids)


def restore_node(db: Session, user: User, node: Node) -> None:
    """还原整棵子树；原父目录若不在了就回到根目录。"""
    target = node.restore_parent_id
    if target is not None:
        parent = db.get(Node, target)
        if not parent or parent.user_id != user.id or parent.deleted_at or parent.type != "folder":
            target = None
    ids = trash_subtree_ids(db, user.id, node.id)
    node.parent_id = target
    node.name = unique_name(db, user.id, target, node.name, exclude_id=node.id)
    node.deleted_at = None
    node.restore_parent_id = None
    node.updated_at = utcnow()
    for child_id in ids:
        if child_id == node.id:
            continue
        child = db.get(Node, child_id)
        if child and child.deleted_at:
            child.deleted_at = None
            child.restore_parent_id = None


def trash_subtree_ids(db: Session, user_id: int, root_id: int) -> list[int]:
    """收集回收站里的整棵子树（含自身），还原与彻底删除共用。

    不能复用 ``subtree_ids``：那个函数筛 ``deleted_at IS NULL``，而进了回收站的子树
    每一层都带着删除标记，用它只会收集到根节点自己，深层文件行被落下 —— 父行没了、
    子行还在，变成永远清不掉的幽灵（还占配额）。

    visited 集合防环；不做 MAX_DEPTH 截断，否则很深的回收站子树会漏删。
    """
    collected = [root_id]
    seen = {root_id}
    frontier = [root_id]
    while frontier:
        children = [int(i) for i in db.scalars(
            select(Node.id).where(
                Node.user_id == user_id,
                Node.parent_id.in_(frontier),
                # 只收回收站里的：万一有活跃子节点（不该出现）也绝不牵连
                Node.deleted_at.is_not(None),
            )
        ).all()]
        frontier = [i for i in children if i not in seen]
        seen.update(frontier)
        collected.extend(frontier)
    return collected


def purge_node(db: Session, user: User, node: Node) -> int:
    """彻底删除：整棵子树的节点行一起删，并按实际引用次数递减 blob 计数。

    这里必须收**整棵子树（含活跃节点）**，不能像回收站还原那样只看 deleted_at：
    「关闭回收站后普通删除」和「对活跃目录调 /purge」都会走到这里，
    只删根行会把子节点变成父级指向空气的孤儿（列表看不到、配额照算、blob 不释放）。
    """
    ids = subtree_ids(db, user.id, node.id, include_deleted=True)
    record_dav_tombstones(db, user.id, node, ids)
    blobs = db.scalars(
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
    db.execute(Node.__table__.delete().where(Node.id.in_(ids)))
    # 同一份内容在子树里出现多次就要减多次，去重减会让 ref_count 越滚越高（blob 永远删不掉）
    for sha, times in Counter(sha for sha in blobs if sha).items():
        release_blob(db, sha, times)
    for sha, times in Counter(version_shas).items():
        release_blob(db, sha, times)
    return len(ids)


def record_dav_tombstones(
    db: Session, user_id: int, root: Node, ids: list[int], limit: int = 5000
) -> int:
    """彻底删除前把子树里每个节点的相对路径写入 dav_tombstones。

    sync-collection 只靠 Node.updated_at 无法感知行已经物理删除；墓碑让增量同步
    仍能返回 404 通知客户端删除。只记录仍存在于库里的行，最多 limit 条。
    """
    if not ids:
        return 0
    rows = db.execute(
        select(Node.id, Node.parent_id, Node.name, Node.type).where(
            Node.id.in_(ids), Node.user_id == user_id
        )
    ).all()
    if not rows:
        return 0
    by_id = {int(r[0]): (r[1], str(r[2]), str(r[3])) for r in rows}
    base: list[str] = []
    seen: set[int] = set()
    cur = root.parent_id
    while cur is not None and cur not in seen and len(base) <= MAX_DEPTH:
        seen.add(int(cur))
        anc = db.execute(
            select(Node.parent_id, Node.name).where(Node.id == cur, Node.user_id == user_id)
        ).first()
        if anc is None:
            break
        base.append(str(anc[1]))
        cur = anc[0]
    base.reverse()

    memo: dict[int, list[str]] = {}

    def path_of(nid: int) -> list[str]:
        if nid in memo:
            return memo[nid]
        item = by_id.get(nid)
        if item is None:
            return []
        parent_id, name, _kind = item
        if parent_id is not None and int(parent_id) in by_id:
            segs = [*path_of(int(parent_id)), name]
        elif parent_id is not None:
            segs = [*base, name] if base else [name]
        else:
            segs = [name]
        memo[nid] = segs
        return segs

    now = utcnow()
    added = 0
    for nid in ids[: max(1, int(limit))]:
        item = by_id.get(int(nid))
        if item is None:
            continue
        segs = path_of(int(nid))
        if not segs or len(segs) > MAX_DEPTH + 1:
            continue
        db.add(
            DavTombstone(
                user_id=user_id,
                path="/".join(segs)[:1024],
                is_dir=item[2] == "folder",
                deleted_at=now,
            )
        )
        added += 1
    # 只保留最近 90 天，避免墓碑表无限增长
    db.execute(
        delete(DavTombstone).where(
            DavTombstone.user_id == user_id,
            DavTombstone.deleted_at < now - timedelta(days=90),
        )
    )
    return added


VERSION_LIMIT = 20


def add_version(
    db: Session,
    user_id: int,
    node: Node,
    sha256: str,
    size: int,
    mime: str | None,
    name: str,
) -> NodeVersion | None:
    """给文件节点补一条历史版本（旧内容已由节点引用计数持有，这里不重复 retain）。

    超过 VERSION_LIMIT 时淘汰最旧版本，并释放它们持有的 blob 引用。
    """
    if not sha256:
        return None
    version = NodeVersion(
        node_id=node.id,
        user_id=int(user_id),
        sha256=sha256,
        size=int(size or 0),
        mime=mime,
        name=(name or node.name or "")[:255],
        created_at=utcnow(),
    )
    db.add(version)
    db.flush()
    stale = db.scalars(
        select(NodeVersion)
        .where(NodeVersion.node_id == node.id)
        .order_by(NodeVersion.id.desc())
        .offset(VERSION_LIMIT)
    ).all()
    if stale:
        stale_ids = [v.id for v in stale]
        stale_shas = [v.sha256 for v in stale]
        db.execute(delete(NodeVersion).where(NodeVersion.id.in_(stale_ids)))
        db.flush()
        for sha, times in Counter(stale_shas).items():
            if sha:
                release_blob(db, sha, times)
    return version


DIFF_MAX_BYTES = 300_000


def version_diff(
    db: Session,
    node: Node,
    from_ref: str | None = "current",
    to_ref: str | None = "current",
) -> dict:
    """两个版本（或历史版本与当前内容）的文本 unified diff，供协作审阅。

    ``from_ref`` / ``to_ref`` 接受 ``current`` 或 ``node_versions.id``；
    超过 DIFF_MAX_BYTES 或包含 NUL 字节的二进制直接拒绝/标记 truncated。
    """
    if node.type != "file":
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "只有文件支持版本 diff")

    def load(ref: str | None) -> tuple[list[str], str, str, bool]:
        raw_ref = (ref or "current").strip().lower()
        if raw_ref in ("", "current", "now"):
            sha = node.blob_sha256 or ""
            label = "current"
        else:
            try:
                vid = int(raw_ref)
            except (TypeError, ValueError):
                raise HTTPException(status.HTTP_404_NOT_FOUND, "历史版本不存在") from None
            ver = db.get(NodeVersion, vid)
            if ver is None or ver.node_id != node.id or ver.user_id != node.user_id:
                raise HTTPException(status.HTTP_404_NOT_FOUND, "历史版本不存在")
            sha = ver.sha256
            label = f"v{ver.id}"
        if not sha:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "版本内容缺失")
        path = blob_path(sha)
        if not path.is_file():
            raise HTTPException(status.HTTP_404_NOT_FOUND, "版本内容缺失")
        with path.open("rb") as fh:
            raw = fh.read(DIFF_MAX_BYTES + 1)
        truncated = len(raw) > DIFF_MAX_BYTES
        raw = raw[:DIFF_MAX_BYTES]
        if b"\x00" in raw[:4096]:
            raise HTTPException(status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, "二进制文件不支持文本 diff")
        text = raw.decode("utf-8", errors="replace")
        return text.splitlines(), label, sha, truncated

    a_lines, a_label, a_sha, a_trunc = load(from_ref)
    b_lines, b_label, b_sha, b_trunc = load(to_ref)
    diff_lines = list(
        difflib.unified_diff(
            a_lines, b_lines, fromfile=a_label, tofile=b_label, lineterm=""
        )
    )
    max_lines = 5000
    truncated = a_trunc or b_trunc or len(diff_lines) > max_lines
    shown = diff_lines[:max_lines]
    added = sum(1 for line in shown if line.startswith("+") and not line.startswith("+++"))
    removed = sum(1 for line in shown if line.startswith("-") and not line.startswith("---"))
    return {
        "from": a_label,
        "to": b_label,
        "fromSha256": a_sha,
        "toSha256": b_sha,
        "unified": "\n".join(shown),
        "added": added,
        "removed": removed,
        "truncated": truncated,
        "changed": a_sha != b_sha,
    }


def restore_version(db: Session, user: User, node: Node, version: NodeVersion) -> Node:
    """把节点内容恢复为某个历史版本（当前内容先保留成新版本，不清空历史）。"""
    if node.type != "file" or version.node_id != node.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "历史版本不存在")
    if node.blob_sha256 == version.sha256:
        node.size = int(version.size or node.size or 0)
        node.mime = version.mime or node.mime
        node.updated_at = utcnow()
        return node
    if node.blob_sha256:
        add_version(
            db,
            user.id,
            node,
            node.blob_sha256,
            int(node.size or 0),
            node.mime,
            node.name,
        )
    retain_blob(db, version.sha256, int(version.size or 0))
    node.blob_sha256 = version.sha256
    node.size = int(version.size or 0)
    node.mime = version.mime
    node.updated_at = utcnow()
    return node


def release_blob(db: Session, sha256: str, count: int = 1) -> None:
    """递减引用，归零时连记录带磁盘一起删掉。

    ``ref_count`` 只是记账，``nodes`` 表才是事实。历史数据、并发、早先按 sha 去重的
    释放都可能让计数提前归零，而 ``blobs.sha256`` 被 ``nodes.blob_sha256`` 外键引用
    （RESTRICT，没有级联），这时直接 DELETE 会抛 IntegrityError，把整个「清空回收站」
    事务打回 500。所以归零后再跟节点表核对一次：只要还有引用就把计数兜回 1，
    宁可留个 blob 等孤儿清理，也不能让用户点一次清空就炸。
    """
    blob = db.get(Blob, sha256)
    if not blob:
        return
    blob.ref_count = max(0, blob.ref_count - max(1, int(count)))
    if blob.ref_count > 0:
        return
    # session 是 autoflush=False：调用方（换文件内容等）可能刚把 node.blob_sha256 改成新值
    # 还没落库，不 flush 会把旧引用误判成"仍在使用"
    db.flush()
    if db.scalar(select(Node.id).where(Node.blob_sha256 == sha256).limit(1)) is not None:
        blob.ref_count = 1
        return
    # 申诉附件也算一份引用：删附件时可能刚好只剩它一个引用
    if (
        db.scalar(
            select(AppealAttachment.id).where(AppealAttachment.sha256 == sha256).limit(1)
        )
        is not None
    ):
        blob.ref_count = 1
        return
    # 历史版本同样引用这个 blob
    if (
        db.scalar(
            select(NodeVersion.id).where(NodeVersion.sha256 == sha256).limit(1)
        )
        is not None
    ):
        blob.ref_count = 1
        return
    # 举报审核拉黑的文件要留作后台预览 / 复核证据（与 cleanup_service 的保留口径一致）
    if (
        db.scalar(
            select(BlockedBlob.sha256).where(BlockedBlob.sha256 == sha256).limit(1)
        )
        is not None
    ):
        blob.ref_count = 1
        return
    db.delete(blob)
    # 磁盘文件等事务提交后再删：后面任何异常回滚都能保住 blob 文件
    defer_delete_blob(db, sha256)


def retain_blob(db: Session, sha256: str, size: int) -> Blob:
    blob = db.get(Blob, sha256)
    if blob is None:
        blob = Blob(sha256=sha256, size=size, ref_count=1)
        db.add(blob)
        return blob
    blob.ref_count += 1
    return blob


def create_file(
    db: Session,
    user: User,
    parent_id: int | None,
    name: str,
    sha256: str,
    size: int,
    mime: str | None,
    *,
    quick: bool = False,
) -> Node:
    require_parent(db, user.id, parent_id)
    retain_blob(db, sha256, size)
    node = Node(
        user_id=user.id,
        parent_id=parent_id,
        type="file",
        name=unique_name(db, user.id, parent_id, name),
        blob_sha256=sha256,
        size=size,
        mime=mime,
        quick_owned=quick,
    )
    db.add(node)
    db.flush()
    return node


def recalc_usage(db: Session, user: User) -> int:
    """按 node 表重算已用空间（含回收站），避免增量记账漂移。

    MySQL 默认 REPEATABLE READ：同事务前面普通 SELECT 已经建立旧快照，直接 SUM
    看不到别的请求刚提交的节点，算完写回会把别人的用量覆盖掉。MySQL 下一律用
    FOR UPDATE 当前读，并先 flush 本事务里刚做的节点改动。
    """
    db.flush()
    stmt = select(Node.size).where(
        Node.user_id == user.id,
        Node.type == "file",
        # 快传文件不占用户配额（过期由后台清理）
        Node.quick_owned.is_(False),
    )
    if db.get_bind().dialect.name == "mysql":
        stmt = stmt.with_for_update()
    total = sum(int(size or 0) for size in db.scalars(stmt).all())
    user.used_bytes = int(total)
    return user.used_bytes


# --------------------------------------------------------------------------- #
# 回收站
# --------------------------------------------------------------------------- #
def trash_list(db: Session, user_id: int, limit: int = 500, *, is_admin: bool = False) -> list[dict]:
    """只展示回收站里的“顶层”条目：父节点没被删的那些。"""
    rows = db.scalars(
        select(Node)
        .where(Node.user_id == user_id, Node.deleted_at.is_not(None))
        .order_by(Node.deleted_at.desc())
        .limit(limit)
    ).all()
    deleted_ids = {n.id for n in rows}
    items = []
    for node in rows:
        if node.parent_id is not None and node.parent_id in deleted_ids:
            continue
        payload = node_payload(node, is_admin=is_admin)
        payload["deletedAt"] = node.deleted_at.isoformat() + "Z" if node.deleted_at else None
        payload["originalParentId"] = node.restore_parent_id
        items.append(payload)
    return items


def purge_expired(db: Session, days: int) -> int:
    """清理超过保留期的回收站条目。

    物理删除后必须按 node 表重算一次 used_bytes：这里不走用户手动删除的路径，
    少了这一步，超期清理掉的几百 MB 会一直算在配额里（文件没了却传不进新文件）。
    """
    if days <= 0:
        return 0
    from datetime import timedelta

    cutoff = utcnow() - timedelta(days=days)
    rows = db.scalars(
        select(Node).where(Node.deleted_at.is_not(None), Node.deleted_at < cutoff).limit(500)
    ).all()
    parent_ids = {n.parent_id for n in rows if n.parent_id}
    user_ids = {n.user_id for n in rows if n.user_id}
    parents = (
        {p.id: p for p in db.scalars(select(Node).where(Node.id.in_(parent_ids))).all()}
        if parent_ids
        else {}
    )
    users = (
        {u.id: u for u in db.scalars(select(User).where(User.id.in_(user_ids))).all()}
        if user_ids
        else {}
    )
    removed = 0
    touched: set[int] = set()
    for node in rows:
        # 父节点也在回收站里的交给父的 purge 递归带走，否则同一个文件被数两遍
        parent = parents.get(node.parent_id) if node.parent_id else None
        if parent is not None and parent.deleted_at:
            continue
        user = users.get(node.user_id)
        if not user:
            continue
        removed += purge_node(db, user, node)
        touched.add(user.id)
    for user_id in touched:
        owner = users.get(user_id)
        if owner is not None:
            recalc_usage(db, owner)
    return removed


def blob_ready(sha256: str, size: int) -> bool:
    return blob_exists(sha256, size)
