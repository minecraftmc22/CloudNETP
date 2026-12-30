"""分片上传：会话管理、秒传判定、断点续传、合并入库。

协议（前端 = 客户端）：
    POST /api/uploads/init            -> 会话 id + 分片大小 + 已上传分片（秒传时直接返回节点）
    PUT  /api/uploads/{sid}/{index}   -> 裸字节流写一个分片（可并发、可乱序、可重传）
    GET  /api/uploads/{sid}           -> 缺失分片清单（断点续传用）
    POST /api/uploads/{sid}/complete  -> 合并 + 全量校验 + 建节点
    DELETE /api/uploads/{sid}         -> 放弃

设计要点：
- 分片落盘与 DB 记录分离：落盘成功才算数，DB 只存索引与 sha256；
- 重传同一分片幂等（覆盖写 + 更新记录），网络重试不需要额外逻辑；
- 合并时边拼边算 sha256，和 init 声明的哈希比对，防止半截文件混进 blob；
- 会话按 (用户, 文件名, 大小, 父目录, sha256) 复用，刷新页面后自动接着传。
"""

from __future__ import annotations

import uuid
from datetime import timedelta

from fastapi import HTTPException, status
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from . import node_service as ns
from . import quota_service
from . import storage
from . import upload_reserve
from .config import settings
from .models import Node, UploadChunk, UploadSession, User, utcnow
from .settings_store import get_int

MIN_CHUNK = 256 * 1024          # 256 KiB
MAX_CHUNK = 32 * 1024 * 1024    # 32 MiB
MAX_CHUNKS = 20000
DEFAULT_CHUNKS = 4 * 1024 * 1024  # 4 MiB，前端可覆盖
MAX_ACTIVE_SESSIONS = 50         # 同一账号同时进行的上传会话上限


# --------------------------------------------------------------------------- #
# 工具
# --------------------------------------------------------------------------- #
def chunk_size_for(size: int, requested: int | None) -> int:
    size_basis = requested or settings.chunk_size_bytes or DEFAULT_CHUNKS
    chunk = max(MIN_CHUNK, min(MAX_CHUNK, int(size_basis)))
    # 分片数过多时自动放大分片
    while size > 0 and (size + chunk - 1) // chunk > MAX_CHUNKS and chunk < MAX_CHUNK:
        chunk = min(MAX_CHUNK, chunk * 2)
    return chunk


def expected_chunk_size(session: UploadSession, index: int) -> int:
    if index < session.total_chunks - 1:
        return session.chunk_size
    tail = session.size - session.chunk_size * (session.total_chunks - 1)
    return tail if tail > 0 else session.chunk_size


def get_session(db: Session, user_id: int, session_id: str, *, allow_done: bool = False) -> UploadSession:
    row = db.get(UploadSession, session_id)
    if not row or row.user_id != user_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "上传会话不存在，可能已过期")
    if row.status == "aborted":
        raise HTTPException(status.HTTP_409_CONFLICT, "该上传已被取消，请重新发起")
    if row.status == "completed" and not allow_done:
        raise HTTPException(status.HTTP_409_CONFLICT, "该上传已完成")
    return row


def uploaded_indexes(db: Session, session: UploadSession) -> list[int]:
    """以磁盘为准：DB 有记录但文件不见了的分片重新算缺失。"""
    rows = db.execute(
        select(UploadChunk.chunk_index, UploadChunk.size).where(UploadChunk.session_id == session.id)
    ).all()
    result: list[int] = []
    stale: list[int] = []
    for index, size in rows:
        if storage.has_chunk(session.id, int(index), int(size)):
            result.append(int(index))
        else:
            stale.append(int(index))
    if stale:
        db.execute(
            delete(UploadChunk).where(
                UploadChunk.session_id == session.id, UploadChunk.chunk_index.in_(stale)
            )
        )
    return sorted(result)


def session_payload(db: Session, session: UploadSession, *, instant: bool = False, node: Node | None = None) -> dict:
    uploaded = uploaded_indexes(db, session)
    uploaded_set = set(uploaded)
    missing = [i for i in range(session.total_chunks) if i not in uploaded_set]
    payload = {
        "sessionId": session.id,
        "chunkSize": session.chunk_size,
        "totalChunks": session.total_chunks,
        "size": session.size,
        "uploaded": uploaded,
        "missing": missing,
        "uploadedBytes": session.chunk_size * len(uploaded),
        "instant": instant,
    }
    if node is not None:
        payload["node"] = ns.node_payload(node)
    return payload


