"""ORM 模型。字段全部使用标准 SQL 类型，MySQL / SQLite 双兼容。"""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.mysql import MEDIUMTEXT
from sqlalchemy.orm import Mapped, mapped_column

from .db import Base

# SQLite 只有 INTEGER PRIMARY KEY 才是 rowid 别名，BIGINT 不会自增
AutoPK = BigInteger().with_variant(Integer, "sqlite")


def utcnow() -> datetime:
    """统一存 naive UTC，避开 MySQL DATETIME 与时区方言差异。"""
    return datetime.now(timezone.utc).replace(tzinfo=None)


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(AutoPK, primary_key=True, autoincrement=True)
    username: Mapped[str] = mapped_column(String(32), unique=True, nullable=False, index=True)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    # 第三方自动建号时密码是随机的、没人知道；置 0 后允许首次登录补设密码。
    # 普通注册 / 补设完成后为 1。
    password_set: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    # 绑定邮箱：可用于登录、找回密码；未验证时只做「联系方式」用
    email: Mapped[str | None] = mapped_column(String(254), nullable=True, index=True)
    email_verified: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # 展示资料（与登录名解耦）：昵称可改可重复，头像只存文件名
    display_name: Mapped[str | None] = mapped_column(String(32), nullable=True)
    bio: Mapped[str | None] = mapped_column(String(200), nullable=True)
    avatar: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # 个人主页扩展资料（JSON）：{gender, birthday, links:{qq,wechat,...}, show:{...}}
    # 名称与简介走 display_name / bio（总是展示），这里只放可选字段与各自的可见开关
    profile: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    # 个人主页顶部的背景图：只存文件名（storage/covers/<id>-<随机>.webp），和
    # user_settings.background_image（全站壁纸）是两回事，别混用
    profile_cover: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # 公开分享主页的随机标识；NULL = 没开分享（/u/<token> 打不开）
    profile_token: Mapped[str | None] = mapped_column(String(24), unique=True, nullable=True)
    # 第三方登录绑定：存 provider 侧**稳定不变**的 ID（Google 的 OIDC `sub`、
    # GitHub 的数字 `id`），NULL = 没绑定。邮箱不能当主键——它会变、也可能重复。
    # 两个 provider 各占一列：一个账号可以同时绑 Google 和 GitHub。
    oauth_google: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    oauth_github: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    oauth_microsoft: Mapped[str | None] = mapped_column(String(255), nullable=True, index=True)
    # WebDAV Digest 用的 HA1 = MD5(lower(username):realm:password)
    # 只在注册 / 改密 / 登录时写入，老账号为 NULL 时需先登录一次补齐
    dav_ha1: Mapped[str | None] = mapped_column(String(32), nullable=True)
    role: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=0)  # 0 普通 1 管理员
    # 超级管理员：第一个注册的账号自动获得，可在数据库里给多个账号打开。
    # 只有超管能调整成员角色；超管一定同时是管理员（role=1）。
    is_super: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    quota_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False, default=10 * 1024**3)
    used_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    # 任务奖励等额外空间缓存；有效配额 = quota_bytes + bonus_quota_bytes
    bonus_quota_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    banned: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # 封禁详情：原因 / 何时封的 / 到期时间（NULL = 永久）/ 谁封的
    ban_reason: Mapped[str | None] = mapped_column(String(200), nullable=True)
    banned_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    ban_until: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    banned_by: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    # 封禁时可选「连头像/昵称一起封」：先把原值存到 ban_*_saved 并清空展示，
    # 解封（含到期自动解封）时再恢复；封禁期间用户也不能自己改这两项。
    avatar_banned: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    name_banned: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    ban_avatar_saved: Mapped[str | None] = mapped_column(String(64), nullable=True)
    ban_name_saved: Mapped[str | None] = mapped_column(String(32), nullable=True)
    token_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    # 两步验证：开启后密码登录还要再过一次邮箱验证码或通行密钥。
    # 放 users 而不是 user_settings —— 登录阶段只加载 User，settings 行是懒创建的
    two_factor_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    __table_args__ = (CheckConstraint("role IN (0, 1)", name="ck_users_role"),)


