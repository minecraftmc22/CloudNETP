"""封禁申诉附件：选文件时的哈希预检、流式上传、绑定与回收。

为什么和网盘共用同一份 blob：
- 「上传时先对比云盘有没有同哈希」是需求的一部分：命中且不在黑名单 → 直接引用，
  不重复占盘（秒传）；命中但在黑名单 → 直接拒绝，一个字节都不收。
- 引用计数复用 ``node_service.retain_blob`` / ``release_blob``；附件也算一份引用，
  孤儿清理和 ``release_blob`` 都要把附件算进去，否则可能把还在用的文件删掉。

三类（image / video / file）各有开关与单文件上限，管理员在「系统设置 → 功能 → 申诉」
里改。附件先以「暂存」状态挂在账号名下（``appeal_id`` 为空），提交申诉时绑定；
暂存超过 ``STAGED_TTL_HOURS`` 由清理任务连引用一起回收。
"""

from __future__ import annotations

import os
import re
from datetime import timedelta

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import node_service as ns
from . import share_service, storage
from .models import AppealAttachment, BanAppeal, User, utcnow
from .settings_store import get_flag, get_value

KINDS = ("image", "video", "file")
KIND_LABEL = {"image": "图片", "video": "视频", "file": "文件"}
# 单条申诉最多几个附件；也是每账号暂存的上限，防止被 ban 账号把盘当网盘用
MAX_PER_APPEAL = 5
STAGED_TTL_HOURS = 24
# 申诉处理完后再留这么多天供复核，之后连 blob 引用一起回收
HANDLED_TTL_DAYS = 30
NAME_MAX = 200
MB = 1024 * 1024

# 没配置时的大小上限（MB），与 settings_store.DEFAULTS 保持一致
DEFAULT_MB = {"image": 10, "video": 100, "file": 50}

_SHA_RE = re.compile(r"[0-9a-f]{64}")

# 只有明确认得的扩展名才按图片/视频内联展示；其余一律按文件下载，
# 免得把 .html 之类当图片下发后在同源执行脚本
_IMAGE_MIME = {
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "png": "image/png",
    "gif": "image/gif",
    "webp": "image/webp",
    "bmp": "image/bmp",
    "avif": "image/avif",
    "heic": "image/heic",
    "heif": "image/heif",
    "svg": "image/svg+xml",
}
_VIDEO_MIME = {
    "mp4": "video/mp4",
    "m4v": "video/mp4",
    "webm": "video/webm",
    "mov": "video/quicktime",
    "ogv": "video/ogg",
    "ogg": "video/ogg",
    "mkv": "video/x-matroska",
}


def _ext(name: str) -> str:
    base = (name or "").replace("\\", "/").rsplit("/", 1)[-1]
    return base.rsplit(".", 1)[-1].lower() if "." in base else ""


def limits(db: Session) -> dict[str, dict]:
    """三类附件的开关与单文件上限（字节）；前端与校验共用。"""
    result: dict[str, dict] = {}
    for kind in KINDS:
        try:
            max_mb = int((get_value(db, f"appeal_attach_{kind}_mb") or "").strip())
        except (TypeError, ValueError):
            max_mb = DEFAULT_MB[kind]
        max_mb = max(1, min(1024, max_mb or DEFAULT_MB[kind]))
        result[kind] = {
            "enabled": get_flag(db, f"appeal_attach_{kind}"),
            "maxMb": max_mb,
            "maxBytes": max_mb * MB,
        }
    return result


def public_config(db: Session) -> dict:
    """申诉页用的配置：哪些类型能传、各自多大、最多几个。"""
    cfg = limits(db)
    return {
        "kinds": cfg,
        "maxCount": MAX_PER_APPEAL,
        "anyEnabled": any(item["enabled"] for item in cfg.values()),
    }


def _clean_name(raw: str) -> str:
    """只留文件名本身：挡掉路径分隔符和控制字符（审核页会直接显示）。"""
    name = str(raw or "").replace("\\", "/").rsplit("/", 1)[-1].strip()
    name = "".join(ch for ch in name if ch >= " " and ch != "\x7f")
    return name[:NAME_MAX] or "附件"


def _valid_sha(raw: str) -> str:
    digest = str(raw or "").strip().lower()
    if not _SHA_RE.fullmatch(digest):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "文件哈希格式不正确")
    return digest


def validate(db: Session, kind: str, name: str, size: int) -> tuple[str, dict]:
    """公开的类型/名称/大小校验：上传路由要先拿到上限才能边收边挡。"""
    return _validate(db, kind, name, size)


