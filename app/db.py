"""数据库引擎与会话。同步引擎 + def 路由（FastAPI 自动投放线程池）。"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from typing import Any

from sqlalchemy import String, create_engine, event, inspect, text
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from .config import settings


def _build_engine(url: str) -> Any:
    """按连接串造引擎。SQLite 走单文件参数，远程库必须带显式超时。"""
    connect_args: dict[str, Any] = {}
    kwargs: dict[str, Any] = {"echo": settings.DB_ECHO, "future": True}

    if url.startswith("sqlite"):
        connect_args["check_same_thread"] = False
        connect_args["timeout"] = settings.SQLITE_TIMEOUT
    else:
        # 远程 MySQL（跨网络/内网穿透）必须显式超时，否则网络抖动会让请求永久卡在 socket 读上
        connect_args.update(
            connect_timeout=settings.DB_CONNECT_TIMEOUT,
            read_timeout=settings.DB_TIMEOUT,
            write_timeout=settings.DB_TIMEOUT,
        )
        kwargs.update(
            pool_pre_ping=True,
            # 远端建连成本很高（SSL 握手 3~10s），尽量复用长连接
            pool_recycle=3600,
            pool_timeout=30,
            pool_size=10,
            max_overflow=20,
        )

    eng = create_engine(url, connect_args=connect_args, **kwargs)

    if url.startswith("sqlite"):

        @event.listens_for(eng, "connect")
        def _sqlite_pragmas(dbapi_conn, _record):  # pragma: no cover - 运行时副作用
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL")
            cur.execute("PRAGMA foreign_keys=ON")
            cur.execute("PRAGMA synchronous=NORMAL")
            cur.close()

    return eng


def build_engine(url: str) -> Any:
    """按连接串造引擎（容灾那边给次库造引擎也走这里，参数保持一致）。"""
    return _build_engine(url)


# 记住造引擎时的连接串：engine.url 里的密码是掩码的，不能拿来比
_engine_url = settings.primary_db_url
engine = _build_engine(_engine_url)
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False, class_=Session)


class Base(DeclarativeBase):
    pass


def engine_url() -> str:
    """当前主引擎用的原始连接串（未脱敏，只给内部比较用）。"""
    return _engine_url


def rebuild_engine(url: str | None = None) -> bool:
    """按角色解析出的主库连接串重建引擎，返回连接串是否真的变了。

    ``url`` 显式传入时用它覆盖当前配置（回滚到旧主库用），其余调用方不传。
    - 连接串没变：只丢弃旧连接池（等价于「重连一次」），正在飞的请求各自持有自己的连接，不受影响。
    - 变了：换新引擎 + 换 SessionLocal，旧引擎 dispose（已 checkout 的连接等它们归还）。
    调用方（管理页刷新配置 / 手动重连 / 切换角色）负责随后重新探活与切库。
    """
    global engine, SessionLocal, _engine_url

    target = settings.primary_db_url if url is None else url
    if target == _engine_url:
        engine.dispose()
        return False

    old = engine
    engine = _build_engine(target)
    SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False, class_=Session)
    _engine_url = target
    try:
        old.dispose()
    except Exception:  # 旧池子还挂着连接也不影响新库可用
        pass
    return True


def get_db() -> Iterator[Session]:
    """每个请求一个会话。绑定哪个引擎由 db_failover 决定（主库 / SQLite 回退）。"""
    from .db_failover import current_sessionmaker

    db = current_sessionmaker()()
    try:
        yield db
    finally:
        db.close()


def ensure_schema(target_engine: Any) -> None:
    """对指定引擎建表（幂等）。生产库也可直接执行 sql/schema.sql。"""
    from . import models  # noqa: F401  确保模型已注册

    if not settings.DB_AUTO_CREATE:
        return

    expected = set(Base.metadata.tables)
    try:
        # 远程库一次往返拿全表名；表齐全就跳过 create_all（否则每张表都要往返，几十秒）
        with target_engine.connect() as conn:
            existing = set(inspect(conn).get_table_names())
        if expected <= existing:
            _sync_columns(target_engine)
            _sync_unique_indexes(target_engine)
            _bootstrap_super_admin(target_engine)
            return
    except Exception:  # 检查失败就走正常 create_all
        pass
    Base.metadata.create_all(bind=target_engine)
    _sync_columns(target_engine)
    _sync_unique_indexes(target_engine)
    _bootstrap_super_admin(target_engine)


def init_db() -> None:
    """兼容旧入口：只初始化主库。完整容灾初始化走 db_failover.startup()。"""
    ensure_schema(engine)


# 已上线表后续新增的列：{表名: {列名: DDL}}。create_all 不会给老表补列，这里兜底。
_COLUMN_PATCHES: dict[str, dict[str, str]] = {
    "audit_logs": {
        "admin_id": "BIGINT NULL",
    },
    "admin_accounts": {
        # 管理员个人资料简介：老库补列后为 NULL，读取处按空串处理
        "bio": "VARCHAR(200) NULL",
    },
    "background_jobs": {
        # 0.6.81 队列优先级：老库 create_all 不补列，默认普通优先级 0
        "priority": "INTEGER NOT NULL DEFAULT 0",
    },
    "user_settings": {
        "trash_enabled": "BOOLEAN NOT NULL DEFAULT 1",
        # 用户自己的 WebDAV 开关：老库补列后默认开启，不影响现有用户
        "webdav_enabled": "BOOLEAN NOT NULL DEFAULT 1",
        "share_show_name": "BOOLEAN NOT NULL DEFAULT 0",
        "lyrics_style": "JSON NULL",
        "background_image": "VARCHAR(64) NULL",
        "surface_opacity": "JSON NULL",
        # 主题色样式（单色 / 渐变）：老库补列后为 NULL，读取处按空对象处理
        "accent_style": "JSON NULL",
        # 看板娘 AI 配置（老库补列后为 NULL，读取处统一按空对象处理）
        "ai_config": "JSON NULL",
        # 看板娘长期记忆（老库补列后为 NULL，读取处统一按空数组处理）
        "ai_memories": "JSON NULL",
        # 界面语言（老库补列后为 NULL，前端按浏览器语言兜底）
        "language": "VARCHAR(16) NULL",
        # 新手教程是否看过（老库补列后为 NULL = 老用户，不自动弹；新注册显式置 False）
        "tutorial_done": "BOOLEAN NULL",
        # 同意《快传使用规范》的时间；老库补列后为 NULL，即需要重新同意一次
        "quick_terms_at": "DATETIME NULL",
        # 站内快传的接收偏好：老库补列后默认「允许接收、不自动同意、用默认目录」
        "quick_receive_enabled": "BOOLEAN NOT NULL DEFAULT 1",
        "quick_auto_accept": "BOOLEAN NOT NULL DEFAULT 0",
        "quick_inbox_folder": "BIGINT NULL",
        # 消息提醒：站内小卡片默认开，桌面通知默认关（还要浏览器授权）
        "notify_inapp": "BOOLEAN NOT NULL DEFAULT 1",
        "notify_desktop": "BOOLEAN NOT NULL DEFAULT 0",
        # 用户是否自己选过壁纸 / 主题色：老库补列后为 0，即老用户先看到站点默认外观
        "wallpaper_custom": "BOOLEAN NOT NULL DEFAULT 0",
        "accent_custom": "BOOLEAN NOT NULL DEFAULT 0",
        # 主题风格（classic / material / emil）与是否自己选过：老库补列后按 classic 处理
        "theme_style": "VARCHAR(24) NOT NULL DEFAULT 'classic'",
        "theme_style_custom": "BOOLEAN NOT NULL DEFAULT 0",
        # 界面字号缩放百分比（100 = 标准）与是否自己调过：老库补列后即用站点默认
        "font_scale": "SMALLINT NOT NULL DEFAULT 100",
        "font_scale_custom": "BOOLEAN NOT NULL DEFAULT 0",
    },
    "quick_transfers": {
        # 站内快传改成「接收方同意后才进我的文件」：老记录都是已投递的，按已接收处理
        "send_status": "VARCHAR(10) NOT NULL DEFAULT 'accepted'",
        "decided_at": "DATETIME NULL",
        "result_seen": "BOOLEAN NOT NULL DEFAULT 1",
    },
    "ai_audits": {
        # 给用户看的回复，以及 AI 建议的封禁天数（NULL = 不改，0 = 永久）
        "user_reply": "VARCHAR(500) NOT NULL DEFAULT ''",
        "ban_days": "INTEGER NULL",
    },
    "share_reports": {
        # 来自快传取件码的举报：记 quick_transfers.id（此时 share_id 为 0）
        "quick_id": "BIGINT NULL",
    },
    "chat_members": {
        # 「清空聊天记录」的边界：老库补列后为 0，即不隐藏任何历史
        "cleared_id": "BIGINT NOT NULL DEFAULT 0",
        # 「删除聊天」只对本人隐藏；老库补列后为 NULL，即照常显示
        "hidden_at": "DATETIME NULL",
        # 管理员标记；老库补列后为 NULL，即都不是管理员
        "admin_at": "DATETIME NULL",
        # 禁言截止时间；老库补列后为 NULL，即没人被禁言
        "mute_until": "DATETIME NULL",
    },
    "friendships": {
        # 双方各自给对方起的备注：老库补列后为空串 = 用对方昵称
        "requester_alias": "VARCHAR(32) NOT NULL DEFAULT ''",
        "addressee_alias": "VARCHAR(32) NOT NULL DEFAULT ''",
    },
    "chat_conversations": {
        # 群资料：头像 / 简介 / 公开可搜 / 群号 / 分享标识 / 群文件已用字节
        "avatar": "VARCHAR(64) NULL",
        "description": "VARCHAR(200) NOT NULL DEFAULT ''",
        "is_public": "BOOLEAN NOT NULL DEFAULT 0",
        "group_no": "VARCHAR(12) NULL",
        "share_token": "VARCHAR(24) NULL",
        "file_bytes": "BIGINT NOT NULL DEFAULT 0",
    },
    "stickers": {
        # 表情去重用的哈希：老库补列后为 NULL，用到时按文件内容回填
        "hash": "VARCHAR(64) NULL",
    },
    "chat_messages": {
        # 引用回复的原消息 id：老库补列后为 NULL，即没有引用
        "reply_to": "BIGINT NULL",
    },
    "users": {
        "display_name": "VARCHAR(32) NULL",
        "bio": "VARCHAR(200) NULL",
        "avatar": "VARCHAR(64) NULL",
        "dav_ha1": "VARCHAR(32) NULL",
        "email": "VARCHAR(254) NULL",
        "email_verified": "BOOLEAN NOT NULL DEFAULT 0",
        # 超级管理员：老库补列后默认 0，再由 _bootstrap_super_admin 提第一个管理员
        "is_super": "BOOLEAN NOT NULL DEFAULT 0",
        # 封禁详情：原因 / 封禁时间 / 解封时间（NULL = 永久）
        "ban_reason": "VARCHAR(200) NULL",
        "banned_at": "DATETIME NULL",
        "ban_until": "DATETIME NULL",
        "banned_by": "BIGINT NULL",
        # 封禁时可选「连头像/昵称一起封」：原值暂存，解封后恢复
        "avatar_banned": "BOOLEAN NOT NULL DEFAULT 0",
        "name_banned": "BOOLEAN NOT NULL DEFAULT 0",
        "ban_avatar_saved": "VARCHAR(64) NULL",
        "ban_name_saved": "VARCHAR(32) NULL",
        # 两步验证开关；凭证本身在 passkeys 表里（新表由 create_all 建）
        "two_factor_enabled": "BOOLEAN NOT NULL DEFAULT 0",
        # 个人主页扩展资料（JSON）；老库补列后为 NULL，读取处按空对象处理
        "profile": "JSON NULL",
        # 公开分享主页的随机标识；NULL = 没开分享
        "profile_token": "VARCHAR(24) NULL",
        # 个人主页顶部背景图（只存文件名）；老库补列后为 NULL = 用默认渐变
        "profile_cover": "VARCHAR(64) NULL",
        # 第三方登录绑定（provider 侧稳定 ID）；老库补列后为 NULL = 没绑定
        "oauth_google": "VARCHAR(128) NULL",
        "oauth_github": "VARCHAR(64) NULL",
        "oauth_microsoft": "VARCHAR(255) NULL",
        # 任务奖励等额外空间；老库补列后为 0（有效配额 = quota_bytes + bonus_quota_bytes）
        "bonus_quota_bytes": "BIGINT NOT NULL DEFAULT 0",
        # 放最后：backfill 要用上面的 oauth_* 列，老库必须先把它们补齐
        "password_set": "BOOLEAN NOT NULL DEFAULT 1",
    },
    "shares": {
        # 合集分享：根节点 id 的 JSON 数组；NULL = 单节点分享
        "node_ids": "TEXT NULL",
    },
    "nodes": {
        # 快传专用文件：不计配额、不出现在我的文件；老库补列后默认 0
        "quick_owned": "BOOLEAN NOT NULL DEFAULT 0",
        # 站内快传的待接收副本：非空 = 还在暂存区，只能在「快传」里预览
        "pending_send_id": "BIGINT NULL",
    },
    "upload_sessions": {
        # 快传上传的会话：合并后建出来的节点标 quick_owned
        "quick_owned": "BOOLEAN NOT NULL DEFAULT 0",
    },
    "audio_prefs": {
        # 歌词来源（netease / lyriclib）：老库的 song_id 都是 lyriclib 的
        "provider": "VARCHAR(16) NOT NULL DEFAULT ''",
    },
    "notices": {
        # 消息中心拆分：user = 个人网盘，admin = 管理后台。
        # 老库补列后默认 user，再由 _COLUMN_BACKFILLS 把管理类通知改成 admin。
        "scope": "VARCHAR(8) NOT NULL DEFAULT 'user'",
    },
}

# 补列成功后只跑一次的数据回填：老数据没有新列的信息，按可判定的特征归类。
_COLUMN_BACKFILLS: dict[tuple[str, str], str] = {
    # 补 scope 之前，管理类通知的链接都指向后台（notify_admins 全部用 #/admin/…）；
    # 其余（好友、聊天、快传）保持 user，正好就是网盘消息中心的范围
    ("notices", "scope"): "UPDATE notices SET scope = 'admin' WHERE link LIKE '#/admin%'",
    # 升级前第三方自动建号留下的随机密码：邮箱又没验证的，允许登录后补设密码
    ("users", "password_set"): (
        "UPDATE users SET password_set = 0 "
        "WHERE (oauth_google IS NOT NULL OR oauth_github IS NOT NULL "
        "OR oauth_microsoft IS NOT NULL) AND email_verified = 0"
    ),
}

# 需要改类型/长度的老列：{表名: {列名: 新定义}}
_COLUMN_MODIFIES: dict[str, dict[str, str]] = {
    # 提取码改为存 scrypt 哈希（原先 VARCHAR(8) 只够存明文 4 位）
    "shares": {"extract_code": "VARCHAR(255) NULL"},
}


def _sync_columns(target_engine: Any) -> None:
    """轻量迁移：缺列就 ALTER 补上，已存在则跳过；长度不够的列改定义。"""
    log = logging.getLogger("uvicorn.error")
    try:
        with target_engine.connect() as conn:
            insp = inspect(conn)
            tables = set(insp.get_table_names())
            for table, columns in _COLUMN_PATCHES.items():
                if table not in tables:
                    continue
                existing = {col["name"] for col in insp.get_columns(table)}
                for name, ddl in columns.items():
                    if name in existing:
                        continue
                    with target_engine.begin() as tx:
                        tx.exec_driver_sql(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")
                    log.info("数据库补列：%s.%s", table, name)
                    backfill = _COLUMN_BACKFILLS.get((table, name))
                    if backfill:
                        with target_engine.begin() as tx:
                            tx.exec_driver_sql(backfill)

            # MODIFY COLUMN 是 MySQL 语法；SQLite 的 TEXT 不限长度，改列无意义
            if target_engine.dialect.name != "mysql":
                return
            for table, columns in _COLUMN_MODIFIES.items():
                if table not in tables:
                    continue
                info = {col["name"]: col for col in insp.get_columns(table)}
                for name, ddl in columns.items():
                    col = info.get(name)
                    if col is None:
                        continue
                    # 已经是宽列就跳过，避免每次启动都 MODIFY
                    if isinstance(col.get("type"), String) and col["type"].length not in (None, 8):
                        continue
                    if not isinstance(col.get("type"), String):
                        continue
                    with target_engine.begin() as tx:
                        tx.exec_driver_sql(f"ALTER TABLE {table} MODIFY COLUMN {name} {ddl}")
                    log.info("数据库改列：%s.%s → %s", table, name, ddl)
    except Exception as exc:  # 补列失败不阻断启动，但要在日志里暴露
        log.warning("数据库补列跳过：%s", exc)


def _sync_unique_indexes(target_engine: Any) -> None:
    """给老库补上后来新增的唯一索引（create_all / 补列都不会改已存在的表）。"""
    log = logging.getLogger("uvicorn.error")
    try:
        with target_engine.connect() as conn:
            insp = inspect(conn)
            tables = set(insp.get_table_names())
            if "task_completions" not in tables:
                return
            wanted = ["task_id", "user_id", "period_key"]
            for item in insp.get_unique_constraints("task_completions"):
                if [str(c).lower() for c in (item.get("column_names") or [])] == wanted:
                    return
            for item in insp.get_indexes("task_completions"):
                if item.get("unique") and [str(c).lower() for c in (item.get("column_names") or [])] == wanted:
                    return
            with target_engine.begin() as tx:
                rows = tx.execute(
                    text("SELECT id, task_id, user_id, period_key FROM task_completions ORDER BY id")
                ).all()
                seen: set[tuple[int, int, str]] = set()
                for rid, tid, uid, pk in rows:
                    key = (int(tid), int(uid), str(pk or ""))
                    if key in seen:
                        # 旧版 unlimited 任务共用 period_key='repeat'，先给重复行换唯一键
                        tx.execute(
                            text("UPDATE task_completions SET period_key = :pk WHERE id = :id"),
                            {"pk": f"r{int(rid)}"[:16], "id": int(rid)},
                        )
                    else:
                        seen.add(key)
                tx.execute(
                    text(
                        "CREATE UNIQUE INDEX uq_task_completion_cycle "
                        "ON task_completions (task_id, user_id, period_key)"
                    )
                )
            log.info("数据库补唯一索引：task_completions.uq_task_completion_cycle")
    except Exception as exc:  # 补索引失败不阻断启动
        log.warning("数据库补唯一索引跳过：%s", exc)


def _bootstrap_super_admin(target_engine: Any) -> None:
    """兼容入口：管理员账号已拆到独立 admin_accounts 表，不再自动把普通用户提成超管。

    旧库里的 role=1 / is_super 账号由「旧版升级适配」页面显式迁移；全新安装
    则在后台引导页创建首位站长，避免首个注册的普通用户被隐式授予后台权限。
    """
    return None