class Passkey(Base):
    """WebAuthn 通行密钥。

    `credential_id` 存 base64url 文本并全局唯一（免密登录时按它反查用户）；
    `public_key` 存 COSE 原始字节。既可作为两步验证因子，也可作为免密登录凭据。
    """

    __tablename__ = "passkeys"

    id: Mapped[int] = mapped_column(AutoPK, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    credential_id: Mapped[str] = mapped_column(
        String(255), nullable=False, unique=True, index=True
    )
    public_key: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    sign_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # "usb,nfc,internal" 这类提示，浏览器用来优先匹配认证器
    transports: Mapped[str | None] = mapped_column(String(64), nullable=True)
    aaguid: Mapped[str | None] = mapped_column(String(36), nullable=True)
    # 用户自己起的备注（"我的笔记本"），留空时前端显示「通行密钥」
    label: Mapped[str] = mapped_column(String(40), nullable=False, default="")
    backed_up: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class LoginSession(Base):
    """登录设备（会话）：一行 = 一台设备上的一次登录。

    token 里带 `s`（sid）声明，``get_current_user`` 每次请求按 sid 查这一行：
    `revoked_at` 非空即已下线。单个设备的下线走这里，不再需要全局 bump
    `token_version`（那个仍然保留：改密码 / 被管理员踢时一步作废所有会话）。
    旧 token 没有 `s` 声明（升级前签发），继续按原逻辑放行直到自然过期。
    """

    __tablename__ = "login_sessions"

    id: Mapped[int] = mapped_column(AutoPK, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    # 随机会话标识：签名保证不可伪造，库里这一行保证可撤销
    sid: Mapped[str] = mapped_column(String(24), unique=True, nullable=False)
    # 解析 UA 得到的「Windows · Chrome」；原始 UA 截断留存备查
    device: Mapped[str] = mapped_column(String(120), nullable=False, default="")
    ua: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    ip: Mapped[str] = mapped_column(String(45), nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class UserSetting(Base):
    __tablename__ = "user_settings"

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    theme_mode: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=2)  # 0 亮 1 暗 2 跟随
    accent_color: Mapped[str] = mapped_column(String(16), nullable=False, default="#c084fc")
    # 主题色样式（JSON：mode=solid|gradient，colors=[#rrggbb...]）；空对象 = 单色
    accent_style: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    wallpaper: Mapped[str] = mapped_column(String(64), nullable=False, default="sakura")
    # 自定义背景图只存文件名；wallpaper=="custom" 时才有意义
    background_image: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # 用户是否自己选过壁纸 / 背景图（True = 站点默认壁纸对这个人不再生效）
    wallpaper_custom: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # 用户是否自己选过主题色（True = 站点默认主题色对这个人不再生效）
    accent_custom: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # 主题风格（classic 经典 / material Material You / emil Emil 精致风）
    theme_style: Mapped[str] = mapped_column(String(24), nullable=False, default="classic")
    # 用户是否自己选过主题风格（True = 站点默认主题风格对这个人不再生效）
    theme_style_custom: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # 界面字号缩放百分比（85–130，默认 100 = 标准；只缩放文字不动布局）
    font_scale: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=100)
    # 用户是否自己调过字号（True = 站点默认字号对这个人不再生效）
    font_scale_custom: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    show_mascot: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    show_petals: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    trash_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    # 自己的 WebDAV 是否允许挂载（管理员另有总开关；关掉后本人 /dav 返回 403）
    webdav_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    # 界面语言（zh-CN / en-US）；空串 = 跟浏览器，前端自己兜底
    language: Mapped[str | None] = mapped_column(String(16), nullable=True)
    view_mode: Mapped[str] = mapped_column(String(8), nullable=False, default="grid")  # grid / list
    nav_collapsed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # 分享页是否显示分享者完整昵称（关闭只显示前两位）
    share_show_name: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # 歌词播放器样式（JSON：fontSize/hotColor/showTrans），空对象=全部默认
    lyrics_style: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    # 各模块背景不透明度（JSON：nav/titlebar/panel/dialog，0-100，缺省=主题默认）
    surface_opacity: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    # 看板娘 AI 对话配置（JSON：provider/baseUrl/model/tools/vision/thinking/protocol/
    # maxInput/maxOutput，以及加密后的 key）；空对象 = 还没配置
    ai_config: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    # 看板娘长期记忆（JSON 数组：[{text, source: auto|custom, createdAt}]）；空数组 = 没有
    ai_memories: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    # 同意《快传使用规范》的时间；NULL = 还没同意（创建快传前必须同意一次）
    quick_terms_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # 允许别人用「快传 → 发给用户」把文件发过来（关掉后发送方会收到 403）
    quick_receive_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    # 收到就自动同意、直接存进「我的文件」，不用人工点同意
    quick_auto_accept: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # 消息提醒：页面内的新消息小卡片 / 浏览器桌面通知（后者还要浏览器授权）
    notify_inapp: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    notify_desktop: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # 收到的文件存到哪个目录；NULL = 默认的 我的文件/快传的文件
    quick_inbox_folder: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    # 新手教程是否已完成；NULL = 老用户（升级前注册的，不自动弹教程，可在设置里重看）。
    # 新注册的账号（含第三方登录）在创建时显式置 False，登录后自动弹一次
    tutorial_done: Mapped[bool | None] = mapped_column(Boolean, nullable=True)


class AudioPref(Base):
    """每首歌（音频节点）的歌词来源偏好。

    mode: auto=按优先级（音频自带→在线搜索→无） / song=指定在线歌曲 /
          custom=自定义歌词文本 / none=不显示歌词。
    """

    __tablename__ = "audio_prefs"

    node_id: Mapped[int] = mapped_column(ForeignKey("nodes.id", ondelete="CASCADE"), primary_key=True)
    mode: Mapped[str] = mapped_column(String(8), nullable=False, default="auto")
    # 歌词来源（netease / lyriclib）：song_id 只在对应来源里有效
    provider: Mapped[str] = mapped_column(String(16), nullable=False, default="")
    song_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    song_title: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    song_artist: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    custom_lyrics: Mapped[str | None] = mapped_column(Text, nullable=True)


class Blob(Base):
    """内容寻址存储：同 sha256 只落一份盘，天然去重与秒传。"""

    __tablename__ = "blobs"

    sha256: Mapped[str] = mapped_column(String(64), primary_key=True)
    size: Mapped[int] = mapped_column(BigInteger, nullable=False)
    ref_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)


