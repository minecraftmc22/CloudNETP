"""邮箱验证码：发码、发信与核验全部在服务端。

发信走 `mail_service`（BillionMail 发件 API 或 SMTP），通道与凭据在
「管理后台 → 邮箱服务」里配；没配好时接口直接回「未配置」，不会白烧配额。

规则（按需求实现）：
1. 同一目标（邮箱/场景）两次发送间隔由后台「邮箱服务」里的「重发间隔」决定（默认 60 秒）；
2. 同一设备累计发满 10 次后，冷却 1 小时；
3. 每发一次新码，前一个码立即作废；
4. 核验只在服务端做，前端拿不到也无法伪造；
5. 码 10 分钟过期，最多试 5 次，成功即销毁；
6. 发信失败要把刚写入的码与设备计数都撤回，别让用户被冷却卡住。
"""

from __future__ import annotations

import hashlib
import logging
import re
import secrets
import time
from dataclasses import asdict, dataclass, field

from . import mail_config, mail_service, shared_state
from .config import settings

CODE_LENGTH = 6
CODE_TTL_SECONDS = 600
MAX_ATTEMPTS = 5

# 兜底值：真正的间隔读后台配置（mail_config.resend_seconds()），这里只在读不到时用
RESEND_COOLDOWN = 60
DEVICE_SEND_LIMIT = 10         # 设备累计发满这个数就开始长冷却
DEVICE_COOLDOWN = 3600         # 长冷却时长
DEVICE_WINDOW = 24 * 3600      # 统计窗口
IP_SEND_LIMIT = 30             # 同一来源 IP 24 小时最多发多少封（防换 device 刷）

MAX_ENTRIES = 2000

# 状态全部放 shared_state：单实例默认进程内存，多实例落 runtime_state 表。
# 写操作（发码限流检查+落码、核验计次）用 distributed_lock 串行化，
# 保证「一次性使用」「第 5 次输错立刻销毁」在跨实例并发下也成立。
_PREFIX = "email:"
_CODE_PREFIX = _PREFIX + "code:"
_LAST_PREFIX = _PREFIX + "last:"
_DEV_PREFIX = _PREFIX + "dev:"
_IP_PREFIX = _PREFIX + "ip:"
_LOCK = _PREFIX + "lock"

log = logging.getLogger("uvicorn.error")


class SendError(Exception):
    """发码被拒绝。retry_after 是建议前端倒计时的秒数，status 给路由层定 HTTP 码。"""

    def __init__(self, message: str, retry_after: int = 0, status: int = 429) -> None:
        super().__init__(message)
        self.message = message
        self.retry_after = retry_after
        self.status = status


@dataclass
class Challenge:
    code: str
    expires_at: float
    sent_at: float
    # 发码时的来源 IP：匿名核验接口只允许同一来源核验，防止拿别人的邮箱
    # 反复试错把验证码销毁，或据此探测「有没有正在进行的流程」。
    issued_ip: str = ""
    attempts: int = field(default=0)


def _key(scene: str, target: str) -> str:
    return f"{scene}|{target.strip().lower()}"


def _slug(key: str) -> str:
    """存储键名：对场景|目标做哈希，避免超长邮箱把 VARCHAR(191) 主键撑爆。"""
    return hashlib.sha256(key.encode("utf-8", "replace")).hexdigest()[:40]


def _code_name(key: str) -> str:
    return f"{_CODE_PREFIX}{_slug(key)}"


def _last_name(key: str) -> str:
    return f"{_LAST_PREFIX}{_slug(key)}"


def _dev_name(dev: str) -> str:
    return f"{_DEV_PREFIX}{_slug(dev)}"


def _ip_name(ip_key: str) -> str:
    return f"{_IP_PREFIX}{_slug(ip_key)}"


class _ChallengeView:
    """测试/兼容视图：把旧的 _codes 字典操作映射到共享状态。"""

    def __contains__(self, key: str) -> bool:
        return shared_state.get_json(_code_name(key)) is not None

    def __getitem__(self, key: str) -> Challenge:
        data = shared_state.get_json(_code_name(key))
        if not isinstance(data, dict):
            raise KeyError(key)
        return Challenge(**data)

    def __setitem__(self, key: str, item: Challenge) -> None:
        ttl = max(1.0, float(item.expires_at) - time.time())
        shared_state.set_json(_code_name(key), asdict(item), ttl)

    def get(self, key: str, default=None):
        try:
            return self[key]
        except KeyError:
            return default

    def pop(self, key: str, default=None):
        data = shared_state.pop_json(_code_name(key))
        if not isinstance(data, dict):
            return default
        return Challenge(**data)

    def clear(self) -> None:
        shared_state.clear_prefix(_CODE_PREFIX)

    def __len__(self) -> int:
        return shared_state.count_prefix(_CODE_PREFIX)


