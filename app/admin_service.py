"""管理后台服务层：统计、用户管理、审计查询、磁盘清理。

路由只做权限与参数校验，所有 SQL 集中在这里，方便后续加缓存或换分页方式。
"""

from __future__ import annotations

import time
from collections import Counter
from datetime import timedelta
from pathlib import Path

from sqlalchemy import and_, case, delete, func, or_, select
from sqlalchemy.orm import Session

from . import audit, db_failover, node_service as ns, quota_service, storage
from .config import settings
from .fuzzy import matches as fuzzy_matches
from .fuzzy import split_tokens as fuzzy_tokens
from .models import (
    AdminAccount,
    AiChatMessage,
    AiChatSession,
    AppealAttachment,
    AudioPref,
    AuditLog,
    BanAppeal,
    Blob,
    BlockedBlob,
    ChatBlock,
    ChatConversation,
    ChatMember,
    ChatMemberNote,
    ChatMessage,
    ChatReport,
    DavTombstone,
    Feedback,
    FolderCollaborator,
    Friendship,
    GroupFile,
    Node,
    NodePermission,
    NodeVersion,
    Notice,
    QuickPickupItem,
    QuickTransfer,
    Share,
    ShareReport,
    Sticker,
    UploadReservation,
    UploadSession,
    User,
    UserSetting,
    utcnow,
)
from .settings_store import all_values
from .user_service import iso

PAGE_SIZE_MAX = 100


def actor_names(db: Session, ids) -> dict[int, str]:
    """把管理员操作人 id 解析成可读用户名：优先管理员账号表，回退旧用户表。"""
    wanted = {int(i) for i in ids if i}
    if not wanted:
        return {}
    names: dict[int, str] = {}
    for aid, username in db.execute(
        select(AdminAccount.id, AdminAccount.username).where(AdminAccount.id.in_(wanted))
    ).all():
        names[int(aid)] = username
    rest = wanted - set(names)
    if rest:
        for uid, username in db.execute(
            select(User.id, User.username).where(User.id.in_(rest))
        ).all():
            names[int(uid)] = username
    return names


# --------------------------------------------------------------------------- #
# 概览
# --------------------------------------------------------------------------- #
def overview(db: Session) -> dict:
    # 顶上展示的全站配额要用最新有效值：先回收到期的限时奖励再统计
    quota_service.expire_due_grants(db)
    db.commit()
    now = utcnow()
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    week_ago = now - timedelta(days=7)

    # 一次往返拿齐用户维度指标：远程库每次往返都很贵，能合就合
    users_row = db.execute(
        select(
            func.count(User.id),
            func.coalesce(func.sum(case((User.banned.is_(True), 1), else_=0)), 0),
            func.coalesce(func.sum(case((User.last_login_at >= today, 1), else_=0)), 0),
            func.coalesce(func.sum(case((User.created_at >= week_ago, 1), else_=0)), 0),
            func.coalesce(func.sum(User.used_bytes), 0),
            func.coalesce(func.max(User.quota_bytes + User.bonus_quota_bytes), 0),
        )
    ).one()
    admin_total = int(
        db.scalar(
            select(func.count())
            .select_from(AdminAccount)
            .where(AdminAccount.disabled.is_(False))
        )
        or 0
    )

    nodes_row = db.execute(
        select(
            func.coalesce(func.sum(case((Node.type == "file", 1), else_=0)), 0),
            func.coalesce(func.sum(case((Node.type == "folder", 1), else_=0)), 0),
            func.coalesce(func.sum(case((Node.deleted_at.is_not(None), 1), else_=0)), 0),
            func.coalesce(
                func.sum(
                    case(
                        (
                            and_(Node.type == "file", Node.deleted_at.is_not(None)),
                            Node.size,
                        ),
                        else_=0,
                    )
                ),
                0,
            ),
        )
    ).one()

    shares_row = db.execute(
        select(
            func.count(Share.id),
            func.coalesce(func.sum(case((Share.revoked.is_(False), 1), else_=0)), 0),
        )
    ).one()

    blobs_row = db.execute(
        select(func.count(Blob.sha256), func.coalesce(func.sum(Blob.size), 0))
    ).one()

    top = db.execute(
        select(
            User.id,
            User.username,
            User.used_bytes,
            User.quota_bytes + User.bonus_quota_bytes,
        )
        .order_by(User.used_bytes.desc())
        .limit(5)
    ).all()

    recent = db.execute(
        select(AuditLog, User.username, AdminAccount.username)
        .outerjoin(User, User.id == AuditLog.user_id)
        .outerjoin(AdminAccount, AdminAccount.id == AuditLog.admin_id)
        .order_by(AuditLog.created_at.desc(), AuditLog.id.desc())
        .limit(8)
    ).all()

    disk_used, disk_total = storage.disk_usage()

    return {
        "users": {
            "total": int(users_row[0] or 0),
            "banned": int(users_row[1] or 0),
            "admins": admin_total,
            "activeToday": int(users_row[2] or 0),
            "newThisWeek": int(users_row[3] or 0),
            "usedBytes": int(users_row[4] or 0),
            "quotaBytes": int(users_row[5] or 0),
        },
        "nodes": {
            "files": int(nodes_row[0] or 0),
            "folders": int(nodes_row[1] or 0),
            "trashItems": int(nodes_row[2] or 0),
            "trashBytes": int(nodes_row[3] or 0),
        },
        "shares": {
            "total": int(shares_row[0] or 0),
            "active": int(shares_row[1] or 0),
        },
        "storage": {
            "blobs": int(blobs_row[0] or 0),
            "blobBytes": int(blobs_row[1] or 0),
            "diskUsed": disk_used,
            "diskTotal": disk_total,
            "path": str(settings.STORAGE_DIR),
        },
        "topUsers": [
            {
                "id": int(row[0]),
                "username": row[1],
                "usedBytes": int(row[2] or 0),
                "quotaBytes": int(row[3] or 0),
            }
            for row in top
        ],
        "recentLogs": [
            {
                "id": log.id,
                "action": log.action,
                "label": audit.describe(log.action)["label"],
                "tone": audit.describe(log.action)["tone"],
                "username": username or admin_username,
                "adminId": log.admin_id,
                "detail": log.detail,
                "ip": log.ip,
                "createdAt": iso(log.created_at),
            }
            for log, username, admin_username in recent
        ],
        "system": {
            "version": settings.VERSION,
            "appName": settings.APP_NAME,
            "database": "mysql" if settings.DATABASE_URL.startswith("mysql") else "sqlite",
            "dbMode": db_failover.mode_label(),
            "trashRetentionDays": _int_setting(db, "trash_retention_days"),
        },
    }