class Node(Base):
    """统一节点树：文件夹与文件同表，移动/改名/软删都是单行 UPDATE。"""

    __tablename__ = "nodes"

    id: Mapped[int] = mapped_column(AutoPK, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    parent_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)  # NULL = 用户根目录
    type: Mapped[str] = mapped_column(String(6), nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    blob_sha256: Mapped[str | None] = mapped_column(ForeignKey("blobs.sha256"), nullable=True)
    size: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    mime: Mapped[str | None] = mapped_column(String(127), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    restore_parent_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    # 快传专用文件：不占用户配额、不出现在「我的文件」/搜索/WebDAV 里，
    # 只由对应的取件码引用；过期后由清理任务连 blob 一起回收
    quick_owned: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # 站内快传的待接收副本：指向 quick_transfers.id。
    # 非空 = 还躺在暂存区，接收方只能在「快传」里预览；同意后清空并搬进「我的文件」
    pending_send_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    __table_args__ = (
        CheckConstraint("type IN ('folder', 'file')", name="ck_nodes_type"),
        Index("idx_node_parent", "user_id", "parent_id", "deleted_at"),
        Index("idx_node_search", "user_id", "deleted_at", "name"),
        Index("idx_node_trash", "user_id", "deleted_at"),
        Index("idx_node_blob", "blob_sha256"),
    )


class NodeVersion(Base):
    """文件历史版本：同名覆盖（WebDAV PUT 等）前保留旧内容，供预览/下载/恢复。

    版本与节点同样引用 blob（ref_count 保持正确），节点彻底删除时一起释放；
    每个节点只保留最近 VERSION_LIMIT 个版本，更旧的自动淘汰并释放引用。
    """

    __tablename__ = "node_versions"

    id: Mapped[int] = mapped_column(AutoPK, primary_key=True, autoincrement=True)
    node_id: Mapped[int] = mapped_column(
        ForeignKey("nodes.id", ondelete="CASCADE"), nullable=False, index=True
    )
    user_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    size: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    mime: Mapped[str | None] = mapped_column(String(127), nullable=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)

    __table_args__ = (Index("idx_node_version_node", "node_id", "id"),)


class DavTombstone(Base):
    """WebDAV sync-collection 的永久删除墓碑（彻底 purge 后仍能增量通知客户端删除）。"""

    __tablename__ = "dav_tombstones"

    id: Mapped[int] = mapped_column(AutoPK, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    path: Mapped[str] = mapped_column(String(1024), nullable=False, default="")
    is_dir: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    deleted_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)

    __table_args__ = (Index("idx_dav_tombstone_user", "user_id", "deleted_at"),)


class FolderCollaborator(Base):
    """协作共享文件夹成员：folder_id 仍属于 owner，成员按 read/write 权限访问子树。"""

    __tablename__ = "folder_collaborators"

    id: Mapped[int] = mapped_column(AutoPK, primary_key=True, autoincrement=True)
    folder_id: Mapped[int] = mapped_column(
        ForeignKey("nodes.id", ondelete="CASCADE"), nullable=False, index=True
    )
    owner_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    user_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    permission: Mapped[str] = mapped_column(String(8), nullable=False, default="read")
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)

    __table_args__ = (
        UniqueConstraint("folder_id", "user_id", name="uq_folder_collab"),
        Index("idx_folder_collab_user", "user_id", "folder_id"),
    )


class NodePermission(Base):
    """单文件粒度协作授权：owner 直接把某个文件按 read/write 授权给指定用户。"""

    __tablename__ = "node_permissions"

    id: Mapped[int] = mapped_column(AutoPK, primary_key=True, autoincrement=True)
    node_id: Mapped[int] = mapped_column(
        ForeignKey("nodes.id", ondelete="CASCADE"), nullable=False, index=True
    )
    owner_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    user_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    permission: Mapped[str] = mapped_column(String(8), nullable=False, default="read")
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)

    __table_args__ = (
        UniqueConstraint("node_id", "user_id", name="uq_node_permission"),
        Index("idx_node_permission_user", "user_id", "node_id"),
    )


class UploadSession(Base):
    __tablename__ = "upload_sessions"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    filename: Mapped[str] = mapped_column(String(255), nullable=False)
    size: Mapped[int] = mapped_column(BigInteger, nullable=False)
    mime: Mapped[str | None] = mapped_column(String(127), nullable=True)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    target_node_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    chunk_size: Mapped[int] = mapped_column(Integer, nullable=False)
    total_chunks: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(10), nullable=False, default="uploading")
    # 快传上传：完成时建的节点标 quick_owned，不占配额
    quick_owned: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)

    __table_args__ = (
        CheckConstraint("status IN ('uploading', 'completed', 'aborted')", name="ck_sess_status"),
        Index("idx_sess_user", "user_id", "status"),
    )


class UploadChunk(Base):
    __tablename__ = "upload_chunks"

    session_id: Mapped[str] = mapped_column(
        ForeignKey("upload_sessions.id", ondelete="CASCADE"), primary_key=True
    )
    chunk_index: Mapped[int] = mapped_column(Integer, primary_key=True)
    size: Mapped[int] = mapped_column(Integer, nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)


class UploadReservation(Base):
    """直传（``/api/nodes/upload``）的临时配额预留。

    单次 PUT 没有 UploadSession 可挂，但并发请求各自读旧 used_bytes 会一起放行。
    预留行按用户记一笔「正在写入」的字节数，所有配额检查都把它算进来；
    正常结束/失败时删除，进程崩了由 TTL + 后台清理兜底。
    """

    __tablename__ = "upload_reservations"

    token: Mapped[str] = mapped_column(String(32), primary_key=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    size: Mapped[int] = mapped_column(BigInteger, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)


class Share(Base):
    __tablename__ = "shares"

    id: Mapped[int] = mapped_column(AutoPK, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    # 单节点分享就是这一项；合集分享存第一项（保持旧逻辑可用），全集见 node_ids
    node_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    # 合集分享的根节点 id 数组（JSON）；NULL 表示单节点分享
    node_ids: Mapped[str | None] = mapped_column(Text, nullable=True)
    token: Mapped[str] = mapped_column(String(43), unique=True, nullable=False, index=True)
    extract_code: Mapped[str | None] = mapped_column(String(255), nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    max_downloads: Mapped[int | None] = mapped_column(Integer, nullable=True)
    download_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    revoked: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    __table_args__ = (Index("idx_share_user", "user_id", "created_at"),)


class ShareReport(Base):
    """分享举报：审核对象是分享链接，同时记录文件哈希与首次被举报时的文件名。"""

    __tablename__ = "share_reports"

    id: Mapped[int] = mapped_column(AutoPK, primary_key=True, autoincrement=True)
    share_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    # 来自快传取件码的举报：记 quick_transfers.id，此时 share_id 为 0（没有分享记录）
    quick_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True, index=True)
    token: Mapped[str] = mapped_column(String(43), nullable=False)
    # 单文件分享记录文件哈希；文件夹分享为 NULL（审核通过只撤销该分享）
    blob_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    first_name: Mapped[str] = mapped_column(String(255), nullable=False)
    size: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    is_folder: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    reason: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    reporter_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    reporter_ip: Mapped[str | None] = mapped_column(String(45), nullable=True)
    status: Mapped[str] = mapped_column(String(8), nullable=False, default="pending", index=True)
    handled_by: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    handled_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)

    __table_args__ = (Index("idx_report_status", "status", "created_at"),)


class QuickPickupItem(Base):
    """取件码里的单个文件：各自有有效期与下载次数。

    历史上取件码是一组文件共用一个有效期/次数（quick_transfers.expires_at / max_uses），
    为了兼容，没有对应 item 行的老记录仍按那两列读。
    """

    __tablename__ = "quick_pickup_items"

    id: Mapped[int] = mapped_column(AutoPK, primary_key=True, autoincrement=True)
    quick_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    node_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    max_uses: Mapped[int | None] = mapped_column(Integer, nullable=True)
    uses: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)

    __table_args__ = (Index("idx_qpi_quick", "quick_id"),)