class _ClearView:
    """测试/兼容视图：旧的字典只有 clear() 被用到。"""

    def __init__(self, prefix: str) -> None:
        self._prefix = prefix

    def clear(self) -> None:
        shared_state.clear_prefix(self._prefix)

    def __len__(self) -> int:
        return shared_state.count_prefix(self._prefix)


_codes = _ChallengeView()
_device_log = _ClearView(_DEV_PREFIX)
_ip_log = _ClearView(_IP_PREFIX)
# 每个「场景 + 目标」最后一次发码时间。和验证码分开存：
# 验证码输错 5 次会被销毁，但冷却不能跟着消失，否则可以无限重发。
_last_sent = _ClearView(_LAST_PREFIX)


_SCENE_SUBJECT = {
    "register": "注册验证码",
    "bind": "绑定邮箱验证码",
    "reset": "重置密码验证码",
    "password": "安全验证码",
    "login": "登录验证码",
    "twofactor": "两步验证验证码",
    "delete": "注销账号验证码",
}
_SCENE_ACTION = {
    "register": "注册账号",
    "bind": "绑定邮箱",
    "reset": "重置密码",
    "password": "验证身份",
    "login": "登录账号",
    "twofactor": "变更两步验证设置",
    "delete": "注销账号",
}


def _code_text(action: str, code: str) -> str:
    minutes = CODE_TTL_SECONDS // 60
    return (
        f"你正在{action}，验证码：{code}\n"
        f"{minutes} 分钟内有效，只能用一次。\n"
        "如果这不是你本人操作，忽略这封邮件即可，你的账号不会有变化。\n"
        f"—— {settings.APP_NAME}"
    )


def _code_html(action: str, code: str) -> str:
    """验证码邮件正文。

    邮件客户端不认 CSS 变量与外链样式，全部内联；按 600px 卡片排版，
    深色模式下也会保持可读（只用了浅底 + 深字）。
    """
    minutes = CODE_TTL_SECONDS // 60
    site = settings.APP_NAME
    return f"""<!doctype html>
<html><body style="margin:0;padding:24px;background:#f6f7fb;font-family:-apple-system,'Segoe UI',Roboto,'Helvetica Neue',Arial,'PingFang SC','Microsoft YaHei',sans-serif;">
  <div style="max-width:600px;margin:0 auto;background:#ffffff;border-radius:16px;padding:32px 28px;color:#1f2430;">
    <div style="font-size:15px;font-weight:600;color:#ff7aa8;margin-bottom:18px;">{site}</div>
    <div style="font-size:16px;line-height:1.7;">你正在{action}，验证码是：</div>
    <div style="margin:18px 0;padding:16px;text-align:center;background:#fff0f5;border-radius:12px;font-size:30px;font-weight:700;letter-spacing:8px;color:#e34f86;">{code}</div>
    <div style="font-size:13px;line-height:1.8;color:#6b7280;">
      {minutes} 分钟内有效，只能用一次。<br>
      如果这不是你本人操作，忽略这封邮件即可，你的账号不会有变化。
    </div>
  </div>
  <div style="max-width:600px;margin:14px auto 0;font-size:12px;color:#9aa1ad;text-align:center;">
    这封邮件由 {site} 自动发送，请勿直接回复。
  </div>
</body></html>"""


def billionmail_template(code_var: str = "code") -> str:
    """给 BillionMail 后台「API」模板用的 HTML 正文。

    与真实验证码邮件同一套版式，只是把验证码换成 ``{{.API.<变量名>}}`` 占位符。
    变量名必须跟卡片里的「验证码变量名」一致，否则发信时插不进去。
    """
    var = (code_var or "code").strip()
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,39}", var):
        raise ValueError("变量名只能包含字母、数字和下划线，且不能以数字开头")
    site = settings.APP_NAME
    header = (
        "<!--\n"
        f"  {site} 验证码邮件模板（BillionMail 模板 API 专用）\n"
        "  1. BillionMail 后台 → API → 打开你的 API → 模板内容，把本文件整段粘进去\n"
        f"  2. {{{{.API.{var}}}}} 会被本站传来的验证码替换；卡片里改过「验证码变量名」就重新下载一份\n"
        f"  3. 主题在 BillionMail 那边单独填，建议：【{site}】验证码\n"
        "-->\n"
    )
    return header + _code_html("完成一项验证操作", "{{.API." + var + "}}")