def parse_sha(raw: str) -> str:
    return _valid_sha(raw)


def _validate(db: Session, kind: str, name: str, size: int) -> tuple[str, dict]:
    info = limits(db).get(kind)
    if info is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "未知的附件类型")
    if not info["enabled"]:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, f"管理员没有开启{KIND_LABEL[kind]}附件"
        )
    if not isinstance(size, int) or size <= 0:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "空文件不能作为附件")
    if size > info["maxBytes"]:
        raise HTTPException(
            status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            f"{KIND_LABEL[kind]}不能超过 {info['maxMb']} MB",
        )
    return _clean_name(name), info


def _staged(db: Session, user_id: int) -> list[AppealAttachment]:
    return list(
        db.scalars(
            select(AppealAttachment)
            .where(
                AppealAttachment.user_id == user_id,
                AppealAttachment.appeal_id.is_(None),
            )
            .order_by(AppealAttachment.id.asc())
        ).all()
    )


def _ensure_slot(db: Session, user_id: int) -> list[AppealAttachment]:
    stag = _staged(db, user_id)
    if len(stag) >= MAX_PER_APPEAL:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"最多只能添加 {MAX_PER_APPEAL} 个附件，请先删掉不用的",
        )
    return stag


def _create(db: Session, user: User, kind: str, name: str, size: int, sha256: str) -> AppealAttachment:
    # 附件也算一份 blob 引用：孤儿清理与 release_blob 都以引用计数 + 实际引用为准
    ns.retain_blob(db, sha256, size)
    row = AppealAttachment(
        user_id=user.id,
        appeal_id=None,
        sha256=sha256,
        name=name,
        size=size,
        kind=kind,
        created_at=utcnow(),
    )
    db.add(row)
    db.flush()
    return row


def prepare(
    db: Session, user: User, kind: str, name: str, size: int, sha256: str
) -> dict:
    """选文件后的第一步：校验类型/大小 → 黑名单 → 网盘是否已有同哈希。

    返回 ``{"attachment": ...}``（已有同内容，直接引用，不再收字节）或
    ``{"upload": True}``（需要客户端接着把内容传上来）。被封禁的哈希在这里就
    403，哨兵在收字节之前挡住。
    """
    clean, _info = _validate(db, kind, name, size)
    digest = _valid_sha(sha256)
    if share_service.is_blocked(db, digest):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, "该文件已被举报封禁，不能作为申诉附件"
        )
    staged = _ensure_slot(db, user.id)
    # 同一个文件选两次：直接返回已暂存的那条，不占名额也不重复落行
    for row in staged:
        if row.sha256 == digest and row.size == size:
            return {"attachment": attachment_dict(row), "duplicated": True}
    if storage.blob_exists(digest, size):
        row = _create(db, user, kind, clean, size, digest)
        db.commit()
        db.refresh(row)
        return {"attachment": attachment_dict(row), "instant": True}
    return {"upload": True}


def finish_upload(
    db: Session,
    user: User,
    kind: str,
    name: str,
    size: int,
    sha256: str,
    tmp_path,
) -> dict:
    """内容已经收完：核对哈希 → 黑名单 → 落盘（已有则丢弃临时文件）→ 暂存行。"""
    clean, _info = _validate(db, kind, name, size)
    digest = _valid_sha(sha256)
    real = storage.hash_file(tmp_path)
    if real != digest:
        raise HTTPException(
            status.HTTP_409_CONFLICT, "文件校验失败：内容与声明的哈希不一致，请重新选择"
        )
    if share_service.is_blocked(db, real):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, "该文件已被举报封禁，不能作为申诉附件"
        )
    _ensure_slot(db, user.id)
    # commit_tmp 在同内容 blob 已存在时只丢弃临时文件，不会覆盖别人的文件
    storage.commit_tmp(tmp_path, real)
    row = _create(db, user, kind, clean, size, real)
    db.commit()
    db.refresh(row)
    return {"attachment": attachment_dict(row)}