def _int_setting(db: Session, key: str) -> int:
    raw = all_values(db).get(key, "0")
    try:
        return int(raw)
    except (TypeError, ValueError):
        return 0


# --------------------------------------------------------------------------- #
# 用户
# --------------------------------------------------------------------------- #
def _clamp_page(page: int, page_size: int) -> tuple[int, int]:
    page = max(1, int(page or 1))
    page_size = min(max(1, int(page_size or 20)), PAGE_SIZE_MAX)
    return page, page_size


def list_users(
    db: Session, *, query: str = "", state: str = "all", page: int = 1, page_size: int = 20
) -> dict:
    # 列表里的 quotaBytes / bonusQuotaBytes 必须是回收过期奖励后的值
    quota_service.expire_due_grants(db)
    db.commit()
    page, page_size = _clamp_page(page, page_size)
    text = (query or "").strip()
    conds = []
    if text:
        # 模糊搜索：多个词分别命中登录名 / 昵称 / 邮箱，词越多越窄；
        # 纯数字再额外把用户 ID 精确命中一次（搜 12 应该能找到 12 号，而不是只有名字里带 12 的）
        words = fuzzy_tokens(text) or [text.lower()]
        name_conds = []
        for word in words:
            like = f"%{word}%"
            name_conds.append(
                or_(
                    func.lower(User.username).like(like),
                    func.lower(func.coalesce(User.display_name, "")).like(like),
                    func.lower(func.coalesce(User.email, "")).like(like),
                )
            )
        if text.isascii() and text.isdigit():
            conds.append(or_(User.id == int(text), *name_conds))
        else:
            conds.extend(name_conds)
    if state == "banned":
        conds.append(User.banned.is_(True))
    elif state == "admin":
        # 旧版管理员保留的普通用户身份：按管理员账号表的 legacy_user_id 反查
        conds.append(
            User.id.in_(
                select(AdminAccount.legacy_user_id).where(
                    AdminAccount.legacy_user_id.is_not(None)
                )
            )
        )
    elif state == "active":
        conds.append(User.banned.is_(False))

    total = int(db.scalar(select(func.count()).select_from(User).where(*conds)) or 0)
    rows = db.scalars(
        select(User)
        .where(*conds)
        .order_by(User.id.asc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    ).all()

    counts: dict[int, dict[str, int]] = {}
    shares: dict[int, int] = {}
    ids = [u.id for u in rows]
    if ids:
        for uid, files, trashed, live_bytes in db.execute(
            select(
                Node.user_id,
                func.coalesce(
                    func.sum(case((and_(Node.type == "file", Node.deleted_at.is_(None)), 1), else_=0)), 0
                ),
                func.coalesce(func.sum(case((Node.deleted_at.is_not(None), 1), else_=0)), 0),
                func.coalesce(
                    func.sum(
                        case(
                            (and_(Node.type == "file", Node.deleted_at.is_(None)), Node.size),
                            else_=0,
                        )
                    ),
                    0,
                ),
            )
            .where(Node.user_id.in_(ids))
            .group_by(Node.user_id)
        ).all():
            counts[int(uid)] = {
                "fileCount": int(files or 0),
                "trashCount": int(trashed or 0),
                "liveBytes": int(live_bytes or 0),
            }
        for uid, cnt in db.execute(
            select(Share.user_id, func.count())
            .where(Share.user_id.in_(ids), Share.revoked.is_(False))
            .group_by(Share.user_id)
        ).all():
            shares[int(uid)] = int(cnt)

    items = []
    for user in rows:
        stat = counts.get(user.id, {})
        items.append(
            {
                "id": user.id,
                "username": user.username,
                # 后台列表要展示真实头像与昵称：昵称可重复，username 仍是唯一标识
                "displayName": user.display_name or user.username,
                "avatarUrl": f"/api/admin/avatar/{user.avatar}" if user.avatar else None,
                "role": 0,
                "isSuper": False,
                "quotaBytes": quota_service.limit_bytes(user),
                "baseQuotaBytes": int(user.quota_bytes),
                "bonusQuotaBytes": int(getattr(user, "bonus_quota_bytes", 0) or 0),
                "usedBytes": int(user.used_bytes),
                "liveBytes": stat.get("liveBytes", 0),
                "fileCount": stat.get("fileCount", 0),
                "trashCount": stat.get("trashCount", 0),
                "shareCount": shares.get(user.id, 0),
                "banned": bool(user.banned),
                "banReason": user.ban_reason or "",
                "banUntil": iso(user.ban_until),
                "bannedAt": iso(user.banned_at),
                "avatarBanned": bool(user.avatar_banned),
                "nameBanned": bool(user.name_banned),
                "email": user.email or "",
                "emailVerified": bool(user.email_verified),
                "bio": user.bio or "",
                "createdAt": iso(user.created_at),
                "lastLoginAt": iso(user.last_login_at),
            }
        )
    return {"items": items, "total": total, "page": page, "pageSize": page_size}


def user_row(db: Session, user: User) -> dict:
    """单个用户的完整行数据（改配额后回传给前端，省一次列表请求）。"""
    quota_service.expire_due_grants(db, user.id)
    db.commit()
    user = db.get(User, user.id, populate_existing=True) or user
    files = int(
        db.scalar(
            select(func.count())
            .select_from(Node)
            .where(
                Node.user_id == user.id,
                Node.type == "file",
                Node.deleted_at.is_(None),
            )
        )
        or 0
    )
    trash = int(
        db.scalar(
            select(func.count())
            .select_from(Node)
            .where(Node.user_id == user.id, Node.deleted_at.is_not(None))
        )
        or 0
    )
    shares = int(
        db.scalar(
            select(func.count())
            .select_from(Share)
            .where(Share.user_id == user.id, Share.revoked.is_(False))
        )
        or 0
    )
    live_bytes = int(
        db.scalar(
            select(func.coalesce(func.sum(Node.size), 0)).where(
                Node.user_id == user.id,
                Node.type == "file",
                Node.deleted_at.is_(None),
            )
        )
        or 0
    )
    return {
        "id": user.id,
        "username": user.username,
        "displayName": user.display_name or user.username,
        "avatarUrl": f"/api/admin/avatar/{user.avatar}" if user.avatar else None,
        "role": 0,
        "isSuper": False,
        "quotaBytes": quota_service.limit_bytes(user),
        "baseQuotaBytes": int(user.quota_bytes),
        "bonusQuotaBytes": int(getattr(user, "bonus_quota_bytes", 0) or 0),
        "usedBytes": int(user.used_bytes),
        "liveBytes": live_bytes,
        "fileCount": files,
        "trashCount": trash,
        "shareCount": shares,
        "banned": bool(user.banned),
        "banReason": user.ban_reason or "",
        "banUntil": iso(user.ban_until),
        "bannedAt": iso(user.banned_at),
        "avatarBanned": bool(user.avatar_banned),
        "nameBanned": bool(user.name_banned),
        "email": user.email or "",
        "emailVerified": bool(user.email_verified),
        "bio": user.bio or "",
        "createdAt": iso(user.created_at),
        "lastLoginAt": iso(user.last_login_at),
    }


def settings_payload(db: Session) -> dict:
    values = all_values(db)

    def num(key: str) -> int:
        try:
            return int(values.get(key, "0"))
        except (TypeError, ValueError):
            return 0

    def flag(key: str) -> bool:
        return str(values.get(key, "0")).strip() in {"1", "true", "yes", "on"}

    return {
        "siteName": values.get("site_name", settings.APP_NAME),
        "siteAnnouncement": values.get("site_announcement", ""),
        "allowRegister": str(values.get("allow_register", "1")).strip() in {"1", "true", "yes", "on"},
        "webdavEnabled": str(values.get("webdav_enabled", "1")).strip() in {"1", "true", "yes", "on"},
        "defaultQuotaBytes": num("default_quota_bytes"),
        "maxFileSizeBytes": num("max_file_size_bytes"),
        "chunkSizeBytes": num("chunk_size_bytes"),
        "trashRetentionDays": num("trash_retention_days"),
        # 找回密码兜底联系方式
        "contactEmail": values.get("contact_email", ""),
        "contactQq": values.get("contact_qq", ""),
        "autoUpdateCheck": str(values.get("auto_update_check", "0")).strip()
        in {"1", "true", "yes", "on"},
        "autoUpdate": str(values.get("auto_update", "0")).strip()
        in {"1", "true", "yes", "on"},
        "autoUpdateIntervalHours": num("auto_update_interval_hours") or 6,
        "autoUpdateTime": values.get("auto_update_time", ""),
        "startupUpdateCheck": flag("startup_update_check"),
        # 快传：上限与过期后文件保留期
        "quickMaxDays": num("quick_max_days"),
        "quickMaxUses": num("quick_max_uses"),
        "quickRetentionDays": num("quick_retention_days"),
        # 取件码分享文案：生成后自动复制 + 模板本身
        "quickAutoCopy": flag("quick_auto_copy"),
        "quickCopyTemplate": values.get("quick_copy_template", ""),
        # SEO：收录开关与站点元信息
        "seoIndex": flag("seo_index"),
        "seoTitle": values.get("seo_title", ""),
        "seoDescription": values.get("seo_description", ""),
        "seoKeywords": values.get("seo_keywords", ""),
        "seoImage": values.get("seo_image", ""),
        "seoBaseUrl": values.get("seo_base_url", ""),
        # 聊天：表情包上限 / 单张大小 / 撤回时限（0 = 不限制）/ 群成员上限
        "stickerMaxPerUser": num("sticker_max_per_user") or 100,
        "stickerMaxMb": num("sticker_max_mb") or 2,
        "stickerGifMaxMb": num("sticker_gif_max_mb") or 6,
        "chatRecallMinutes": num("chat_recall_minutes"),
        "chatGroupMaxMembers": num("chat_group_max_members") or 200,
        # 每个群的群文件配额（GB）
        "groupFileQuotaGb": num("group_file_quota_gb") or 10,
        # 用户扩容申请：开关 / 单次最大 GB / 每日次数
        "quotaRequestEnabled": flag("quota_request_enabled"),
        "quotaRequestMaxGb": num("quota_request_max_gb") or 100,
        "quotaRequestPerDay": num("quota_request_per_day") or 3,
        # 封禁申诉：24 小时内最多提交几条
        "appealPerDay": num("appeal_per_day") or 3,
        # 申诉附件：三类开关与单文件大小上限（MB）
        "appealAttachImage": flag("appeal_attach_image"),
        "appealAttachVideo": flag("appeal_attach_video"),
        "appealAttachFile": flag("appeal_attach_file"),
        "appealAttachImageMb": num("appeal_attach_image_mb") or 10,
        "appealAttachVideoMb": num("appeal_attach_video_mb") or 100,
        "appealAttachFileMb": num("appeal_attach_file_mb") or 50,
        # 站点默认外观：对没自己选过壁纸 / 主题色 / 主题风格的用户生效
        "defaultWallpaper": values.get("default_wallpaper", "black") or "black",
        "defaultAccentColor": values.get("default_accent_color", "#c084fc") or "#c084fc",
        "defaultThemeStyle": values.get("default_theme_style", "classic") or "classic",
        # 站点默认字号缩放百分比（85–130，100 = 标准）
        "defaultFontScale": num("default_font_scale") or 100,
        "runtime": {
            "version": settings.VERSION,
            "database": "mysql" if settings.DATABASE_URL.startswith("mysql") else "sqlite",
            "dbMode": db_failover.mode_label(),
            "storagePath": str(settings.STORAGE_DIR),
        },
    }


def admin_count(db: Session) -> int:
    """可用管理员数量（含超管，来自独立 admin_accounts 表）。"""
    return int(
        db.scalar(
            select(func.count())
            .select_from(AdminAccount)
            .where(AdminAccount.disabled.is_(False))
        )
        or 0
    )


def super_count(db: Session, *, exclude_id: int | None = None) -> int:
    """可用超管数量；`exclude_id` 用来判断「取消这个人之后还有没有超管」。"""
    stmt = select(func.count()).select_from(AdminAccount).where(
        AdminAccount.is_super.is_(True), AdminAccount.disabled.is_(False)
    )
    if exclude_id is not None:
        stmt = stmt.where(AdminAccount.id != exclude_id)
    return int(db.scalar(stmt) or 0)


def _user_owned_ids(values) -> list[int]:
    """物化成 Python id 列表：MySQL 不允许 DELETE 的子查询引用同一张表（1093）。"""
    return [int(v) for v in values if v is not None]


def purge_user(db: Session, user: User) -> dict:
    """删除用户及其全部数据：节点、分享、上传会话、设置；blob 引用归零后自动清盘。

    这是后台删用户与自助注销共用的底层清理：除节点 / 分享外，还要把申诉附件
    （blob 引用）、个人表情文件、意见反馈、聊天举报、看板娘会话、快传等一并处理，
    否则只靠外键 CASCADE 会遗留 blob 引用和磁盘文件。磁盘删除全部延迟到事务
    commit 之后，调用方回滚不会误删任何文件。
    """
    uid = user.id
    avatar = user.avatar
    saved_avatar = user.ban_avatar_saved
    cover = user.profile_cover
    settings_row = db.scalar(select(UserSetting).where(UserSetting.user_id == uid))
    background = settings_row.background_image if settings_row is not None else None

    shas = [
        s
        for s in db.scalars(
            select(Node.blob_sha256).where(Node.user_id == uid, Node.blob_sha256.is_not(None))
        ).all()
        if s
    ]
    node_count = int(
        db.scalar(select(func.count()).select_from(Node).where(Node.user_id == uid)) or 0
    )
    share_count = int(
        db.scalar(select(func.count()).select_from(Share).where(Share.user_id == uid)) or 0
    )
    # 所有 id 列表都在删除前物化：MySQL 1093 不允许同表子查询 DELETE
    node_ids = _user_owned_ids(db.scalars(select(Node.id).where(Node.user_id == uid)).all())
    share_ids = _user_owned_ids(db.scalars(select(Share.id).where(Share.user_id == uid)).all())
    quick_ids = _user_owned_ids(
        db.scalars(
            select(QuickTransfer.id).where(
                or_(QuickTransfer.owner_id == uid, QuickTransfer.peer_id == uid)
            )
        ).all()
    )
    session_ids = _user_owned_ids(
        db.scalars(select(AiChatSession.id).where(AiChatSession.user_id == uid)).all()
    )
    feedback_count = int(
        db.scalar(select(func.count()).select_from(Feedback).where(Feedback.user_id == uid)) or 0
    )

    # 申诉附件：先删行并 flush、再 release_blob，否则归零兜底会查到自己这一行把
    # ref_count 加回 1（与 account_service / appeal_attach_service 同一套顺序）。
    attachment_shas = [
        str(sha)
        for sha in db.scalars(
            select(AppealAttachment.sha256).where(AppealAttachment.user_id == uid)
        ).all()
        if sha
    ]
    db.execute(delete(AppealAttachment).where(AppealAttachment.user_id == uid))
    db.flush()
    for sha, times in Counter(attachment_shas).items():
        ns.release_blob(db, sha, times)

    # 个人表情：文件在 storage/chat 下、不进 blob 表，CASCADE 只删行不删盘
    sticker_files = [
        str(name)
        for name in db.scalars(select(Sticker.file).where(Sticker.user_id == uid)).all()
        if name
    ]
    db.execute(delete(Sticker).where(Sticker.user_id == uid))

    # 举报记录先清：share_id / quick_id 都不是外键，留着会指向空气
    if share_ids:
        db.execute(delete(ShareReport).where(ShareReport.share_id.in_(share_ids)))
    if quick_ids:
        db.execute(delete(ShareReport).where(ShareReport.quick_id.in_(quick_ids)))
        db.execute(delete(QuickPickupItem).where(QuickPickupItem.quick_id.in_(quick_ids)))
        # 被删账号发起的「站内快传」如果对方还没接收，待接收暂存副本挂在对方名下
        # （quick_owned + pending_send_id），不随 Node.user_id == uid 的删除清理。
        # 删掉 QuickTransfer 后 cleanup_sends 找不到它、孤儿 GC 又跳过 pending_send_id
        # 非空的节点，文件与 blob 引用会永久残留；先按 qt 清掉这些副本。
        from . import quick_service as qs

        for qt in db.scalars(
            select(QuickTransfer).where(QuickTransfer.id.in_(quick_ids))
        ).all():
            if qt.kind == "send" and qt.owner_id == uid:
                qs._purge_staging(db, qt)
        db.execute(delete(QuickTransfer).where(QuickTransfer.id.in_(quick_ids)))
    # 看板娘：消息 → 会话；长期记忆存在 user_settings 里，跟着设置一起没
    if session_ids:
        db.execute(delete(AiChatMessage).where(AiChatMessage.session_id.in_(session_ids)))
    db.execute(delete(AiChatSession).where(AiChatSession.user_id == uid))
    # 每首歌的歌词偏好挂在节点上
    if node_ids:
        db.execute(delete(AudioPref).where(AudioPref.node_id.in_(node_ids)))
    # 反馈与申诉属于账号数据，一并删除
    db.execute(delete(Feedback).where(Feedback.user_id == uid))
    db.execute(delete(BanAppeal).where(BanAppeal.user_id == uid))

    # 聊天数据：被举报记录（reporter / target 任一涉及的 pending/已处理都留作审核记录）
    # 不因删号丢失；拉黑关系、群备注、成员身份显式删，私聊会话若只剩对方则照样保留。
    db.execute(
        delete(ChatBlock).where(or_(ChatBlock.blocker_id == uid, ChatBlock.blocked_id == uid))
    )
    db.execute(
        delete(ChatMemberNote).where(
            or_(ChatMemberNote.owner_id == uid, ChatMemberNote.target_id == uid)
        )
    )
    # 群文件：上传者被删不影响群文件本体（群共享副本），只把成员身份移除
    db.execute(delete(ChatMember).where(ChatMember.user_id == uid))
    # 已经删掉的群成员身份之外：群主被删要把群主顺位交给最早加入的成员，避免群
    # 永远没人能管理；成员全走光的群连会话 / 消息 / 群文件一起回收。
    owned_groups = db.scalars(
        select(ChatConversation).where(
            ChatConversation.kind == "group", ChatConversation.owner_id == uid
        )
    ).all()
    for conv in owned_groups:
        rest = [
            row
            for row in db.scalars(
                select(ChatMember)
                .where(ChatMember.conversation_id == conv.id)
                .order_by(ChatMember.joined_at, ChatMember.user_id)
            ).all()
        ]
        if rest:
            conv.owner_id = int(rest[0].user_id)
        else:
            conv_id = conv.id
            db.execute(delete(ChatMessage).where(ChatMessage.conversation_id == conv_id))
            db.execute(delete(ChatMemberNote).where(ChatMemberNote.conversation_id == conv_id))
            db.execute(delete(GroupFile).where(GroupFile.conversation_id == conv_id))
            db.delete(conv)
            storage.defer_unlink(db, settings.group_dir / str(int(conv_id)))

    # 分享先删：node_id 不是外键，留着会变成指向空气的记录
    db.execute(delete(Share).where(Share.user_id == uid))
    # 历史版本持有 blob 引用，必须在删节点前先取出来并释放
    version_shas = [
        str(sha)
        for sha in db.scalars(
            select(NodeVersion.sha256).where(NodeVersion.user_id == uid)
        ).all()
        if sha
    ]
    db.execute(delete(DavTombstone).where(DavTombstone.user_id == uid))
    db.execute(
        delete(FolderCollaborator).where(
            (FolderCollaborator.user_id == uid) | (FolderCollaborator.owner_id == uid)
        )
    )
    db.execute(
        delete(NodePermission).where(
            (NodePermission.user_id == uid) | (NodePermission.owner_id == uid)
        )
    )
    db.execute(delete(NodeVersion).where(NodeVersion.user_id == uid))
    db.execute(delete(Node).where(Node.user_id == uid))
    # 同一份内容可能出现在多个节点里：按出现次数递减，去重只减一次会让 ref_count 偏高、
    # blob 永远删不掉（purge_node 里用的是同一套 Counter 口径）
    for sha, times in Counter(shas).items():
        ns.release_blob(db, sha, times)
    for sha, times in Counter(version_shas).items():
        ns.release_blob(db, sha, times)
    db.execute(delete(UploadSession).where(UploadSession.user_id == uid))
    db.execute(delete(UploadReservation).where(UploadReservation.user_id == uid))
    db.execute(delete(UserSetting).where(UserSetting.user_id == uid))
    # 好友关系与消息：外键 CASCADE 大多能带走，SQLite 下显式删更稳
    db.execute(
        delete(Friendship).where(
            or_(Friendship.requester_id == uid, Friendship.addressee_id == uid)
        )
    )
    db.execute(delete(Notice).where(Notice.user_id == uid))
    db.delete(user)
    db.flush()

    # 磁盘清理延迟到事务提交后：回滚不会把还在用的表情 / 头像文件删掉。
    from . import chat_service, profile_service

    for name in dict.fromkeys(sticker_files):
        chat_service.drop_sticker_file(name, db, defer=True)
    profile_service.drop_avatar(avatar, db, defer=True)
    if saved_avatar and saved_avatar != avatar:
        profile_service.drop_avatar(saved_avatar, db, defer=True)
    profile_service.drop_cover(cover, db, defer=True)
    if background:
        profile_service.drop_background(background, db, defer=True)

    return {
        "nodes": node_count,
        "shares": share_count,
        "blobs": len(set(shas)),
        "chats": len(session_ids),
        "quick": len(quick_ids),
        "feedback": feedback_count,
    }


# --------------------------------------------------------------------------- #
# 审计日志
# --------------------------------------------------------------------------- #
def list_logs(
    db: Session,
    *,
    page: int = 1,
    page_size: int = 30,
    action: str = "",
    user_id: int | None = None,
    query: str = "",
) -> dict:
    page, page_size = _clamp_page(page, page_size)
    conds = []
    if action:
        conds.append(AuditLog.action == action)
    if user_id:
        conds.append(AuditLog.user_id == user_id)
    text = (query or "").strip()
    if text:
        # 模糊搜索：详情 / action 原始名 / 用户名各来一支，每个词都要命中一支；
        # 中文动作名（「拒绝快传」）在库里存的是 action 键，所以每个词还要把这支一起 OR 进来
        # —— 注意是「或」不是「且」，否则中文名永远不会命中
        words = fuzzy_tokens(text) or [text.lower()]
        raw_words = [part.strip().lower() for part in text.split() if part.strip()]
        # action 列里存的是 quick_send_reject 这种带下划线的键，
        # 而分词会先把下划线吃掉，所以这一支要比归一化后的名字
        action_norm = func.replace(func.lower(AuditLog.action), "_", "")
        for index, word in enumerate(words):
            raw = raw_words[index] if index < len(raw_words) else text.lower()
            like = f"%{raw}%"
            branch = or_(
                func.lower(func.coalesce(AuditLog.detail, "")).like(like),
                action_norm.like(f"%{word}%"),
                func.lower(func.coalesce(User.username, "")).like(like),
                func.lower(func.coalesce(AdminAccount.username, "")).like(like),
            )
            label_hits = [key for key, meta in audit.ACTIONS.items()
                          if fuzzy_matches(meta.get("label", ""), word)]
            if label_hits:
                branch = or_(branch, AuditLog.action.in_(label_hits))
            conds.append(branch)

    joined = (
        select(AuditLog.id)
        .outerjoin(User, User.id == AuditLog.user_id)
        .outerjoin(AdminAccount, AdminAccount.id == AuditLog.admin_id)
        .where(*conds)
    )
    total = int(db.scalar(select(func.count()).select_from(joined.subquery())) or 0)

    rows = db.execute(
        select(AuditLog, User.username, AdminAccount.username)
        .outerjoin(User, User.id == AuditLog.user_id)
        .outerjoin(AdminAccount, AdminAccount.id == AuditLog.admin_id)
        .where(*conds)
        .order_by(AuditLog.created_at.desc(), AuditLog.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    ).all()

    items = []
    for log, username, admin_username in rows:
        meta = audit.describe(log.action)
        items.append(
            {
                "id": log.id,
                "action": log.action,
                "label": meta["label"],
                "tone": meta["tone"],
                "userId": log.user_id,
                "adminId": log.admin_id,
                # 后台操作显示管理员用户名；普通用户操作仍显示用户用户名
                "username": username or admin_username,
                "detail": log.detail,
                "ip": log.ip,
                "createdAt": iso(log.created_at),
            }
        )
    return {"items": items, "total": total, "page": page, "pageSize": page_size}


def action_catalog(db: Session) -> list[dict]:
    counts = {
        action: int(cnt or 0)
        for action, cnt in db.execute(
            select(AuditLog.action, func.count()).group_by(AuditLog.action)
        ).all()
    }
    items = []
    for action, meta in audit.ACTIONS.items():
        items.append({"action": action, "count": counts.pop(action, 0), **meta})
    for action, cnt in counts.items():  # 历史遗留 / 未登记的 action 也列出来
        items.append({"action": action, "count": cnt, **audit.describe(action)})
    items.sort(key=lambda item: (-item["count"], item["action"]))
    return items


def purge_logs(db: Session, days: int) -> int:
    cutoff = utcnow() - timedelta(days=max(1, days))
    result = db.execute(delete(AuditLog).where(AuditLog.created_at < cutoff))
    return int(result.rowcount or 0)


# --------------------------------------------------------------------------- #
# 磁盘维护
# --------------------------------------------------------------------------- #
def blob_gc(db: Session, *, apply: bool = False, keep_hours: int = 1) -> dict:
    """找出 DB 里没有登记、且已放置一段时间的 blob 文件（上传中断的残骸）。

    默认只统计；apply=True 才真删，避免误删刚写入还没来得及登记的文件。
    """
    known = {sha for sha in db.scalars(select(Blob.sha256)).all()}
    disk_files = []
    if settings.blob_dir.is_dir():
        disk_files = [p for p in settings.blob_dir.rglob("*") if p.is_file()]

    now = time.time()
    orphans, old_orphans, orphan_bytes = [], [], 0
    for path in disk_files:
        if path.name in known:
            continue
        orphans.append(path)
        try:
            size = path.stat().st_size
            age = now - path.stat().st_mtime
        except OSError:
            continue
        orphan_bytes += size
        if age > keep_hours * 3600:
            old_orphans.append((path, size))

    tmp_removed = 0
    if settings.tmp_dir.is_dir():
        for path in settings.tmp_dir.glob("*.part"):
            try:
                stale = now - path.stat().st_mtime > 6 * 3600
            except OSError:
                continue
            if not stale:
                continue
            if apply:
                try:
                    path.unlink(missing_ok=True)
                    tmp_removed += 1
                except OSError:
                    continue
            else:
                tmp_removed += 1

    freed = 0
    removed = 0
    if apply:
        for path, size in old_orphans:
            try:
                path.unlink()
                removed += 1
                freed += size
            except OSError:
                continue

    return {
        "knownBlobs": len(known),
        "diskFiles": len(disk_files),
        "orphans": len(orphans),
        "orphanBytes": orphan_bytes,
        "removable": len(old_orphans),
        "removed": removed,
        "freedBytes": freed,
        "tmpStale": tmp_removed,
        "applied": apply,
    }


# --------------------------------------------------------------------------- #
# 分享举报审核
# --------------------------------------------------------------------------- #
def _iso_or_none(value):
    return value.isoformat() + "Z" if value else None


def list_reports(
    db: Session, *, status: str = "pending", page: int = 1, page_size: int = 20
) -> dict:
    page, page_size = _clamp_page(page, page_size)
    conds = []
    if status != "all":
        conds.append(ShareReport.status == status)
    total = db.scalar(select(func.count(ShareReport.id)).where(*conds)) or 0
    rows = db.scalars(
        select(ShareReport)
        .where(*conds)
        .order_by(ShareReport.created_at.desc(), ShareReport.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    ).all()
    if not rows:
        return {"items": [], "total": int(total), "page": page, "pageSize": page_size}

    # 批量补充：举报人昵称、处理人昵称、该哈希当前被拉黑状态、活跃分享引用数
    reporter_ids = {r.reporter_id for r in rows if r.reporter_id}
    handler_ids = {r.handled_by for r in rows if r.handled_by}
    users = {}
    if reporter_ids:
        for u in db.scalars(select(User).where(User.id.in_(reporter_ids))).all():
            users[u.id] = u.username
    handled_names = actor_names(db, handler_ids)
    shas = {r.blob_sha256 for r in rows if r.blob_sha256}
    blocked = set()
    if shas:
            blocked = set(db.scalars(select(BlockedBlob.sha256).where(BlockedBlob.sha256.in_(shas))).all())
    ref_counts = {}
    if shas:
        ref_rows = db.execute(
            select(Node.blob_sha256, func.count(Node.id))
            .where(Node.blob_sha256.in_(shas), Node.deleted_at.is_(None))
            .group_by(Node.blob_sha256)
        ).all()
        ref_counts = {sha: int(cnt) for sha, cnt in ref_rows}
    active_shares = {}
    share_ids = {r.share_id for r in rows}
    if share_ids:
        for sid, revoked, token in db.execute(
            select(Share.id, Share.revoked, Share.token).where(Share.id.in_(share_ids))
        ).all():
            active_shares[sid] = (not revoked, token)

    # 来自快传取件码的举报：分享表里没有记录，取件码状态要单独查
    quick_map: dict[int, QuickTransfer] = {}
    quick_ids = {r.quick_id for r in rows if r.quick_id}
    if quick_ids:
        for qt in db.scalars(
            select(QuickTransfer).where(QuickTransfer.id.in_(quick_ids))
        ).all():
            quick_map[qt.id] = qt

    # 代表文件节点：单文件举报按哈希找同内容的节点，用来给列表上类型图标/缩略图
    node_by_sha: dict[str, Node] = {}
    if shas:
        for n in db.scalars(
            select(Node)
            .where(Node.blob_sha256.in_(shas), Node.deleted_at.is_(None))
            .order_by(Node.id)
        ).all():
            node_by_sha.setdefault(n.blob_sha256, n)

    # 合集/文件夹举报没有哈希，用分享第一项当代表（是文件就能出缩略图）
    node_by_report: dict[int, Node] = {}
    folder_rows = [r for r in rows if not r.blob_sha256 and r.share_id]
    if folder_rows:
        from .share_service import root_ids  # 局部导入，避免模块级互相牵制

        share_map = {
            s.id: s
            for s in db.scalars(
                select(Share).where(Share.id.in_({r.share_id for r in folder_rows}))
            ).all()
        }
        first_ids: dict[int, int] = {}
        for r in folder_rows:
            share = share_map.get(r.share_id)
            ids = root_ids(share) if share else []
            if ids:
                first_ids[r.id] = ids[0]
        if first_ids:
            by_id = {
                n.id: n
                for n in db.scalars(select(Node).where(Node.id.in_(set(first_ids.values())))).all()
            }
            # 首项是文件夹时，用它的第一个文件当代表，列表才有缩略图/类型图标
            folders = [n.id for n in by_id.values() if n.type == "folder"]
            if folders:
                lead = {}
                for kid in db.scalars(
                    select(Node)
                    .where(
                        Node.parent_id.in_(folders),
                        Node.type == "file",
                        Node.deleted_at.is_(None),
                    )
                    .order_by(Node.name, Node.id)
                ).all():
                    lead.setdefault(kid.parent_id, kid)
                for nid, node in list(by_id.items()):
                    if node.type == "folder" and node.id in lead:
                        by_id[nid] = lead[node.id]
            for rid, nid in first_ids.items():
                if nid in by_id:
                    node_by_report[rid] = by_id[nid]

    def _node_of(report: ShareReport) -> Node | None:
        if report.blob_sha256:
            return node_by_sha.get(report.blob_sha256)
        return node_by_report.get(report.id)

    items = []
    for r in rows:
        rep_node = _node_of(r)
        qt = quick_map.get(r.quick_id) if r.quick_id else None
        if r.quick_id:
            quick_alive = bool(
                qt
                and not qt.revoked
                and (qt.expires_at is None or qt.expires_at > utcnow())
            )
            source_url = f"/pickup?code={qt.code}" if qt else ""
        else:
            quick_alive = active_shares.get(r.share_id, (False, ""))[0]
            source_url = f"/s/{r.token}"
        items.append(
            {
                "id": r.id,
                "source": "quick" if r.quick_id else "share",
                "quickId": r.quick_id,
                "code": qt.code if qt else None,
                "shareId": r.share_id,
                "token": r.token,
                "url": source_url,
                "blobSha256": r.blob_sha256,
                "nodeId": rep_node.id if rep_node else None,
                "firstName": r.first_name,
                "size": int(r.size or 0),
                "isFolder": bool(r.is_folder),
                "mime": rep_node.mime if rep_node else None,
                "icon": ns.icon_for(rep_node) if rep_node else ("i-folder" if r.is_folder else "i-file"),
                "previewKind": ns.preview_kind(rep_node, is_admin=True) if rep_node else "none",
                "reason": r.reason or "",
                "reporter": users.get(r.reporter_id),
                "reporterIp": r.reporter_ip,
                "status": r.status,
                "handledBy": handled_names.get(r.handled_by),
                "handledAt": _iso_or_none(r.handled_at),
                "createdAt": _iso_or_none(r.created_at),
                "blocked": bool(r.blob_sha256 and r.blob_sha256 in blocked),
                "refCount": ref_counts.get(r.blob_sha256, 0) if r.blob_sha256 else 0,
                "shareActive": quick_alive,
            }
        )
    return {"items": items, "total": int(total), "page": page, "pageSize": page_size}


# --------------------------------------------------------------------------- #
# 举报内容核对：管理员得先看清被举报的是什么才能判断
# --------------------------------------------------------------------------- #
def _share_file_nodes(db: Session, share: Share | None) -> list[Node]:
    """分享里实际可看的文件（含合集/文件夹递归展开）。"""
    if not share:
        return []
    from .share_service import root_ids  # 局部导入，避免模块级互相牵制

    ids: list[int] = []
    for rid in root_ids(share):
        root = db.get(Node, rid)
        if not root or root.deleted_at:
            continue
        if root.type == "file":
            ids.append(root.id)
        else:
            ids.extend(ns.subtree_ids(db, share.user_id, root.id))
    if not ids:
        return []
    return list(
        db.scalars(
            select(Node)
            .where(Node.id.in_(ids), Node.type == "file", Node.deleted_at.is_(None))
            .order_by(Node.name, Node.id)
        ).all()
    )


def _fallback_file(db: Session, report: ShareReport) -> Node | None:
    """分享已删/根没了时，按哈希找任意同内容节点。"""
    if not report.blob_sha256:
        return None
    return db.scalars(
        select(Node)
        .where(Node.blob_sha256 == report.blob_sha256, Node.deleted_at.is_(None))
        .order_by(Node.id)
    ).first()


def report_file_nodes(db: Session, report_id: int) -> tuple[ShareReport, list[Node]]:
    report = db.get(ShareReport, report_id)
    if not report:
        raise ValueError("举报不存在")
    share = db.get(Share, report.share_id) if report.share_id else None
    files = _share_file_nodes(db, share)
    if not files:
        single = _fallback_file(db, report)
        if single:
            files = [single]
    return report, files


def report_files(db: Session, report_id: int) -> dict:
    """举报涉及的文件清单，供管理后台核对内容。"""
    from .share_service import root_ids

    report, files = report_file_nodes(db, report_id)
    share = db.get(Share, report.share_id) if report.share_id else None
    root_set = set(root_ids(share)) if share else set()

    # 一级父目录名，用来区分不同文件夹里的同名文件
    parent_ids = {n.parent_id for n in files if n.parent_id}
    parents = {}
    if parent_ids:
        for p in db.scalars(select(Node).where(Node.id.in_(parent_ids))).all():
            parents[p.id] = p.name

    items = []
    for n in files:
        prefix = ""
        if n.parent_id and n.parent_id not in root_set:
            prefix = f"{parents.get(n.parent_id, '…')} / "
        items.append(
            {
                "nodeId": n.id,
                "name": n.name,
                "label": prefix + n.name,
                "size": int(n.size or 0),
                "mime": n.mime,
                "icon": ns.icon_for(n),
                "previewKind": ns.preview_kind(n, is_admin=True),
                "missing": not storage.blob_path(n.blob_sha256).is_file() if n.blob_sha256 else True,
            }
        )
    qt = db.get(QuickTransfer, report.quick_id) if report.quick_id else None
    if qt is not None:
        source_url = f"/pickup?code={qt.code}"
        source_active = bool(
            not qt.revoked and (qt.expires_at is None or qt.expires_at > utcnow())
        )
    else:
        source_url = f"/s/{report.token}"
        source_active = bool(share and not share.revoked)
    return {
        "reportId": report.id,
        "source": "quick" if report.quick_id else "share",
        "quickId": report.quick_id,
        "code": qt.code if qt else None,
        "shareId": report.share_id,
        "token": report.token,
        "url": source_url,
        "shareActive": source_active,
        "reason": report.reason or "",
        "firstName": report.first_name,
        "isFolder": bool(report.is_folder),
        "status": report.status,
        "items": items,
        "total": len(items),
        "size": int(report.size or 0),
    }


def report_file_for_preview(
    db: Session, report_id: int, node_id: int | None = None
) -> tuple[ShareReport, Node | None, str]:
    """定位要预览的文件，返回 (举报, 节点, 哈希)。

    节点可以已删除（分享被撤销/文件被删），只要 blob 还在就允许管理员看内容。
    """
    report, files = report_file_nodes(db, report_id)
    if node_id is not None:
        node = db.get(Node, node_id)
        # 只允许看这条举报相关的内容，避免管理员页面被拼参数当通用下载器
        allowed = {f.id for f in files}
        if node and (node.id in allowed or (report.blob_sha256 and node.blob_sha256 == report.blob_sha256)):
            return report, node, node.blob_sha256 or ""
        if report.blob_sha256:
            return report, None, report.blob_sha256
        raise ValueError("该文件不在这条举报的范围内")
    if files:
        node = files[0]
        return report, node, node.blob_sha256 or ""
    if report.blob_sha256:
        return report, None, report.blob_sha256
    raise ValueError("这条举报没有可预览的文件")


def report_thumb_path(
    db: Session, report_id: int, node_id: int | None = None, width: int = 160
) -> Path:
    """举报图片的缩略图（webp 缓存），审核列表里直接看到内容。"""
    from PIL import Image

    report, node, sha = report_file_for_preview(db, report_id, node_id)
    if not sha:
        raise ValueError("没有可预览的内容")
    width = max(64, min(640, int(width)))
    target = settings.thumb_dir / "reports" / f"{sha}-{width}.webp"
    if target.is_file():
        return target

    source = storage.blob_path(sha)
    if not source.is_file():
        raise ValueError("文件内容不存在")
    target.parent.mkdir(parents=True, exist_ok=True)
    with Image.open(source) as img:
        img.draft("RGB", (width, width))  # JPEG 直接降采样，省内存
        if img.mode not in ("RGB", "RGBA"):
            img = img.convert("RGBA" if "A" in img.getbands() else "RGB")
        img.thumbnail((width, width))
        img.save(target, "WEBP", quality=82, method=4)
    return target


def approve_report(db: Session, report_id: int, admin: User) -> dict:
    """审核通过：单文件拉黑哈希（禁止分享/转存，不删文件）；文件夹撤销该分享。"""
    report = db.get(ShareReport, report_id)
    if not report:
        raise ValueError("举报不存在")
    if report.status != "pending":
        raise ValueError("该举报已处理")
    report.status = "approved"
    report.handled_by = admin.id
    report.handled_at = utcnow()

    blocked_now = False
    if report.blob_sha256:
        exists = db.get(BlockedBlob, report.blob_sha256)
        if not exists:
            db.add(
                BlockedBlob(
                    sha256=report.blob_sha256,
                    reason=report.reason or report.first_name,
                    blocked_by=admin.id,
                )
            )
        blocked_now = True
    # 对应分享 / 取件码立即失效
    if report.quick_id:
        qt = db.get(QuickTransfer, report.quick_id)
        if qt:
            qt.revoked = True
            qt.updated_at = utcnow()
    else:
        share = db.get(Share, report.share_id)
        if share:
            share.revoked = True
    return {"blocked": blocked_now, "sha256": report.blob_sha256}


def reject_report(db: Session, report_id: int, admin: User) -> None:
    report = db.get(ShareReport, report_id)
    if not report:
        raise ValueError("举报不存在")
    if report.status != "pending":
        raise ValueError("该举报已处理")
    report.status = "rejected"
    report.handled_by = admin.id
    report.handled_at = utcnow()


def unblock_blob(db: Session, sha256: str, admin: User) -> bool:
    row = db.get(BlockedBlob, sha256)
    if not row:
        return False
    db.delete(row)
    return True