class BlockedBlob(Base):
    """被拉黑的文件哈希：禁止分享（创建/公开访问/转存），不删除文件本体。"""

    __tablename__ = "blocked_blobs"

    sha256: Mapped[str] = mapped_column(String(64), primary_key=True)
    reason: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    blocked_by: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)


class QuickTransfer(Base):
    """快传：一张表装三种形态，靠 kind 区分。

    - drop   扫码直传：token 是手机端的凭据，target_id 是上传落地目录，uses 记已收文件数
    - send   站内快传：owner_id 发送者、peer_id 接收者，node_ids 是接收方那边的待接收副本
    - pickup 免登录取件码：code 是 6 位口令，node_ids 是要交付的文件，uses 记下载次数
    """

    __tablename__ = "quick_transfers"

    id: Mapped[int] = mapped_column(AutoPK, primary_key=True, autoincrement=True)
    kind: Mapped[str] = mapped_column(String(8), nullable=False)
    owner_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    # send 的接收者 / drop 无 / pickup 无
    peer_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True, index=True)
    # drop 的目标目录
    target_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    token: Mapped[str] = mapped_column(String(43), unique=True, nullable=False, index=True)
    # pickup 的取件码（明文：它就是访问凭据本身，等同短口令，靠限流防枚举）
    code: Mapped[str | None] = mapped_column(String(12), nullable=True, index=True)
    # JSON 数组：pickup 的交付文件 / send 待接收或已存入的顶层节点
    node_ids: Mapped[str | None] = mapped_column(Text, nullable=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    size: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    message: Mapped[str | None] = mapped_column(String(200), nullable=True)
    # send：接收方是否已读
    seen: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # send 的接收状态：pending 待接收 / accepted 已存入 / rejected 已拒绝 / expired 已过期
    send_status: Mapped[str] = mapped_column(String(10), nullable=False, default="pending")
    # 接收方做出决定的时间（同意 / 拒绝）
    decided_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # 发送方是否已经看到接收结果（被拒绝时前端提示一次）；默认 True = 无需提示
    result_seen: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    uses: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    max_uses: Mapped[int | None] = mapped_column(Integer, nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    revoked: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)

    __table_args__ = (
        CheckConstraint("kind IN ('drop', 'send', 'pickup')", name="ck_quick_kind"),
        Index("idx_quick_owner", "owner_id", "kind", "created_at"),
        Index("idx_quick_peer", "peer_id", "kind", "created_at"),
    )


class AiChatSession(Base):
    """一段被保存下来的看板娘对话（历史记录）。"""

    __tablename__ = "ai_chat_sessions"

    id: Mapped[int] = mapped_column(AutoPK, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    # 标题 = 第一句提问的截断；换标题只在这张表改，消息本体不动
    title: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)

    __table_args__ = (Index("idx_ais_user", "user_id", "updated_at"),)


class AiChatMessage(Base):
    """历史对话里的一条消息。images 是前端压好尺寸的 data URL 的 JSON 数组。

    MySQL 的 TEXT 只有 64KB，一张 1024px 的 jpeg data URL 就能超，
    所以正文与图片列在 MySQL 上用 MEDIUMTEXT（SQLite 的 TEXT 本来就不限长）。
    """

    __tablename__ = "ai_chat_messages"

    id: Mapped[int] = mapped_column(AutoPK, primary_key=True, autoincrement=True)
    session_id: Mapped[int] = mapped_column(
        ForeignKey("ai_chat_sessions.id", ondelete="CASCADE"), nullable=False
    )
    role: Mapped[str] = mapped_column(String(9), nullable=False)
    content: Mapped[str] = mapped_column(
        Text().with_variant(MEDIUMTEXT(), "mysql"), nullable=False, default=""
    )
    # JSON 数组文本（["data:image/jpeg;base64,..."]）；空串 = 没带图
    images: Mapped[str | None] = mapped_column(
        Text().with_variant(MEDIUMTEXT(), "mysql"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)

    __table_args__ = (
        CheckConstraint("role IN ('user', 'assistant')", name="ck_aim_role"),
        Index("idx_aim_session", "session_id", "id"),
    )


class Feedback(Base):
    """用户意见反馈：建议 / 问题 / 其他，管理员在后台标记处理。"""

    __tablename__ = "feedback"

    id: Mapped[int] = mapped_column(AutoPK, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    kind: Mapped[str] = mapped_column(String(16), nullable=False, default="suggestion")
    title: Mapped[str] = mapped_column(String(120), nullable=False, default="")
    content: Mapped[str] = mapped_column(Text, nullable=False)
    contact: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    # 0 待处理，1 已处理
    status: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=0, index=True)
    handled_by: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    handled_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)

    __table_args__ = (Index("idx_feedback_status", "status", "created_at"),)


class QuotaRequest(Base):
    """用户扩容申请：填写期望增加的容量与理由，管理员在后台审批。"""

    __tablename__ = "quota_requests"

    id: Mapped[int] = mapped_column(AutoPK, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    requested_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    reason: Mapped[str] = mapped_column(String(500), nullable=False)
    # pending / approved / rejected
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    approved_bytes: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    reply: Mapped[str | None] = mapped_column(String(500), nullable=True)
    handled_by: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    handled_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)

    __table_args__ = (
        Index("idx_quota_req_user", "user_id", "created_at"),
        Index("idx_quota_req_status", "status", "created_at"),
    )


class QuotaGrant(Base):
    """一次额外的配额授予（任务奖励 / 限时空间）。

    ``expires_at`` 为 NULL 表示永久；到期后由后台任务（以及配额锁懒检查）
    把状态改成 expired 并从 users.bonus_quota_bytes 中扣回。
    """

    __tablename__ = "quota_grants"

    id: Mapped[int] = mapped_column(AutoPK, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    bytes: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # active / expired
    status: Mapped[str] = mapped_column(String(12), nullable=False, default="active")
    source_type: Mapped[str] = mapped_column(String(16), nullable=False, default="task")
    source_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    expired_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    __table_args__ = (
        Index("idx_quota_grant_user", "user_id"),
        Index("idx_quota_grant_status", "status", "expires_at"),
    )


class Task(Base):
    """管理员配置的扩容任务：完成条件、奖励、时效、周期与有效期都可编辑。"""

    __tablename__ = "tasks"

    id: Mapped[int] = mapped_column(AutoPK, primary_key=True, autoincrement=True)
    title: Mapped[str] = mapped_column(String(120), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    # checkin / upload / share / profile / reading / manual / simple
    task_type: Mapped[str] = mapped_column(String(24), nullable=False, default="simple")
    # 条件参数（JSON）；物理列名避开 MySQL 保留字 CONDITION
    condition: Mapped[dict] = mapped_column("condition_json", JSON, nullable=False, default=dict)
    reward_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    # 0 = 永久；>0 = 完成/通过后多少天内有效
    reward_expire_days: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # once / daily / weekly / unlimited
    repeat_type: Mapped[str] = mapped_column(String(12), nullable=False, default="once")
    starts_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    ends_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_by: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)

    __table_args__ = (Index("idx_task_enabled", "enabled", "sort_order"),)


class TaskCompletion(Base):
    """用户的任务进度 / 提交 / 完成记录；每个周期一行。"""

    __tablename__ = "task_completions"

    id: Mapped[int] = mapped_column(AutoPK, primary_key=True, autoincrement=True)
    task_id: Mapped[int] = mapped_column(
        ForeignKey("tasks.id", ondelete="CASCADE"), nullable=False
    )
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    period_key: Mapped[str] = mapped_column(String(16), nullable=False, default="")
    # in_progress / pending / completed / rejected
    status: Mapped[str] = mapped_column(String(12), nullable=False, default="in_progress")
    progress: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    proof_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    reply: Mapped[str | None] = mapped_column(String(500), nullable=True)
    # 完成时快照任务奖励，之后编辑/删除任务不影响已发奖励
    reward_bytes: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    reward_expire_days: Mapped[int | None] = mapped_column(Integer, nullable=True)
    grant_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    reviewed_by: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    __table_args__ = (
        UniqueConstraint("task_id", "user_id", "period_key", name="uq_task_completion_cycle"),
        Index("idx_task_comp_user", "user_id", "created_at"),
        Index("idx_task_comp_status", "status", "created_at"),
    )


class BanAppeal(Base):
    """封禁申诉：被ban的用户提交，管理员在后台通过/驳回。"""

    __tablename__ = "ban_appeals"

    id: Mapped[int] = mapped_column(AutoPK, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    message: Mapped[str] = mapped_column(String(1000), nullable=False)
    # pending / approved / rejected
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending", index=True)
    # 申诉当时的封禁快照：解封后原因会被清空，这里留个底
    ban_reason: Mapped[str | None] = mapped_column(String(200), nullable=True)
    ban_until: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    reply: Mapped[str | None] = mapped_column(String(200), nullable=True)
    handled_by: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    handled_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)

    __table_args__ = (Index("idx_appeal_user", "user_id", "created_at"),)


class AppealAttachment(Base):
    """封禁申诉的附件：内容寻址，和网盘共用同一份 blob（同哈希不重复占盘）。

    ``appeal_id`` 为 NULL = 还没随申诉提交的暂存附件：用户选好文件但还没点提交、
    或提交前又删掉了。清理任务按 ``created_at`` 回收，避免被 ban 账号长期占盘。

    ``kind`` 是上传时按入口分好的三类（image / video / file），决定审核页怎么展示；
    下载时的 MIME 按扩展名重算，不信任这里或客户端声明的类型。
    """

    __tablename__ = "appeal_attachments"

    id: Mapped[int] = mapped_column(AutoPK, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    # NULL = 暂存（还没绑定到申诉）
    appeal_id: Mapped[int | None] = mapped_column(
        ForeignKey("ban_appeals.id", ondelete="CASCADE"), nullable=True, index=True
    )
    sha256: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    size: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    # image / video / file
    kind: Mapped[str] = mapped_column(String(8), nullable=False, default="file")
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)

    __table_args__ = (Index("idx_appeal_attach_user", "user_id", "appeal_id"),)


class AuditLog(Base):
    __tablename__ = "audit_logs"
    id: Mapped[int] = mapped_column(AutoPK, primary_key=True, autoincrement=True)
    user_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    # 后台管理员操作写 admin_id；普通用户操作写 user_id；旧管理员日志两者历史语义兼容
    admin_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    action: Mapped[str] = mapped_column(String(32), nullable=False)
    detail: Mapped[str | None] = mapped_column(Text, nullable=True)
    ip: Mapped[str | None] = mapped_column(String(45), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)

    __table_args__ = (
        Index("idx_log_user", "user_id", "created_at"),
        Index("idx_log_admin", "admin_id", "created_at"),
        Index("idx_log_action", "action", "created_at"),
    )


class SystemSetting(Base):
    __tablename__ = "system_settings"

    k: Mapped[str] = mapped_column(String(64), primary_key=True)
    v: Mapped[str] = mapped_column(Text, nullable=False)


class Friendship(Base):
    """好友关系：一行代表一对用户，requester 发起、addressee 接收。

    status=pending 时是「待处理的好友申请」；accepted 就是好友。
    拒绝直接删行（不保留黑历史），这样同一对用户以后还能再加。
    """

    __tablename__ = "friendships"

    id: Mapped[int] = mapped_column(AutoPK, primary_key=True, autoincrement=True)
    requester_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    addressee_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    # pending / accepted
    status: Mapped[str] = mapped_column(String(12), nullable=False, default="pending")
    # 申请附言（可选，最多 120 字）
    message: Mapped[str] = mapped_column(String(120), nullable=False, default="")
    # 双方各自给对方起的备注：方向性数据，一人一列（我写的备注别人看不见）
    requester_alias: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    addressee_alias: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)

    __table_args__ = (
        UniqueConstraint("requester_id", "addressee_id", name="uq_friend_pair"),
        Index("idx_friend_addressee", "addressee_id", "status"),
    )


class ChatConversation(Base):
    """会话：单聊与群聊同表，kind 区分。

    - direct：两人一对一。direct_key 存「小 id-大 id」，唯一索引保证同一对只建一次
    - group：群聊。title 是群名，owner_id 是群主（可以邀请/移除成员）

    单聊的标题、头像都不落库：取对方的昵称与头像，改了名这里自动跟着变。
    """

    __tablename__ = "chat_conversations"

    id: Mapped[int] = mapped_column(AutoPK, primary_key=True, autoincrement=True)
    kind: Mapped[str] = mapped_column(String(8), nullable=False, default="direct")
    title: Mapped[str] = mapped_column(String(60), nullable=False, default="")
    owner_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    # 群资料（单聊不用）：头像文件名（storage/groups/）、群简介、是否公开可搜
    avatar: Mapped[str | None] = mapped_column(String(64), nullable=True)
    description: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    is_public: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # 群号：纯数字定长串，加群/搜索用（唯一）；老群补列后为 NULL，首次分享时补发
    group_no: Mapped[str | None] = mapped_column(String(12), unique=True, nullable=True)
    # 群分享链接的随机标识，可重置；NULL = 链接已关闭
    share_token: Mapped[str | None] = mapped_column(String(24), nullable=True)
    # 群文件已用字节（上传累加、删除扣减），用于群配额判断
    file_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    # 单聊去重键："12-15"（小的 id 在前）；群聊为 NULL（唯一索引允许多个 NULL）
    direct_key: Mapped[str | None] = mapped_column(String(40), nullable=True, unique=True)
    # 列表页最后一条消息的冗余，省一次 N+1 查询；消息被撤回时只改 body，不改指针
    last_message_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    last_message_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)

    __table_args__ = (
        CheckConstraint("kind IN ('direct', 'group')", name="ck_conv_kind"),
        Index("idx_conv_updated", "updated_at"),
    )