def bind(db: Session, user: User, appeal_id: int, ids: list[int]) -> list[dict]:
    """提交申诉时把暂存附件绑到这条申诉上；类型被关掉或改了上限就拒绝。

    调用方负责 commit；这里只改行，方便和申诉本身放在同一个事务里。
    """
    wanted = []
    for value in ids or []:
        try:
            number = int(value)
        except (TypeError, ValueError):
            continue
        if number > 0 and number not in wanted:
            wanted.append(number)
    if not wanted:
        return []
    if len(wanted) > MAX_PER_APPEAL:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, f"最多只能提交 {MAX_PER_APPEAL} 个附件"
        )
    rows = list(
        db.scalars(
            select(AppealAttachment)
            .where(
                AppealAttachment.user_id == user.id,
                AppealAttachment.appeal_id.is_(None),
                AppealAttachment.id.in_(wanted),
            )
            .order_by(AppealAttachment.id.asc())
        ).all()
    )
    found = {row.id: row for row in rows}
    missing = [str(item) for item in wanted if item not in found]
    if missing:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "部分附件已失效，请重新选择")
    cfg = limits(db)
    for row in rows:
        info = cfg[row.kind]
        if not info["enabled"]:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                f"管理员已关闭{KIND_LABEL[row.kind]}附件，请先移除再提交",
            )
        if row.size > info["maxBytes"]:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                f"附件「{row.name}」超过了当前的 {KIND_LABEL[row.kind]}大小上限",
            )
        row.appeal_id = appeal_id
    return [attachment_dict(row) for row in rows]


def attachment_dict(row: AppealAttachment) -> dict:
    return {
        "id": row.id,
        "name": row.name,
        "size": int(row.size or 0),
        "kind": row.kind,
        "url": f"/api/appeal/attachment/{row.id}",
    }


def by_appeals(db: Session, appeal_ids: list[int]) -> dict[int, list[dict]]:
    """审核列表用：一次查出多条的附件，避免逐条查询。"""
    ids = [int(item) for item in appeal_ids if item]
    if not ids:
        return {}
    rows = db.scalars(
        select(AppealAttachment)
        .where(AppealAttachment.appeal_id.in_(ids))
        .order_by(AppealAttachment.id.asc())
    ).all()
    grouped: dict[int, list[dict]] = {}
    for row in rows:
        grouped.setdefault(int(row.appeal_id), []).append(attachment_dict(row))
    return grouped


def staged(db: Session, user_id: int) -> list[dict]:
    return [attachment_dict(row) for row in _staged(db, user_id)]


def _release(db: Session, row: AppealAttachment) -> None:
    """删附件并释放 blob 引用。

    顺序很重要：先删行并 flush，再 release_blob。反过来时 release_blob 的
    「归零兜底」会查到自己这行附件，把 ref_count 又加回 1 —— 附件没了，blob
    和磁盘文件却永远留着。
    """
    sha256 = row.sha256
    db.delete(row)
    db.flush()
    ns.release_blob(db, sha256)


def drop_staged(db: Session, user: User, attachment_id: int) -> None:
    """删掉一个还没提交的附件（连带释放 blob 引用）。"""
    row = db.get(AppealAttachment, int(attachment_id))
    if row is None or row.user_id != user.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "附件不存在")
    if row.appeal_id is not None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "已随申诉提交的附件不能删除")
    _release(db, row)
    db.commit()


def purge_expired(db: Session) -> int:
    """回收过期附件，由清理线程定时调用。

    - 没提交的暂存件：24 小时没动就收（被 ban 账号选了文件又不提交的）；
    - 已经处理过的申诉：保留 30 天供复核，之后回收，避免附件永久堆在盘上。
    """
    now = utcnow()
    staged = list(
        db.scalars(
            select(AppealAttachment).where(
                AppealAttachment.appeal_id.is_(None),
                AppealAttachment.created_at < now - timedelta(hours=STAGED_TTL_HOURS),
            )
        ).all()
    )
    handled = list(
        db.scalars(
            select(AppealAttachment)
            .join(BanAppeal, BanAppeal.id == AppealAttachment.appeal_id)
            .where(
                BanAppeal.status != "pending",
                BanAppeal.handled_at.is_not(None),
                BanAppeal.handled_at < now - timedelta(days=HANDLED_TTL_DAYS),
            )
        ).all()
    )
    for row in [*staged, *handled]:
        _release(db, row)
    if staged or handled:
        db.commit()
    return len(staged) + len(handled)


def serve_type(row: AppealAttachment) -> tuple[str, bool]:
    """下载时用的 (MIME, 是否内联)。按扩展名重算，不信任上传时的声明。"""
    ext = _ext(row.name)
    if row.kind == "image" and ext in _IMAGE_MIME:
        return _IMAGE_MIME[ext], True
    if row.kind == "video" and ext in _VIDEO_MIME:
        return _VIDEO_MIME[ext], True
    # 兜底：文件名 + 扩展名对不上（或 kind 被改过）就按二进制下载，绝不当 HTML 打开
    return "application/octet-stream", False