def deliver(to: str, scene: str, code: str) -> None:
    """真正发信。

    走 `mail_service`：通道（BillionMail / SMTP）由后台配置决定。
    成功返回 None，失败抛 `mail_service.MailError`，由 `issue()` 回滚并转成
    `SendError`（502），调用方拿到的是可读的中文原因。
    """
    action = _SCENE_ACTION.get(scene, "验证操作")
    subject = f"【{settings.APP_NAME}】{_SCENE_SUBJECT.get(scene, '验证码')}"
    mail_service.send(
        to,
        subject,
        _code_html(action, code),
        _code_text(action, code),
        variables={"code": code},
    )


def _cooldown() -> int:
    """当前生效的重发间隔（秒）。后台改了立即生效，读不到就用兜底值。"""
    try:
        return mail_config.resend_seconds()
    except Exception:  # pragma: no cover - 配置层异常不能把发码整个堵死
        log.warning("[mail] 读取重发间隔失败，改用默认 %s 秒", RESEND_COOLDOWN, exc_info=True)
        return RESEND_COOLDOWN


def _read_list(name: str, now: float) -> list[float]:
    data = shared_state.get_json(name)
    if not isinstance(data, list):
        return []
    out: list[float] = []
    for raw in data:
        try:
            stamp = float(raw)
        except (TypeError, ValueError):
            continue
        if now - stamp < DEVICE_WINDOW:
            out.append(stamp)
    return out


def _read_last(key: str, now: float) -> float | None:
    data = shared_state.get_json(_last_name(key))
    if not isinstance(data, dict):
        return None
    try:
        stamp = float(data.get("t"))
    except (TypeError, ValueError):
        return None
    return stamp if now - stamp < DEVICE_WINDOW else None


def issue(scene: str, target: str, device: str, ip: str = "") -> int:
    """签发新验证码，返回本次冷却秒数（用于前端倒计时）。

    失败抛 SendError，带 retry_after。
    """
    now = time.time()
    key = _key(scene, target)
    dev = (device or "unknown")[:64]
    ip_key = (ip or "")[:45]
    cooldown = _cooldown()

    # 跨实例短锁只覆盖状态读改写；SMTP/HTTP 发信放到锁外
    with shared_state.distributed_lock(_LOCK, ttl=15, timeout=5):
        # 规则 0：按「场景 + 目标」限速，和验证码是否还存在无关。
        # 输错 5 次会销毁验证码，但冷却时间必须继续算，否则可以无限重发。
        last = _read_last(key, now)
        if last is not None and now - last < cooldown:
            wait = int(cooldown - (now - last)) + 1
            raise SendError(f"请等待 {wait} 秒后再发送", wait)

        # 规则 2：同一设备发太多了，冷却 1 小时
        sends = _read_list(_dev_name(dev), now)
        if len(sends) >= DEVICE_SEND_LIMIT:
            last_send = sends[-1]
            remain = int(DEVICE_COOLDOWN - (now - last_send))
            if remain > 0:
                raise SendError(
                    f"该设备发送过于频繁，请 {max(1, remain // 60)} 小时后再试", remain
                )
            # 冷却结束后重新计数
            sends = []

        # 规则 2b：同一来源 IP 的总量上限。device 是客户端自己传的，
        # 换个字符串就能绕过设备限制，必须还有一个服务端算出来的维度。
        ip_sends = _read_list(_ip_name(ip_key), now) if ip_key else []
        if ip_key and len(ip_sends) >= IP_SEND_LIMIT:
            raise SendError("当前网络发送验证码太频繁，请明天再试", DEVICE_COOLDOWN)

        code = "".join(secrets.choice("0123456789") for _ in range(CODE_LENGTH))
        item = Challenge(
            code=code, expires_at=now + CODE_TTL_SECONDS, sent_at=now, issued_ip=ip_key
        )
        shared_state.set_json(_code_name(key), asdict(item), CODE_TTL_SECONDS)
        shared_state.set_json(_last_name(key), {"t": now}, DEVICE_WINDOW)
        sends.append(now)
        shared_state.set_json(_dev_name(dev), sends, DEVICE_WINDOW)
        if ip_key:
            ip_sends.append(now)
            shared_state.set_json(_ip_name(ip_key), ip_sends, DEVICE_WINDOW)
        # 硬上限，防换 device/IP 刷爆状态表
        shared_state.limit_prefix(_CODE_PREFIX, MAX_ENTRIES)
        shared_state.limit_prefix(_DEV_PREFIX, MAX_ENTRIES)
        shared_state.limit_prefix(_IP_PREFIX, MAX_ENTRIES)

    # 网络调用放在锁外：SMTP/HTTP 最长 15 秒，不能把别的发码请求堵在门外
    try:
        deliver(target, scene, code)
    except mail_service.MailError as exc:
        log.warning("[mail] 发信失败，已撤销本次验证码：%s", exc.message)
        _rollback(key, dev, code, now, ip_key)
        raise SendError(f"验证码邮件发送失败：{exc.message}", 0, status=502) from None
    return cooldown