class ChatMember(Base):
    """会话成员。last_read_id 记到「哪条消息已读」，未读数按它之后的消息数算。"""

    __tablename__ = "chat_members"

    conversation_id: Mapped[int] = mapped_column(
        ForeignKey("chat_conversations.id", ondelete="CASCADE"), primary_key=True
    )
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    role: Mapped[str] = mapped_column(String(8), nullable=False, default="member")
    last_read_id: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    joined_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    # 「清空聊天记录」的边界：这个 id（含）之前的历史对我不可见，对方的聊天不受影响。
    # 用 id 而不是时间戳，避免同一毫秒内的两条消息被误伤。
    cleared_id: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    # 「删除聊天」：只对我隐藏会话，别人照旧。对方再发新消息时自动恢复显示。
    hidden_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # 群管理员：非空即已被群主设为管理员。不复用 role，避免给老库改 CHECK 约束
    admin_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # 禁言截止时间：NULL = 正常；到点自动失效，不需要定时任务去解（发消息时比一次时间就行）
    mute_until: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # 退群用软标记？不：直接删行。历史消息仍在，sender_id 由消息表自己记着
    __table_args__ = (
        CheckConstraint("role IN ('owner', 'member')", name="ck_member_role"),
        Index("idx_member_user", "user_id"),
    )