# --------------------------------------------------------------------------- #
# init
# --------------------------------------------------------------------------- #
def quick_bytes(db: Session, user_id: int) -> int:
    """账号当前占用的快传暂存字节数（不含已删除的）。"""
    return int(
        db.scalar(
            select(func.coalesce(func.sum(Node.size), 0)).where(
                Node.user_id == user_id,
                Node.quick_owned.is_(True),
                Node.deleted_at.is_(None),
            )
        )
        or 0
    )


def pending_bytes(
    db: Session, user_id: int, *, quick: bool, exclude: str | None = None
) -> int:
    """未完成上传会话预占的字节数。

    配额只看 ``used_bytes`` 时，可以同时 init 多个会话、每个都在配额内，
    合起来却写到几倍配额；分片落盘后再被 complete 的配额检查 413，分片还留在
    盘上（GC 只在启动时跑）。所以 init 就要把「还没入库、但已经承诺会写」的
    文件大小算进来，按账号配额做一道总账。
    """
    rows = db.scalars(
        select(UploadSession).where(
            UploadSession.user_id == user_id,
            UploadSession.status == "uploading",
            UploadSession.quick_owned.is_(bool(quick)),
        )
    ).all()
    total = 0
    for row in rows:
        if exclude and row.id == exclude:
            continue
        # 目录都没了（比如手工清理过）就不占额度，下次 init 会复用/新建
        try:
            if not storage.session_dir(row.id).is_dir():
                continue
        except ValueError:
            continue
        total += max(int(row.size or 0), 0)
    return total


def _discard_session(db: Session, session: UploadSession) -> None:
    """把会话作废并清掉分片：配额不足时不能留一堆半截文件在盘上。"""
    session.status = "aborted"
    session.updated_at = utcnow()
    db.execute(delete(UploadChunk).where(UploadChunk.session_id == session.id))
    try:
        storage.drop_session_dir(session.id)
    except ValueError:
        pass
    # 413 会沿异常路径返回，路由层的 commit 不会执行；这里自己提交，
    # 否则作废状态与分片 DELETE 会被整体回滚，只剩物理目录被删掉。
    db.commit()


def _check_quota(
    db: Session,
    user: User,
    *,
    size: int,
    quick: bool,
    exclude: str | None = None,
) -> None:
    """配额总账 = 已入库 + 未完成会话预占 + 本次要写的。

    MySQL REPEATABLE READ 下必须先丢掉请求开头建立的只读快照并锁住 users 行，
    否则两个并发 init 各自看到的预留 / 会话都是旧的，都会通过检查。
    """
    row = quota_service.lock_user_for_quota(db, user.id) or user
    pending = pending_bytes(db, row.id, quick=quick, exclude=exclude)
    if quick:
        # 快传文件不占网盘配额，但不能变成「无限暂存」：按账号配额再算一道总账，
        # 否则任何登录用户都能用 quick=true 把服务器磁盘写满。
        if quick_bytes(db, row.id) + pending + size > quota_service.limit_bytes(row):
            raise HTTPException(
                status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                "快传暂存空间已满，请先清理过期的取件码或稍后再试",
            )
        return
    # 直传没有会话，靠 upload_reservations 记「正在写入」的字节
    reserved = upload_reserve.reserved_bytes(db, row.id)
    if int(row.used_bytes or 0) + pending + reserved + size > quota_service.limit_bytes(row):
        raise HTTPException(
            status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, "存储空间不足，请清理回收站或联系管理员扩容"
        )