def _rollback(key: str, dev: str, code: str, sent_at: float, ip_key: str = "") -> None:
    """发信失败：把刚写入的验证码与设备计数撤掉，让用户可以立刻重试。

    网络调用在锁外，这期间同一设备可能已经给别的目标签发了新码，
    所以只能按「本条码」精确删除，绝不能整表清空，也不能把设备计数整个丢掉
    （那是限流依据）。
    """
    now = time.time()
    with shared_state.distributed_lock(_LOCK, ttl=15, timeout=5):
        current = shared_state.get_json(_code_name(key))
        if isinstance(current, dict) and current.get("code") == code:
            shared_state.delete(_code_name(key))
        sends = _read_list(_dev_name(dev), now)
        if sends:
            try:
                sends.remove(sent_at)
            except ValueError:
                pass
            if sends:
                shared_state.set_json(_dev_name(dev), sends, DEVICE_WINDOW)
            else:
                shared_state.delete(_dev_name(dev))
        last = shared_state.get_json(_last_name(key))
        if isinstance(last, dict) and last.get("t") == sent_at:
            shared_state.delete(_last_name(key))
        if ip_key:
            ip_stamps = _read_list(_ip_name(ip_key), now)
            if ip_stamps:
                try:
                    ip_stamps.remove(sent_at)
                except ValueError:
                    pass
                if ip_stamps:
                    shared_state.set_json(_ip_name(ip_key), ip_stamps, DEVICE_WINDOW)
                else:
                    shared_state.delete(_ip_name(ip_key))


def verify(
    scene: str, target: str, code: str, requester: str | None = None
) -> tuple[bool, str]:
    """核验验证码。通过后立即作废。

    先比对、后计数：输对不算一次失败；第 MAX_ATTEMPTS 次输错就立即销毁，
    不给「还能再试一次」的错觉（以前是第 6 次才锁）。

    ``requester`` 给匿名接口用：只有发码时的来源 IP 才能消耗尝试次数。
    别人拿同一个邮箱乱试时直接当「已失效」处理，既不销毁验证码，也不暴露
    「这个邮箱正在走流程」——返回的文案和没有验证码时完全一样。
    """
    now = time.time()
    key = _key(scene, target)
    with shared_state.distributed_lock(_LOCK, ttl=15, timeout=5):
        data = shared_state.get_json(_code_name(key))
        if not isinstance(data, dict):
            return False, "验证码已失效，请重新获取"
        item = Challenge(**data)
        if requester is not None and item.issued_ip and item.issued_ip != requester:
            return False, "验证码已失效，请重新获取"
        if item.expires_at <= now:
            shared_state.delete(_code_name(key))
            return False, "验证码已过期，请重新获取"

        if secrets.compare_digest(
            item.code.encode("utf-8"), (code or "").strip().encode("utf-8")
        ):
            shared_state.delete(_code_name(key))
            return True, ""

        item.attempts += 1
        if item.attempts >= MAX_ATTEMPTS:
            shared_state.delete(_code_name(key))
            return False, "尝试次数过多，请重新获取"
        shared_state.set_json(
            _code_name(key), asdict(item), max(1.0, item.expires_at - now)
        )
        left = MAX_ATTEMPTS - item.attempts
        return False, f"验证码不正确，还可尝试 {left} 次"


def pending_targets() -> int:
    """调试用：当前待核验的验证码数量。"""
    return shared_state.count_prefix(_CODE_PREFIX)


def reset() -> None:
    """清空验证码、冷却与设备/IP 计数（测试用）。"""
    shared_state.clear_prefix(_PREFIX)