class ChatMessage(Base):
    """一条聊天消息。

    kind：
    - text    正文在 body
    - image   图片消息，payload 存 {name,width,height,size}，走 /api/chat/media
    - sticker 表情包，payload 存 {name,stickerId}
    - file    网盘文件/文件夹，payload 存 {nodes:[{id,name,size,mime,icon}],count,size}
    - system  系统提示（建群、入群、退群），正文在 body

    撤回不删行：置 recalled_at 并清空 body/payload，前端显示「已撤回」。
    举报要留证据，所以举报时把当时的内容快照抄进 chat_reports.snapshot。
    """

    __tablename__ = "chat_messages"

    id: Mapped[int] = mapped_column(AutoPK, primary_key=True, autoincrement=True)
    conversation_id: Mapped[int] = mapped_column(
        ForeignKey("chat_conversations.id", ondelete="CASCADE"), nullable=False
    )
    sender_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    kind: Mapped[str] = mapped_column(String(8), nullable=False, default="text")
    body: Mapped[str] = mapped_column(
        Text().with_variant(MEDIUMTEXT(), "mysql"), nullable=False, default=""
    )
    # JSON 文本；结构见类注释
    payload: Mapped[str | None] = mapped_column(
        Text().with_variant(MEDIUMTEXT(), "mysql"), nullable=True
    )
    # 转发来源（原消息 id），只做溯源展示
    forwarded_from: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    # 引用回复：被引用的消息 id（同一会话内）。只存 id 不存快照，
    # 这样对方撤回后引用块会自动显示「已撤回」，改备注也能跟着变。
    reply_to: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    recalled_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)

    __table_args__ = (
        CheckConstraint(
            "kind IN ('text', 'image', 'file', 'sticker', 'system')", name="ck_msg_kind"
        ),
        Index("idx_msg_conv", "conversation_id", "id"),
        Index("idx_msg_sender", "sender_id", "created_at"),
    )


class Sticker(Base):
    """个人表情包：每人最多 N 张（N 由后台设置，默认 100）。

    文件单独存在 storage/chat/ 下（不进 blob 表、不占配额）：表情包是几百 KB 的小图，
    走 blob 的内容寻址没有收益，反而让「删表情」要小心引用计数。
    """

    __tablename__ = "stickers"

    id: Mapped[int] = mapped_column(AutoPK, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    name: Mapped[str] = mapped_column(String(40), nullable=False, default="")
    file: Mapped[str] = mapped_column(String(80), nullable=False)
    size: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # 归一化后字节的 sha256：判断「这张表情是不是已经在我的表情里了」。
    # 老库补列后为 NULL，用到时按文件内容回填一次。
    hash: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)


class ChatMemberNote(Base):
    """群内备注：我在某个群里给某位成员起的名字。

    单独一张表而不是 ``chat_members.alias``：一个群里有 N 个成员，
    成员行只有一个 alias 列装不下「我给别人起的好几个备注」。
    与好友备注（``friendships.*_alias``）各管各的：群备注只在这个群生效，
    好友备注全局生效；同时存在时群备注优先。
    """

    __tablename__ = "chat_member_notes"

    conversation_id: Mapped[int] = mapped_column(
        ForeignKey("chat_conversations.id", ondelete="CASCADE"), primary_key=True
    )
    owner_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    target_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    alias: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)