def init_upload(
    db: Session,
    user: User,
    *,
    name: str,
    size: int,
    parent_id: int | None,
    sha256: str | None,
    mime: str | None,
    chunk_size: int | None,
    quick: bool = False,
) -> dict:
    # 快传上传不落进任何目录，也不占用户配额
    if quick:
        parent_id = None
    ns.require_parent(db, user.id, parent_id)

    if size < 0:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "文件大小不合法")
    max_size = get_int(db, "max_file_size_bytes") or settings.max_file_size_bytes
    if size > max_size:
        raise HTTPException(
            status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            f"文件超过单文件上限（{max_size // 1024 // 1024} MB）",
        )

    digest = (sha256 or "").strip().lower() or None
    if digest is not None and len(digest) != 64:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "sha256 格式不正确")

    mime = (mime or "").strip()[:127] or None

    # 0) 断点续传：同一份内容 + 同一个目标目录的未完成会话直接复用
    existing = db.scalars(
        select(UploadSession)
        .where(
            UploadSession.user_id == user.id,
            UploadSession.status == "uploading",
            UploadSession.filename == name,
            UploadSession.size == size,
            UploadSession.target_node_id.is_(None)
            if parent_id is None
            else UploadSession.target_node_id == parent_id,
            UploadSession.sha256 == (digest or ""),
            UploadSession.quick_owned == bool(quick),
        )
        .order_by(UploadSession.updated_at.desc())
        .limit(1)
    ).first()
    reusable = existing is not None and storage.session_dir(existing.id).is_dir()

    instant = size == 0 or bool(digest and storage.blob_exists(digest, size))
    if instant:
        # 先做配额检查再作废旧会话：否则配额不足返回 413 时，已有续传会话已经被
        # _discard_session 提交为 aborted、分片也删了，用户白白丢进度
        _check_quota(db, user, size=size, quick=quick, exclude=existing.id if existing else None)
        # 内容已经落盘（空文件/秒传），还挂着的旧会话没有意义了：作废掉，
        # 否则它的预占额度会一直占着，和这次直接建节点重复算两遍。
        if existing is not None:
            _discard_session(db, existing)
        node = ns.create_file(
            db,
            user,
            parent_id,
            name,
            storage.ensure_empty_blob() if size == 0 else digest,
            0 if size == 0 else size,
            mime,
            quick=quick,
        )
        if not quick:
            ns.recalc_usage(db, user)
        return {
            "instant": True,
            "node": ns.node_payload(node),
            "sessionId": None,
            "uploadedBytes": 0 if size == 0 else size,
        }

    # 可复用会话在 init 时就已经占过额度了，不必重复预留
    if reusable and existing is not None:
        existing.updated_at = utcnow()
        return session_payload(db, existing)

    _check_quota(db, user, size=size, quick=quick, exclude=existing.id if existing else None)
    # 同时进行的上传会话太多，光是分片目录的元数据就能把配额撑爆
    active = int(
        db.scalar(
            select(func.count())
            .select_from(UploadSession)
            .where(
                UploadSession.user_id == user.id,
                UploadSession.status == "uploading",
                UploadSession.quick_owned == bool(quick),
            )
        )
        or 0
    )
    if active >= MAX_ACTIVE_SESSIONS:
        raise HTTPException(
            status.HTTP_409_CONFLICT, "同时进行的上传太多了，请等其它文件传完或取消"
        )

    # 3) 新会话
    chunk = chunk_size_for(size, chunk_size)
    total = max(1, (size + chunk - 1) // chunk)
    session = UploadSession(
        id=uuid.uuid4().hex,
        user_id=user.id,
        filename=name,
        size=size,
        mime=mime,
        sha256=digest or "",
        target_node_id=parent_id,
        chunk_size=chunk,
        total_chunks=total,
        status="uploading",
        quick_owned=bool(quick),
    )
    db.add(session)
    db.flush()
    storage.session_dir(session.id).mkdir(parents=True, exist_ok=True)
    return session_payload(db, session)


# --------------------------------------------------------------------------- #
# 写分片
# --------------------------------------------------------------------------- #
def save_chunk(db: Session, user_id: int, session_id: str, index: int, data: bytes) -> dict:
    session = get_session(db, user_id, session_id)
    if index < 0 or index >= session.total_chunks:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, f"分片序号超出范围（0 ~ {session.total_chunks - 1}）"
        )
    want = expected_chunk_size(session, index)
    if len(data) != want:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            f"分片大小不符：第 {index + 1} 片应为 {want} 字节，收到 {len(data)} 字节",
        )

    sha = storage.write_chunk(session.id, index, data)

    row = db.get(UploadChunk, (session.id, index))
    if row is None:
        db.add(UploadChunk(session_id=session.id, chunk_index=index, size=len(data), sha256=sha))
    else:
        row.size = len(data)
        row.sha256 = sha
    session.updated_at = utcnow()
    # autoflush=False：不 flush 的话下面的 uploaded_indexes 看不到刚 add 的这条，
    # 首次上传分片返回的 uploadedCount 会少 1（调用方以为没传完）
    db.flush()
    uploaded = uploaded_indexes(db, session)
    return {
        "index": index,
        "received": len(data),
        "uploadedCount": len(uploaded),
        "totalChunks": session.total_chunks,
    }


