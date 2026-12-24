"""请求/响应模型。

约定：JSON 一律 camelCase（前端习惯），Python 内部一律 snake_case。
通过 alias_generator + populate_by_name 双向兼容，避免手写映射。
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field
from pydantic.alias_generators import to_camel


class CamelModel(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)


class RegisterIn(CamelModel):
    username: str = Field(min_length=4, max_length=32)
    password: str = Field(min_length=8, max_length=128)
    # 邮件服务就绪时邮箱必填且必须带验证码；未就绪时沿用「可选、不验证」的老行为
    email: str | None = Field(default=None, max_length=254)
    email_code: str = Field(default="", max_length=16)
    captcha_id: str = Field(default="", max_length=64)
    captcha: str = Field(default="", max_length=16)
    # 外部人机验证（reCAPTCHA / Turnstile）的一次性 token；内置图形码留空
    captcha_token: str = Field(default="", max_length=4096)
    # 必须显式同意《用户协议》与《隐私政策》：前端勾选后传 true，接口层也挡一次
    agree: bool = Field(default=False)


class LoginIn(CamelModel):
    # 账号：用户名或邮箱，服务端都能认
    username: str = Field(min_length=1, max_length=254)
    password: str = Field(min_length=1, max_length=128)
    captcha_id: str = Field(default="", max_length=64)
    captcha: str = Field(default="", max_length=16)
    # 外部人机验证（reCAPTCHA / Turnstile）的一次性 token；内置图形码留空
    captcha_token: str = Field(default="", max_length=4096)


class EmailCodeIn(CamelModel):
    """申请邮箱验证码（匿名场景）。登录态场景用 MeEmailCodeIn。"""

    scene: Literal["register", "reset"]
    target: str = Field(min_length=1, max_length=254)
    # 前端生成的设备标识，仅用于「同一设备」限流，不涉及隐私
    device: str = Field(default="", max_length=64)


class MeEmailCodeIn(CamelModel):
    """登录态申请验证码。

    除 ``bind`` 外都不读 ``target``：服务端按当前账号绑定的邮箱发码，
    免得前端指定收件人（那等于给攻击者一个改收件地址的入口）。
    """

    scene: Literal["bind", "password", "twofactor", "delete"]
    # 仅 bind 用：要绑定的新邮箱
    target: str = Field(default="", max_length=254)
    # bind / delete 用：都属于敏感操作，先验一次账户密码
    password: str = Field(default="", max_length=128)
    device: str = Field(default="", max_length=64)


class EmailVerifyIn(CamelModel):
    scene: Literal["register", "bind", "reset"]
    target: str = Field(min_length=1, max_length=254)
    code: str = Field(min_length=1, max_length=16)


class ForgotStartIn(CamelModel):
    # 用户名或邮箱
    account: str = Field(min_length=1, max_length=254)


class ForgotCheckIn(CamelModel):
    """用用户名重置密码：邮箱必须验证过，且要邮箱验证码。

    第一次不带 code：服务端往绑定邮箱发码；第二次带 code 才换重置令牌。
    """

    account: str = Field(min_length=1, max_length=254)
    email: str = Field(min_length=1, max_length=254)
    code: str | None = Field(default=None, max_length=16)


class ResetPasswordIn(CamelModel):
    token: str = Field(min_length=8, max_length=512)
    password: str = Field(min_length=8, max_length=128)


class EmailBindIn(CamelModel):
    email: str = Field(min_length=3, max_length=254)
    # 邮件服务就绪时必填：发给这个新邮箱的验证码
    code: str = Field(default="", max_length=16)
    # 绑定/换绑邮箱必须重新证明知道账户密码（会话被盗时不能直接换邮箱）
    password: str = Field(default="", max_length=128)


class PasswordIn(CamelModel):
    old_password: str = Field(min_length=1, max_length=128)
    new_password: str = Field(min_length=8, max_length=128)
    # 绑定并验证过邮箱时必填；否则降级为「旧密码 + 图形验证码」
    email_code: str = Field(default="", max_length=16)
    captcha_id: str = Field(default="", max_length=64)
    captcha: str = Field(default="", max_length=16)
    # 外部人机验证（reCAPTCHA / Turnstile）的一次性 token；内置图形码留空
    captcha_token: str = Field(default="", max_length=4096)


class PasswordInitIn(CamelModel):
    """第三方自动建号后的首次补设密码：不需要旧密码。"""

    password: str = Field(min_length=8, max_length=128)


class TwoFactorIn(CamelModel):
    """开启/关闭两步验证：密码必填，另需邮箱验证码或图形验证码之一。"""

    enabled: bool
    password: str = Field(min_length=1, max_length=128)
    email_code: str = Field(default="", max_length=16)
    captcha_id: str = Field(default="", max_length=64)
    captcha: str = Field(default="", max_length=16)
    # 外部人机验证（reCAPTCHA / Turnstile）的一次性 token；内置图形码留空
    captcha_token: str = Field(default="", max_length=4096)


class TwoFactorTicketIn(CamelModel):
    """登录第二步：手上只有 pending 票据，没有会话。"""

    ticket: str = Field(min_length=8, max_length=512)


class TwoFactorEmailVerifyIn(CamelModel):
    ticket: str = Field(min_length=8, max_length=512)
    code: str = Field(min_length=1, max_length=16)


class PasskeyAuthIn(CamelModel):
    """添加通行密钥前确认身份：密码与邮箱验证码二选一，恰好一个非空。"""

    password: str = Field(default="", max_length=128)
    email_code: str = Field(default="", max_length=16)
    label: str = Field(default="", max_length=40)


class PasskeyCreateIn(CamelModel):
    nonce: str = Field(min_length=8, max_length=64)
    credential: dict
    label: str = Field(default="", max_length=40)


class PasskeyAssertIn(CamelModel):
    ticket: str = Field(min_length=8, max_length=512)
    nonce: str = Field(min_length=8, max_length=64)
    credential: dict


class PasskeyLoginOptionsIn(CamelModel):
    # 留空 = 无用户名模式，交给可发现凭据（resident key）自己挑账号
    username: str = Field(default="", max_length=254)


class PasskeyLoginVerifyIn(CamelModel):
    nonce: str = Field(min_length=8, max_length=64)
    credential: dict
    username: str = Field(default="", max_length=254)


class PasswordOnlyIn(CamelModel):
    password: str = Field(min_length=1, max_length=128)


class AccountDeleteIn(CamelModel):
    """注销账号：密码必填；绑过并验证过邮箱时还要填收到的验证码。"""

    password: str = Field(min_length=1, max_length=128)
    email_code: str = Field(default="", max_length=16)


class SettingsIn(CamelModel):
    theme_mode: Literal[0, 1, 2] | None = None
    accent_color: str | None = Field(default=None, pattern=r"^#[0-9a-fA-F]{6}$")
    # 主题色样式：mode=solid|gradient，colors 是 1–5 个 #rrggbb（渐变时至少 2 个）；
    # 具体清洗在路由里做，这里只收成 dict，避免把任意结构写进库
    accent_style: dict | None = None
    wallpaper: str | None = Field(default=None, max_length=64)
    # 主题风格：只收三个已支持的 ID（前端按它挂 data-style 切换 token 覆盖层）
    theme_style: Literal["classic", "material", "emil"] | None = None
    # 界面字号缩放百分比（85–130，100 = 标准）
    font_scale: int | None = Field(default=None, ge=75, le=180)
    show_mascot: bool | None = None
    show_petals: bool | None = None
    view_mode: Literal["grid", "list"] | None = None
    # 界面语言：只收已支持的两个 ID，避免存进乱七八糟的值
    language: Literal["zh-CN", "en-US"] | None = None
    nav_collapsed: bool | None = None
    share_show_name: bool | None = None
    # 自己的 WebDAV 开关（关掉后只有自己的 /dav 返回 403）
    webdav_enabled: bool | None = None
    # 歌词播放器样式（fontSize/hotColor/showTrans），整体覆盖
    lyrics_style: dict | None = None
    # 各模块背景不透明度（nav/titlebar/panel/dialog → 0-100），整体覆盖
    surface_opacity: dict | None = None
    # 快传：允许别人发文件过来 / 收到就自动存进「我的文件」
    # （存放目录要能「恢复默认」，null 表达不了，走 PUT /api/quick/inbox-folder）
    quick_receive_enabled: bool | None = None
    quick_auto_accept: bool | None = None
    # 消息提醒：站内小卡片 / 浏览器桌面通知
    notify_inapp: bool | None = None
    notify_desktop: bool | None = None
    # 新手教程完成标记（前端看完或跳过时置 True）
    tutorial_done: bool | None = None


class ProfileIn(CamelModel):
    """昵称与简介。字段为 None 表示不改；传空串表示清空（昵称回落成用户名）。"""

    display_name: str | None = Field(default=None, max_length=64)
    bio: str | None = Field(default=None, max_length=400)


class ProfileDetailIn(CamelModel):
    """个人主页扩展资料。字段为 None 表示不改。

    只有 ``links`` / ``show`` / ``gender`` / ``birthday``：名称与简介走 ProfileIn，
    免得两处校验各写一遍还容易走偏。
    """

    gender: str | None = Field(default=None, max_length=8)
    birthday: str | None = Field(default=None, max_length=10)
    # {qq: "12345", github: "octocat"}，只认白名单键
    links: dict[str, str] | None = None
    # {qq: True, birthday: False, ...} 每项的展示开关
    show: dict[str, bool] | None = None


class TrashSwitchIn(CamelModel):
    """回收站开关。关闭时必须在服务端核验验证码（不放进 SettingsIn，防止被绕过）。"""

    enabled: bool
    code: str = Field(default="", max_length=16)


# --------------------------------------------------------------------------- #
# 看板娘 AI 对话
# --------------------------------------------------------------------------- #
class AiConfigIn(CamelModel):
    """AI 接口配置。key 缺省 = 不改；空串 = 清空；"__keep__" 也按不改处理。"""

    provider: Literal[
        "",
        "openai",
        "deepseek",
        "custom",
        "bailian",
        "bailian_anthropic",
        "youdao",
        "youdao_anthropic",
    ] | None = None
    base_url: str | None = Field(default=None, max_length=300)
    model: str | None = Field(default=None, max_length=120)
    key: str | None = Field(default=None, max_length=400)
    tools: bool | None = None
    # 权限：默认关闭，勾选后才把对应工具交给模型（服务端仍会二次校验）
    # read_content = 读取文本文件内容；只看目录/文件名不需要它
    read_content: bool | None = None
    write_files: bool | None = None
    move_files: bool | None = None
    # quick_transfer = 允许生成取件码 / 用取件码取件 / 把文件发给站内用户
    quick_transfer: bool | None = None
    # delete_files = 允许删除文件、清空回收站（不可逆，默认关闭）
    delete_files: bool | None = None
    # theme_color = 允许按用户要求改界面主题色（单色 / 渐变 / 从背景图取色）
    theme_color: bool | None = None
    vision: bool | None = None
    thinking: bool | None = None
    # auto = 按地址自动判断；openai / anthropic 为手动指定（给非标准地址用）
    protocol: Literal["auto", "openai", "anthropic"] | None = None
    max_input: int | None = Field(default=None, ge=0, le=2_000_000)
    max_output: int | None = Field(default=None, ge=0, le=2_000_000)
    # 一次对话里工具往返的轮次上限（1–50，0 = 无限制，默认 8）
    max_rounds: int | None = Field(default=None, ge=0, le=50)
    # 对话面板底部是否实时显示 token 消耗
    show_tokens: bool | None = None
    # 是否把对话保存成历史记录（关掉后只不再新增，已有的还能看）
    save_history: bool | None = None
    # 长期记忆开关：自动提炼 + 注入提示词
    memory: bool | None = None


class AiProbeIn(CamelModel):
    """测试连接：允许先不保存，用页面上填的地址/密钥试一次。"""

    base_url: str = Field(default="", max_length=300)
    key: str = Field(default="", max_length=400)
    protocol: Literal["auto", "openai", "anthropic"] = "auto"


class AiMessageIn(CamelModel):
    role: Literal["user", "assistant"] = "user"
    content: str = Field(default="", max_length=20000)
    # 图片输入：前端压好尺寸的 data URL（data:image/webp;base64,...）
    images: list[str] = Field(default_factory=list)


class AiChatIn(CamelModel):
    messages: list[AiMessageIn] = Field(default_factory=list, max_length=60)
    stream: bool = True
    # 当前界面语言：内置系统提示词按它选中文版 / 英文版（账号里没存语言时尤其需要）
    lang: Literal["zh-CN", "en-US"] | None = None


class AiDeleteConfirmIn(CamelModel):
    """删除确认气泡点击「删除」后提交的节点 id 列表。"""

    node_ids: list[int] = Field(default_factory=list, max_length=200)
    permanent: bool = False


class AiPromptIn(CamelModel):
    prompt: str = Field(default="", max_length=8000)


class AiHistoryMessageIn(CamelModel):
    """历史对话里的一条消息（前端整段保存，服务端整体替换）。"""

    role: Literal["user", "assistant"] = "user"
    content: str = Field(default="", max_length=20000)
    images: list[str] = Field(default_factory=list, max_length=4)


class AiHistoryIn(CamelModel):
    """创建 / 更新一段历史对话。title 省略时用第一句提问自动生成。"""

    title: str | None = Field(default=None, max_length=200)
    messages: list[AiHistoryMessageIn] = Field(default_factory=list, max_length=300)


class AiMemoryItemIn(CamelModel):
    """一条长期记忆。source 只做标记展示（自动 / 自定义），没有权限含义。"""

    text: str = Field(min_length=1, max_length=200)
    source: Literal["auto", "custom"] = "custom"


class AiMemoriesIn(CamelModel):
    """整体替换长期记忆列表（自动条目也能在这里删掉）。"""

    memories: list[AiMemoryItemIn] = Field(default_factory=list, max_length=40)


class AiAccentIn(CamelModel):
    """AI 取色：把背景图（前端压过尺寸的 data URL）交给模型挑主题色。

    candidates 是前端本地先提取的几个候选色：模型不支持看图时，靠它也能给出结果。
    """

    mode: Literal["solid", "gradient"] = "solid"
    image: str = Field(default="", max_length=6 * 1024 * 1024)
    candidates: list[str] = Field(default_factory=list, max_length=12)
    lang: Literal["zh-CN", "en-US"] | None = None


# --------------------------------------------------------------------------- #
# 文件与目录
# --------------------------------------------------------------------------- #
class FolderIn(CamelModel):
    parent_id: int | None = None
    name: str = Field(min_length=1, max_length=255)


class RenameIn(CamelModel):
    name: str = Field(min_length=1, max_length=255)


class MoveIn(CamelModel):
    parent_id: int | None = None


class CollabInviteIn(CamelModel):
    username: str = Field(min_length=1, max_length=32)
    permission: Literal["read", "write"] = "read"


# --------------------------------------------------------------------------- #
# 歌词偏好
# --------------------------------------------------------------------------- #
class LyricsPrefIn(CamelModel):
    """每首歌的歌词来源偏好。mode 决定哪些字段有效。"""

    mode: Literal["auto", "song", "custom", "none"]
    provider: str | None = Field(default=None, max_length=16)
    song_id: int | None = None
    song_title: str | None = Field(default=None, max_length=200)
    song_artist: str | None = Field(default=None, max_length=200)
    custom_lyrics: str | None = Field(default=None, max_length=200_000)


class PurgeIn(CamelModel):
    ids: list[int] = Field(default_factory=list, max_length=500)


# --------------------------------------------------------------------------- #
# 分片上传
# --------------------------------------------------------------------------- #
class UploadInitIn(CamelModel):
    name: str = Field(min_length=1, max_length=255)
    size: int = Field(ge=0)
    parent_id: int | None = None
    sha256: str | None = Field(default=None, max_length=64)
    mime: str | None = Field(default=None, max_length=127)
    # 快传上传不落进任何目录，也不占配额；前端传 quick=true 时忽略 parentId
    quick: bool = False
    chunk_size: int | None = Field(default=None, ge=64 * 1024, le=32 * 1024 * 1024)



# --------------------------------------------------------------------------- #
# 分享链接
# --------------------------------------------------------------------------- #
class ShareIn(CamelModel):
    node_id: int | None = None
    # 合集分享：一次选中多项；与 nodeId 二选一，同时给时以 nodeIds 为准
    node_ids: list[int] | None = Field(default=None, max_length=100)
    expires_days: int | None = Field(default=None, ge=1, le=3650)
    extract_code: str | None = Field(default=None, max_length=16)
    max_downloads: int | None = Field(default=None, ge=1, le=1_000_000)


class ShareUnlockIn(CamelModel):
    code: str = Field(min_length=1, max_length=16)


class ShareReportIn(CamelModel):
    reason: str | None = Field(default=None, max_length=200)


class ShareSaveIn(CamelModel):
    # 文件夹分享里要转存的子文件；单文件分享留空
    node_id: int | None = None
    # 合集分享里勾选的多项；与 node_id 二选一
    node_ids: list[int] | None = Field(default=None, max_length=100)
    # 转存目标文件夹，缺省存到自己根目录
    parent_id: int | None = None
    # 有提取码的分享：没解锁过时在这里带上；已解锁的用 Cookie 即可
    code: str | None = Field(default=None, max_length=16)


# --------------------------------------------------------------------------- #
# 快传
# --------------------------------------------------------------------------- #
class QuickDropIn(CamelModel):
    # 手机扫码后文件落在哪个目录，缺省是自己的根目录
    parent_id: int | None = None
    minutes: int = Field(default=30, ge=5, le=720)


class QuickSendIn(CamelModel):
    node_ids: list[int] = Field(min_length=1, max_length=100)
    to_username: str = Field(min_length=1, max_length=32)
    message: str | None = Field(default=None, max_length=200)


class QuickPickupItemIn(CamelModel):
    """取件码里的一个文件：各自的有效期与下载次数（留空则用外层默认值）。"""

    node_id: int
    days: int | None = Field(default=None, ge=1, le=365)
    max_uses: int | None = Field(default=None, ge=1, le=10_000)


class QuickPickupIn(CamelModel):
    # 老客户端：只给 nodeIds + 统一设置；新客户端给 items，逐文件设置
    node_ids: list[int] = Field(default_factory=list, max_length=100)
    items: list[QuickPickupItemIn] = Field(default_factory=list, max_length=100)
    days: int = Field(default=7, ge=1, le=365)
    max_uses: int | None = Field(default=None, ge=1, le=10_000)


class QuickPickupSaveIn(CamelModel):
    # 转存到哪个目录；留空 = 自己的根目录
    parent_id: int | None = None


class QuickReadIn(CamelModel):
    # 不传（None）= 全部标为已读；显式传空列表 [] = 一个都不标
    ids: list[int] | None = Field(default=None, max_length=200)


class QuickInboxFolderIn(CamelModel):
    """收到的快传文件存到哪个目录；folder_id=None 表示恢复默认（我的文件/快传的文件）。"""

    folder_id: int | None = None


class QuickDropInitIn(CamelModel):
    name: str = Field(min_length=1, max_length=255)
    size: int = Field(ge=0)
    sha256: str | None = Field(default=None, max_length=64)
    mime: str | None = Field(default=None, max_length=127)
    chunk_size: int | None = Field(default=None, ge=0)


class QuickTermsIn(CamelModel):
    # 只接受「同意」；传 False 视为没同意，直接 400
    accepted: bool = False


class QuickReportIn(CamelModel):
    node_id: int | None = None
    reason: str | None = Field(default=None, max_length=200)


# --------------------------------------------------------------------------- #
# 管理后台
# --------------------------------------------------------------------------- #
class AdminUserPatchIn(CamelModel):
    quota_bytes: int | None = Field(default=None, ge=0, le=1024**5)
    banned: bool | None = None
    role: Literal[0, 1] | None = None
    # 超管标记：只有超级管理员能改；设为 true 时同时升为管理员
    is_super: bool | None = None
    # 封禁原因（最多 200 字）与时长：0 / 不传 = 永久
    ban_reason: str | None = Field(default=None, max_length=200)
    ban_days: int | None = Field(default=None, ge=0, le=3650)
    # 封禁时是否连头像 / 昵称一起封（解封时自动恢复）
    avatar_banned: bool | None = None
    name_banned: bool | None = None
    # 修改资料：传空串表示清空（昵称回落到用户名、邮箱解绑）
    username: str | None = Field(default=None, max_length=32)
    display_name: str | None = Field(default=None, max_length=32)
    bio: str | None = Field(default=None, max_length=200)
    email: str | None = Field(default=None, max_length=254)
    email_verified: bool | None = None


class AdminSettingsIn(CamelModel):
    site_name: str | None = Field(default=None, min_length=1, max_length=64)
    site_announcement: str | None = Field(default=None, max_length=500)
    allow_register: bool | None = None
    # WebDAV 总开关（关掉后所有用户的 /dav 都 404）
    webdav_enabled: bool | None = None
    default_quota_bytes: int | None = Field(default=None, ge=0, le=1024**5)
    max_file_size_bytes: int | None = Field(default=None, ge=0, le=1024**5)
    chunk_size_bytes: int | None = Field(default=None, ge=64 * 1024, le=32 * 1024 * 1024)
    trash_retention_days: int | None = Field(default=None, ge=0, le=3650)
    # 找回密码兜底联系方式（留空则页面不展示）
    contact_email: str | None = Field(default=None, max_length=254)
    contact_qq: str | None = Field(default=None, max_length=32)
    # 自动检查 GitHub 新版本（只提示，不执行更新）
    auto_update_check: bool | None = None
    # 发现新版本后自动拉取并重启
    auto_update: bool | None = None
    # 定时更新间隔（小时，1-168）；「更新时刻」填了则按天调度、此项忽略
    auto_update_interval_hours: int | None = Field(default=None, ge=1, le=168)
    # 每天固定更新的时刻 HH:MM（服务器本地时间）；留空 = 按间隔调度
    auto_update_time: str | None = Field(default=None, max_length=5)
    # 服务启动时自动检查一次更新（只检查提示）
    startup_update_check: bool | None = None
    # 快传取件码：最长有效期、单个文件最多下载次数（0 = 不限制）、过期后文件保留天数
    quick_max_days: int | None = Field(default=None, ge=1, le=365)
    quick_max_uses: int | None = Field(default=None, ge=0, le=10000)
    quick_retention_days: int | None = Field(default=None, ge=0, le=365)
    # 生成取件码后自动复制分享文案；模板占位符：{site} {file} {code} {link}
    quick_auto_copy: bool | None = None
    quick_copy_template: str | None = Field(default=None, max_length=1000)
    # SEO：是否允许搜索引擎收录，以及标题/描述/关键词/分享图/公开地址
    seo_index: bool | None = None
    seo_title: str | None = Field(default=None, max_length=120)
    seo_description: str | None = Field(default=None, max_length=300)
    seo_keywords: str | None = Field(default=None, max_length=200)
    seo_image: str | None = Field(default=None, max_length=500)
    seo_base_url: str | None = Field(default=None, max_length=200)
    # 聊天：表情包上限、单张表情大小（静态 / 动图分开）、撤回时限（0 = 不限制）、群成员上限
    sticker_max_per_user: int | None = Field(default=None, ge=1, le=2000)
    sticker_max_mb: int | None = Field(default=None, ge=1, le=20)
    sticker_gif_max_mb: int | None = Field(default=None, ge=1, le=30)
    chat_recall_minutes: int | None = Field(default=None, ge=0, le=1440)
    chat_group_max_members: int | None = Field(default=None, ge=2, le=2000)
    # 每个群的群文件配额（GB）
    group_file_quota_gb: int | None = Field(default=None, ge=1, le=1024)
    # 用户扩容申请：开关 / 单次最多申请多少 GB / 24 小时最多提交几次
    quota_request_enabled: bool | None = None
    quota_request_max_gb: int | None = Field(default=None, ge=1, le=102400)
    quota_request_per_day: int | None = Field(default=None, ge=1, le=50)
    # 封禁申诉：同一账号 24 小时内最多提交几条
    appeal_per_day: int | None = Field(default=None, ge=1, le=50)
    # 申诉附件：三类开关 + 单文件大小上限（MB，1–1024）
    appeal_attach_image: bool | None = None
    appeal_attach_video: bool | None = None
    appeal_attach_file: bool | None = None
    appeal_attach_image_mb: int | None = Field(default=None, ge=1, le=1024)
    appeal_attach_video_mb: int | None = Field(default=None, ge=1, le=1024)
    appeal_attach_file_mb: int | None = Field(default=None, ge=1, le=1024)
    # 站点默认外观：壁纸限六档预设（不含 custom，那是用户自己上传的图）；主题色 #rrggbb
    default_wallpaper: str | None = Field(
        default=None, pattern="^(sakura|night|cream|plain|black|white)$"
    )
    default_accent_color: str | None = Field(default=None, pattern="^#[0-9a-fA-F]{6}$")
    # 站点默认主题风格：对没自己选过主题风格的用户生效
    default_theme_style: Literal["classic", "material", "emil"] | None = None
    # 站点默认字号缩放百分比（85–130，100 = 标准）
    default_font_scale: int | None = Field(default=None, ge=75, le=180)


class AdminQuickCleanupIn(CamelModel):
    # 留空 = 用后台设置里的保留天数
    days: int | None = Field(default=None, ge=0, le=365)


class OAuthBindIn(CamelModel):
    """绑定第三方账号前的再认证：验证当前账号密码。"""

    password: str = Field(min_length=1, max_length=128)


class BanAppealIn(CamelModel):
    message: str = Field(min_length=1, max_length=1000)
    # 登录被拒时拿到的短期票据；有会话 cookie 时可以不带
    ticket: str = Field(default="", max_length=512)
    # 已暂存的附件 id；提交时一起绑定到这条申诉
    attachment_ids: list[int] = Field(default_factory=list, max_length=10)


class AppealAttachIn(CamelModel):
    """申诉附件第一步：声明类型/文件名/大小/哈希，让服务端先查黑名单与秒传。"""

    ticket: str = Field(default="", max_length=512)
    kind: Literal["image", "video", "file"]
    name: str = Field(min_length=1, max_length=255)
    size: int = Field(ge=1, le=1024 * 1024 * 1024)
    sha256: str = Field(min_length=64, max_length=64)


class AdminAppealReviewIn(CamelModel):
    approve: bool
    reply: str = Field(default="", max_length=200)


class AiAuditConfigIn(CamelModel):
    enabled: bool | None = None
    base_url: str | None = Field(default=None, max_length=500)
    # 密钥留空 = 不改；"__keep__" = 不改；要清空传空串
    key: str | None = Field(default=None, max_length=500)
    model: str | None = Field(default=None, max_length=120)
    protocol: Literal["auto", "openai", "anthropic"] | None = None
    system_prompt: str | None = Field(default=None, max_length=8000)
    max_output: int | None = Field(default=None, ge=100, le=4000)
    auto_enabled: bool | None = None
    auto_min_confidence: int | None = Field(default=None, ge=0, le=100)
    # 自动处置间隔（秒）：最短 5 秒，最长 7 天；旧配置的分钟会在读取时换算
    auto_interval_seconds: int | None = Field(default=None, ge=5, le=604800)


class AiAuditTestIn(AiAuditConfigIn):
    pass


class AiAuditRunIn(CamelModel):
    kind: Literal["report", "chat", "appeal"]
    id: int = Field(ge=1)


class AiAuditApplyIn(CamelModel):
    kind: Literal["report", "chat", "appeal"]
    id: int = Field(ge=1)
    reply: str = Field(default="", max_length=200)


class AdminSecurityIn(CamelModel):
    # 入口路径支持多段（a/b/c），也可以直接粘贴完整后台地址（保存时自动拆成路径 + 域名）
    path: str | None = Field(default=None, max_length=300)
    # 后台对外域名：http(s)://host[:port][/path]
    public_url: str | None = Field(default=None, max_length=300)


class NeteaseCookieIn(CamelModel):
    """直接填写网易云 Cookie：完整请求头 / 只有 MUSIC_U=… / 只有值都能认。"""

    cookie: str = Field(min_length=8, max_length=4000)


class AdminLogPurgeIn(CamelModel):
    days: int = Field(ge=1, le=3650)


class FeedbackIn(CamelModel):
    kind: Literal["suggestion", "bug", "other"] = "suggestion"
    title: str = Field(default="", max_length=120)
    content: str = Field(min_length=1, max_length=2000)
    contact: str = Field(default="", max_length=200)


class FeedbackStatusIn(CamelModel):
    status: Literal[0, 1]


class QuotaRequestIn(CamelModel):
    increase_bytes: int = Field(ge=1024**3, le=1024**5)
    reason: str = Field(min_length=5, max_length=500)


class AdminQuotaRequestReviewIn(CamelModel):
    approve: bool
    # 管理员可以修改批准额度；通过时必填（字节）
    approved_bytes: int | None = Field(default=None, ge=1024**3, le=1024**5)
    reply: str = Field(default="", max_length=500)


class TaskSubmitIn(CamelModel):
    proof_text: str = Field(min_length=1, max_length=500)


class AdminTaskIn(CamelModel):
    title: str = Field(min_length=1, max_length=120)
    description: str = Field(default="", max_length=4000)
    task_type: Literal[
        "checkin", "upload", "share", "profile", "reading", "manual", "simple"
    ] = "simple"
    condition: dict = Field(default_factory=dict)
    reward_bytes: int = Field(ge=1, le=1024**5)
    reward_expire_days: int = Field(default=0, ge=0, le=3650)
    repeat_type: Literal["once", "daily", "weekly", "unlimited"] = "once"
    starts_at: "datetime | None" = None
    ends_at: "datetime | None" = None
    enabled: bool = True
    sort_order: int = Field(default=0, ge=-100000, le=100000)


class AdminTaskPatchIn(CamelModel):
    title: str | None = Field(default=None, min_length=1, max_length=120)
    description: str | None = Field(default=None, max_length=4000)
    task_type: (
        Literal["checkin", "upload", "share", "profile", "reading", "manual", "simple"]
        | None
    ) = None
    condition: dict | None = None
    reward_bytes: int | None = Field(default=None, ge=1, le=1024**5)
    reward_expire_days: int | None = Field(default=None, ge=0, le=3650)
    repeat_type: Literal["once", "daily", "weekly", "unlimited"] | None = None
    starts_at: "datetime | None" = None
    ends_at: "datetime | None" = None
    enabled: bool | None = None
    sort_order: int | None = Field(default=None, ge=-100000, le=100000)


class AdminTaskReviewIn(CamelModel):
    approve: bool
    reply: str = Field(default="", max_length=500)


class UpdateApplyIn(CamelModel):
    restart: bool = True


class AdminGcIn(CamelModel):
    apply: bool = False


class AdminOrphanGcIn(CamelModel):
    """清理无人引用的 blob：``apply=False`` 只扫描，不删任何东西。"""

    apply: bool = False


class AdminCleanupIn(CamelModel):
    """存储空间的自动清理安排。``hour`` 是服务器本地时间的整点（0-23）。"""

    enabled: bool = False
    hour: int = Field(default=4, ge=0, le=23)
    orphans: bool = True
    quick: bool = True


class AdminDbReconnectIn(CamelModel):
    """管理页手动重连：切到主库还是次库。"""

    target: Literal["primary", "fallback"] = "primary"


class AdminDbRolesIn(CamelModel):
    """管理页选择主库 / 次库的数据库类型。次库可以选 none（不设置）。"""

    primary: Literal["mysql", "sqlite"] = "sqlite"
    secondary: Literal["none", "mysql", "sqlite"] = "none"


class AdminLyricsIn(CamelModel):
    """后台保存歌词来源配置。

    ``providers`` 省略 = 不改；传空数组 = 清掉后台覆盖、回到 .env / 自动；
    密钥与 Cookie 留空表示「不改」，要清空请用 clearKey / clearCookie。
    """

    providers: list[Literal["netease", "lyriclib"]] | None = None
    api_base: str = Field(default="", max_length=300)
    api_key: str = Field(default="", max_length=500)
    api_cookie: str = Field(default="", max_length=4000)
    clear_key: bool = False
    clear_cookie: bool = False


class AdminAiDefaultIn(CamelModel):
    """后台保存「AI 默认接口」。

    地址 / 模型留空 = 该字段回落到 .env；key 传空串 = 继续用 .env 的，
    ``__keep__``（或省略）= 不改；其余字段省略 = 不改。
    """

    enabled: bool | None = None
    base_url: str | None = Field(default=None, max_length=300)
    key: str | None = Field(default=None, max_length=400)
    model: str | None = Field(default=None, max_length=120)
    protocol: Literal["auto", "openai", "anthropic"] | None = None
    vision: bool | None = None
    thinking: bool | None = None
    tools: bool | None = None
    max_input: int | None = Field(default=None, ge=0, le=2_000_000)
    max_output: int | None = Field(default=None, ge=0, le=2_000_000)


class AdminLyricsTestIn(CamelModel):
    """测试歌词库连通性：可以带上还没保存的地址/密钥先试。"""

    api_base: str = Field(default="", max_length=300)
    api_key: str = Field(default="", max_length=500)
    api_cookie: str = Field(default="", max_length=4000)
    query: str = Field(default="晴天", max_length=80)


class AdminMailIn(CamelModel):
    """后台保存邮箱服务配置。

    ``None``（省略）= 不改；普通文本字段传空串 = 删掉后台覆盖、回落 .env；
    ``bmKey`` / ``smtpPass`` 留空 = **不改**，要清空请用 clearBmKey / clearSmtpPass。
    """

    enabled: bool | None = None
    provider: Literal["billionmail", "smtp"] | None = None
    from_name: str | None = Field(default=None, max_length=80)
    from_addr: str | None = Field(default=None, max_length=254)

    bm_base: str | None = Field(default=None, max_length=300)
    bm_template_path: str | None = Field(default=None, max_length=200)
    bm_direct_path: str | None = Field(default=None, max_length=200)
    bm_mode: Literal["template", "direct"] | None = None
    bm_key: str | None = Field(default=None, max_length=500)
    bm_addresser: str | None = Field(default=None, max_length=254)
    bm_code_var: str | None = Field(default=None, max_length=40)

    smtp_host: str | None = Field(default=None, max_length=200)
    smtp_port: int | None = Field(default=None, ge=1, le=65535)
    smtp_user: str | None = Field(default=None, max_length=254)
    smtp_pass: str | None = Field(default=None, max_length=500)
    smtp_security: Literal["ssl", "starttls", "none"] | None = None

    # 验证码重发间隔（秒）：10-600，留空 = 不改
    code_resend_seconds: int | None = Field(default=None, ge=10, le=600)

    clear_bm_key: bool = False
    clear_smtp_pass: bool = False


class AdminOAuthIn(CamelModel):
    """后台保存第三方登录配置。

    ``None``（省略）= 不改；Client ID 传空串 = 删掉后台覆盖、回落 .env；
    ``*ClientSecret`` 留空 = **不改**，要清空请用 clearGoogleSecret / clearGithubSecret。
    """

    google_enabled: bool | None = None
    google_client_id: str | None = Field(default=None, max_length=200)
    google_client_secret: str | None = Field(default=None, max_length=500)
    github_enabled: bool | None = None
    github_client_id: str | None = Field(default=None, max_length=200)
    github_client_secret: str | None = Field(default=None, max_length=500)
    microsoft_enabled: bool | None = None
    microsoft_client_id: str | None = Field(default=None, max_length=200)
    microsoft_client_secret: str | None = Field(default=None, max_length=500)
    # 第三方首次登录是否自动建号
    auto_register: bool | None = None
    # 出站代理（服务器连不上 Google/GitHub/Microsoft 时走它）；留空 = 不改，清除用 clearProxy
    proxy: str | None = Field(default=None, max_length=300)
    clear_proxy: bool | None = None

    clear_google_secret: bool = False
    clear_github_secret: bool = False
    clear_microsoft_secret: bool = False


class AdminMailTestIn(CamelModel):
    """测试发信：可以带上还没保存的表单值先试一次。"""

    to: str = Field(min_length=3, max_length=254)
    enabled: bool | None = None
    provider: Literal["billionmail", "smtp"] | None = None
    from_name: str = Field(default="", max_length=80)
    from_addr: str = Field(default="", max_length=254)

    bm_base: str = Field(default="", max_length=300)
    bm_template_path: str = Field(default="", max_length=200)
    bm_direct_path: str = Field(default="", max_length=200)
    bm_mode: Literal["template", "direct"] | None = None
    bm_key: str = Field(default="", max_length=500)
    bm_addresser: str = Field(default="", max_length=254)
    bm_code_var: str = Field(default="", max_length=40)

    smtp_host: str = Field(default="", max_length=200)
    smtp_port: int | None = Field(default=None, ge=1, le=65535)
    smtp_user: str = Field(default="", max_length=254)
    smtp_pass: str = Field(default="", max_length=500)
    smtp_security: Literal["ssl", "starttls", "none"] | None = None


class FriendRequestIn(CamelModel):
    user_id: int = Field(ge=1)
    # 申请附言（可选）
    message: str = Field(default="", max_length=120)


class FriendAliasIn(CamelModel):
    """好友备注：空串表示清空（回落到对方昵称）。"""

    alias: str = Field(default="", max_length=32)


class NoticeReadIn(CamelModel):
    # 不给 ids（None）= 全部标记已读；显式传空列表 [] = 一个都不标
    ids: list[int] | None = None


# --------------------------------------------------------------------------- #
# 聊天
# --------------------------------------------------------------------------- #
class ChatDirectIn(CamelModel):
    """开一个单聊。已经开过就复用（不会重复建会话）。"""

    user_id: int = Field(ge=1)


class ChatGroupIn(CamelModel):
    title: str = Field(default="", max_length=60)
    # 群成员（不含自己）
    member_ids: list[int] = Field(min_length=1, max_length=200)


class ChatGroupPatch(CamelModel):
    """群资料局部更新：只传要改的字段，None = 不改。

    title 与 description 允许空串（description 空串 = 清空简介）；
    isPublic 只有群主能改，服务端另做校验。
    """

    title: str | None = Field(default=None, max_length=60)
    description: str | None = Field(default=None, max_length=200)
    is_public: bool | None = None


class ChatMemberNoteIn(CamelModel):
    # 给谁起备注（必须在这个群里）；空备注 = 删除
    user_id: int
    alias: str = Field(default="", max_length=32)


class ChatAdminIn(CamelModel):
    user_id: int
    admin: bool = True


class ChatMuteIn(CamelModel):
    """禁言：minutes <= 0 表示解除，服务端上限 30 天。"""

    user_id: int
    minutes: int = 0


class ChatJoinIn(CamelModel):
    """加群：三选一 —— 群 id（公开群搜索点进来）、群号、邀请链接 token。"""

    conversation_id: int | None = None
    no: str = Field(default="", max_length=12)
    token: str = Field(default="", max_length=24)


class ChatMembersIn(CamelModel):
    user_ids: list[int] = Field(min_length=1, max_length=100)


class ChatSendIn(CamelModel):
    # text / image / file / sticker；system 只能由服务端写
    kind: Literal["text", "image", "file", "sticker"] = "text"
    body: str = Field(default="", max_length=4000)
    # image: {name, width, height} / sticker: {stickerId} / file: {nodeIds}
    payload: dict | None = None
    # 引用回复：被引用的那条消息 id（同一会话内）
    reply_to: int | None = Field(default=None, ge=1)
    # 群聊 @ 提及：被 @ 的成员 id 列表（服务端校验是否在群里）
    mentions: list[int] = Field(default_factory=list, max_length=100)
    # @所有人（前端按钮触发；服务端只校验是群聊）
    mention_all: bool = False


class ChatReadIn(CamelModel):
    # 不给 = 直接读到会话最后一条
    message_id: int | None = Field(default=None, ge=0)


class ChatForwardIn(CamelModel):
    conversation_ids: list[int] = Field(min_length=1, max_length=10)


class ChatForwardManyIn(CamelModel):
    message_ids: list[int] = Field(min_length=1, max_length=100)
    conversation_ids: list[int] = Field(min_length=1, max_length=10)
    # 合并成一条文本发送；False = 逐条转发
    merge: bool = False


class ChatReportIn(CamelModel):
    reason: str = Field(min_length=1, max_length=200)


class ChatReportHandleIn(CamelModel):
    # 处理附言（下架原因会转给发送者）
    reason: str = Field(default="", max_length=200)


class StickerIn(CamelModel):
    name: str = Field(default="", max_length=40)