class GroupFile(Base):
    """群文件：整个群共享的持久文件。

    与聊天里的「文件消息」不同：文件消息只快照元数据（回源到发送者的网盘），
    群文件是真正存下来的副本，成员随时能下载，发送者删了自己的文件也不影响。

    存放在 ``storage/groups/<conversation_id>/`` 下，不占个人配额，
    只计入 ``chat_conversations.file_bytes``（群配额，默认每群 10 GB，后台可调）。
    """

    __tablename__ = "group_files"

    id: Mapped[int] = mapped_column(AutoPK, primary_key=True, autoincrement=True)
    conversation_id: Mapped[int] = mapped_column(
        ForeignKey("chat_conversations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    uploader_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    # 落盘文件名：<随机 16 hex>.<后缀>，避免同名覆盖与路径穿越
    file: Mapped[str] = mapped_column(String(80), nullable=False)
    size: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    mime: Mapped[str] = mapped_column(String(120), nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)


class ChatBlock(Base):
    """拉黑：blocker 不再接收 blocked 的消息，也不接受对方的好友申请。

    单独一张表而不是往 ``friendships`` 加字段：拉黑时好友关系会被删掉，
    状态没地方存；而且「拉黑一个陌生人」在语义上也不需要先有好友关系。
    """

    __tablename__ = "chat_blocks"

    blocker_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    blocked_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)

    __table_args__ = (Index("idx_block_blocked", "blocked_id"),)


class ChatReport(Base):
    """聊天消息举报：审核对象是一条消息，snapshot 保留举报时看到的原文。"""

    __tablename__ = "chat_reports"

    id: Mapped[int] = mapped_column(AutoPK, primary_key=True, autoincrement=True)
    message_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    conversation_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    reporter_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    # 被举报的发送者
    target_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    reason: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    # 举报那一刻的消息内容（kind + 正文 + 文件名摘要），撤回也洗不掉
    snapshot: Mapped[str] = mapped_column(Text, nullable=False, default="")
    # pending / approved / rejected
    status: Mapped[str] = mapped_column(String(8), nullable=False, default="pending", index=True)
    handled_by: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    handled_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)

    __table_args__ = (
        CheckConstraint("status IN ('pending', 'approved', 'rejected')", name="ck_creport_status"),
        Index("idx_creport_status", "status", "created_at"),
    )


class AiAudit(Base):
    """AI 审核结果：每个审核对象只保留最新一次（target_type + target_id 唯一）。

    不往 share_reports / chat_reports / ban_appeals 里塞 AI 字段：
    - chat_reports.status 是 String(8) + CHECK，扩展状态会撞长度和约束；
    - 审核结果可能重跑，单独一表覆盖更新更简单。
    """

    __tablename__ = "ai_audits"

    id: Mapped[int] = mapped_column(AutoPK, primary_key=True, autoincrement=True)
    # report / chat / appeal
    target_type: Mapped[str] = mapped_column(String(8), nullable=False, index=True)
    target_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    # approve / reject / uncertain
    verdict: Mapped[str] = mapped_column(String(12), nullable=False, default="uncertain")
    # 给管理员看的判断依据
    reason: Mapped[str] = mapped_column(Text, nullable=False, default="")
    # 给用户看的回复（申诉/聊天举报通知用；留空回落到 reason）
    user_reply: Mapped[str] = mapped_column(String(500), nullable=False, default="")
    # 仅申诉：AI 建议的封禁天数（0 = 永久，NULL = 保持现有封禁时间）
    ban_days: Mapped[int | None] = mapped_column(Integer, nullable=True)
    confidence: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    model: Mapped[str] = mapped_column(String(120), nullable=False, default="")
    # 模型原始输出，解析失败时排查用
    raw: Mapped[str | None] = mapped_column(Text, nullable=True)
    applied: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    applied_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    applied_by: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    created_by: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=utcnow, onupdate=utcnow
    )

    __table_args__ = (
        UniqueConstraint("target_type", "target_id", name="uq_ai_audit_target"),
    )


class Notice(Base):
    """消息中心：一条通知只属于一个用户（管理员类通知在事件发生时按人展开）。

    设计取舍：不做「公告 + 已读回执」两表，直接按收件人落行。管理类事件量很小
    （举报/申诉/反馈），展开写反而让「已读」语义简单、查询不用 join。
    """

    __tablename__ = "notices"

    id: Mapped[int] = mapped_column(AutoPK, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    # report / appeal / feedback / friend_request / friend_accept / system
    kind: Mapped[str] = mapped_column(String(24), nullable=False, default="system")
    title: Mapped[str] = mapped_column(String(120), nullable=False)
    body: Mapped[str] = mapped_column(String(500), nullable=False, default="")
    # 前端路由，例如 #/admin/reports、#/friends
    link: Mapped[str] = mapped_column(String(160), nullable=False, default="")
    # 给谁看：user = 个人网盘的消息中心；admin = 管理后台的消息中心
    # （举报 / 申诉 / 反馈 / AI 审核这类管理待办只在后台显示，进网盘不打扰）
    scope: Mapped[str] = mapped_column(String(8), nullable=False, default="user", index=True)
    read_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)

    __table_args__ = (
        Index("idx_notice_user", "user_id", "id"),
        Index("idx_notice_scope", "user_id", "scope", "id"),
    )


class AdminAiSession(Base):
    """管理员个人看板娘对话历史（与普通用户的历史表分开，独立管理员 id）。"""

    __tablename__ = "admin_ai_sessions"

    id: Mapped[int] = mapped_column(AutoPK, primary_key=True, autoincrement=True)
    admin_id: Mapped[int] = mapped_column(
        ForeignKey("admin_accounts.id", ondelete="CASCADE"), nullable=False, index=True
    )
    title: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    messages: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)

    __table_args__ = (Index("idx_admin_ai_session", "admin_id", "updated_at"),)


class AdminNotice(Base):
    """管理后台独立消息中心：收件人是 AdminAccount，不占用普通用户通知表。"""

    __tablename__ = "admin_notices"

    id: Mapped[int] = mapped_column(AutoPK, primary_key=True, autoincrement=True)
    admin_id: Mapped[int] = mapped_column(
        ForeignKey("admin_accounts.id", ondelete="CASCADE"), nullable=False, index=True
    )
    kind: Mapped[str] = mapped_column(String(24), nullable=False, default="system")
    title: Mapped[str] = mapped_column(String(120), nullable=False)
    body: Mapped[str] = mapped_column(String(500), nullable=False, default="")
    link: Mapped[str] = mapped_column(String(160), nullable=False, default="")
    read_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)

    __table_args__ = (Index("idx_admin_notice", "admin_id", "id"),)