# --------------------------------------------------------------------------- #
# 合并
# --------------------------------------------------------------------------- #
def complete_upload(
    db: Session,
    user: User,
    session_id: str,
    sha256: str | None = None,
    *,
    guard=None,
) -> dict:
    """合并分片并建节点。

    `guard(real_sha)` 是内容校验后的最后一道闸门（快传用它拦黑名单哈希）；
    抛异常即放弃合并，临时文件由 finally 清掉，不会留下半个 blob。
    """
    session = get_session(db, user_id=user.id, session_id=session_id)
    # MySQL 一致性读快照会让下面的配额检查读到旧用量，先刷新并锁住用户行。
    row = quota_service.lock_user_for_quota(db, user.id) or user
    # init 到 complete 之间可能又传了别的文件：落库前按当前用量再查一次。
    # 这时会话的分片已经全在盘上，配额不够就作废并清掉，不能留下没人收的分片。
    if session.quick_owned:
        if quick_bytes(db, row.id) + int(session.size or 0) > quota_service.limit_bytes(row):
            _discard_session(db, session)
            raise HTTPException(
                status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, "快传暂存空间已满，请先清理后再试"
            )
    elif int(row.used_bytes or 0) + upload_reserve.reserved_bytes(db, row.id) + int(
        session.size or 0
    ) > quota_service.limit_bytes(row):
        _discard_session(db, session)
        raise HTTPException(
            status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, "存储空间不足，请清理回收站或联系管理员扩容"
        )
    uploaded = set(uploaded_indexes(db, session))
    missing = [i for i in range(session.total_chunks) if i not in uploaded]
    if missing:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"还有 {len(missing)} 个分片没传完（第一个缺失：第 {missing[0] + 1} 片）",
        )

    tmp, real_sha, written = storage.assemble_chunks(session.id, session.total_chunks, session.size)
    try:
        declared = (sha256 or session.sha256 or "").strip().lower()
        if declared and declared != real_sha:
            raise HTTPException(
                status.HTTP_409_CONFLICT, "文件校验失败：内容与服务端合并结果不一致，请重新上传"
            )
        if guard is not None:
            guard(real_sha, written)
        # 先校验目标父目录再落 blob：父目录在分片上传期间被删时，commit_tmp 会把
        # 内容写进 storage/blobs 却没有 Blob 行（create_file 的 require_parent 抛 404
        # 后事务回滚），自动孤儿清理只扫 blobs 表，永远扫不到这个物理文件。
        ns.require_parent(db, user.id, session.target_node_id)
        dedup = storage.blob_exists(real_sha, written)
        storage.commit_tmp(tmp, real_sha)
    finally:
        tmp.unlink(missing_ok=True)

    node = ns.create_file(
        db,
        user,
        session.target_node_id,
        session.filename,
        real_sha,
        written,
        session.mime,
        quick=session.quick_owned,
    )
    if not session.quick_owned:
        ns.recalc_usage(db, user)

    session.status = "completed"
    session.sha256 = real_sha
    session.updated_at = utcnow()
    db.execute(delete(UploadChunk).where(UploadChunk.session_id == session.id))
    storage.drop_session_dir(session.id)
    return {"node": ns.node_payload(node), "sha256": real_sha, "size": written, "deduplicated": dedup}


def abort_upload(db: Session, user_id: int, session_id: str) -> dict:
    session = get_session(db, user_id=user_id, session_id=session_id, allow_done=True)
    if session.status == "completed":
        return {"aborted": False, "reason": "already_completed"}
    session.status = "aborted"
    session.updated_at = utcnow()
    db.execute(delete(UploadChunk).where(UploadChunk.session_id == session.id))
    storage.drop_session_dir(session.id)
    return {"aborted": True}


# --------------------------------------------------------------------------- #
# 维护
# --------------------------------------------------------------------------- #
def gc_stale_sessions(db: Session, ttl_hours: int | None = None) -> int:
    """清掉超时未动的会话与其分片目录（服务器重启时调用）。"""
    hours = ttl_hours if ttl_hours is not None else settings.UPLOAD_SESSION_TTL_HOURS
    if hours <= 0:
        return 0
    cutoff = utcnow() - timedelta(hours=hours)
    rows = db.scalars(
        select(UploadSession).where(
            UploadSession.status == "uploading", UploadSession.updated_at < cutoff
        )
    ).all()
    for session in rows:
        storage.drop_session_dir(session.id)
        db.execute(delete(UploadChunk).where(UploadChunk.session_id == session.id))
        session.status = "aborted"
    # 目录里可能还有早已删掉会话的残留分片
    if settings.chunk_dir.is_dir():
        known = {s.id for s in db.scalars(select(UploadSession)).all() if s.status == "uploading"}
        for child in settings.chunk_dir.iterdir():
            if child.is_dir() and child.name not in known:
                storage.drop_session_dir(child.name)
    return len(rows)