class RuntimeState(Base):
    """跨进程共享的短时运行态（验证码、challenge、限流、锁、租约、票据预算）。

    之前这些状态都在各模块的进程内存里：单实例够用，多实例时 A 进程签发的
    challenge / 验证码到 B 进程核验会直接失效，后台任务也会每个实例各跑一遍。
    落库后所有实例共享同一份状态；单实例仍默认走进程内存（见 shared_state.py），
    只有显式开启或多实例 MySQL 部署时才切到这张表。
    """

    __tablename__ = "runtime_state"

    name: Mapped[str] = mapped_column(String(191), primary_key=True)
    value: Mapped[str] = mapped_column(
        Text().with_variant(MEDIUMTEXT(), "mysql"), nullable=False, default=""
    )
    num: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    expires_at: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)

    __table_args__ = (Index("idx_runtime_state_exp", "expires_at"),)


class BackgroundJob(Base):
    """持久化后台任务队列（多实例原子认领 + 租约 + 重试 + 指标）。

    大账号注销等重操作不再占着 HTTP 请求同步删几万行；任务写库后由任意
    实例的 worker 用条件 UPDATE 原子认领，宕机靠 lease_until 过期回收重试。
    """

    __tablename__ = "background_jobs"

    id: Mapped[int] = mapped_column(AutoPK, primary_key=True, autoincrement=True)
    kind: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    payload: Mapped[str] = mapped_column(
        Text().with_variant(MEDIUMTEXT(), "mysql"), nullable=False, default=""
    )
    # pending / running / done / failed
    status: Mapped[str] = mapped_column(String(12), nullable=False, default="pending", index=True)
    # 数值越大越先被认领（高优先级先调度；允许负值/默认普通 0）
    priority: Mapped[int] = mapped_column(Integer, nullable=False, default=0, index=True)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=3)
    run_after: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    lease_owner: Mapped[str] = mapped_column(String(80), nullable=False, default="")
    lease_until: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    result: Mapped[str | None] = mapped_column(
        Text().with_variant(MEDIUMTEXT(), "mysql"), nullable=True
    )
    last_error: Mapped[str] = mapped_column(String(500), nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    __table_args__ = (
        Index("idx_job_claim", "status", "priority", "run_after", "id"),
        Index("idx_job_kind_status", "kind", "status"),
    )


class AdminAccount(Base):
    """管理后台独立账号：用户名/密码空间与 users 完全分开。"""

    __tablename__ = "admin_accounts"

    id: Mapped[int] = mapped_column(AutoPK, primary_key=True, autoincrement=True)
    username: Mapped[str] = mapped_column(String(32), unique=True, nullable=False, index=True)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    display_name: Mapped[str | None] = mapped_column(String(32), nullable=True)
    bio: Mapped[str | None] = mapped_column(String(200), nullable=True)
    avatar: Mapped[str | None] = mapped_column(String(64), nullable=True)
    is_super: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    disabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # 普通管理员逐项权限覆盖：{"users.ban": false, ...}；超管全权限忽略此字段
    permission_overrides: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    token_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    # 旧版 users 管理员迁移来源；普通新站长可为空
    legacy_user_id: Mapped[int | None] = mapped_column(BigInteger, unique=True, nullable=True)
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)

    @property
    def role(self) -> int:
        return 1 if self.is_super else 0


class AdminSession(Base):
    """管理后台独立会话（与普通用户的 login_sessions 分开）。"""

    __tablename__ = "admin_sessions"

    id: Mapped[int] = mapped_column(AutoPK, primary_key=True, autoincrement=True)
    admin_id: Mapped[int] = mapped_column(
        ForeignKey("admin_accounts.id", ondelete="CASCADE"), nullable=False, index=True
    )
    sid: Mapped[str] = mapped_column(String(24), unique=True, nullable=False)
    device: Mapped[str] = mapped_column(String(120), nullable=False, default="")
    ua: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    ip: Mapped[str] = mapped_column(String(45), nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class AdminSettings(Base):
    """管理员个人设置：仅外观 + 看板娘偏好，独立于普通用户 user_settings。"""

    __tablename__ = "admin_settings"

    admin_id: Mapped[int] = mapped_column(
        ForeignKey("admin_accounts.id", ondelete="CASCADE"), primary_key=True
    )
    theme_mode: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=2)
    accent_color: Mapped[str] = mapped_column(String(16), nullable=False, default="#c084fc")
    accent_style: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    wallpaper: Mapped[str] = mapped_column(String(64), nullable=False, default="sakura")
    background_image: Mapped[str | None] = mapped_column(String(64), nullable=True)
    wallpaper_custom: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    accent_custom: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    theme_style: Mapped[str] = mapped_column(String(24), nullable=False, default="classic")
    theme_style_custom: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    font_scale: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=100)
    font_scale_custom: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    surface_opacity: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    language: Mapped[str | None] = mapped_column(String(16), nullable=True)
    mascot: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    ai_config: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    ai_memories: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)


class AdminMigrationState(Base):
    """旧版后台升级适配状态（单行 id=1）。"""

    __tablename__ = "admin_migration_state"

    id: Mapped[int] = mapped_column(SmallInteger, primary_key=True, default=1)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    target_version: Mapped[str] = mapped_column(String(24), nullable=False, default="")
    backup_path: Mapped[str | None] = mapped_column(String(512), nullable=True)
    backup_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    completed_by_admin_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    last_error: Mapped[str | None] = mapped_column(String(500), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)


class AdminMigrationCandidate(Base):
    """旧版 users 管理员候选快照与迁移决策。"""

    __tablename__ = "admin_migration_candidates"

    id: Mapped[int] = mapped_column(AutoPK, primary_key=True, autoincrement=True)
    source_user_id: Mapped[int] = mapped_column(BigInteger, unique=True, nullable=False)
    username: Mapped[str] = mapped_column(String(32), nullable=False)
    display_name: Mapped[str | None] = mapped_column(String(32), nullable=True)
    legacy_role: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=0)
    legacy_is_super: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    default_decision: Mapped[str] = mapped_column(String(12), nullable=False, default="admin")
    final_decision: Mapped[str | None] = mapped_column(String(12), nullable=True)
    admin_id: Mapped[int | None] = mapped_column(
        ForeignKey("admin_accounts.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
