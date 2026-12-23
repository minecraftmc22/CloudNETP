"""站点人机验证：内置图形验证码 / Google reCAPTCHA v2 / v3 / Cloudflare Turnstile。

配置保存在 system_settings 的 ``captcha_config`` JSON 里：
- 站点密钥是公开值，前端会拿到；
- Secret 属于凭据，沿用 ``secret_box`` 加密存库（purpose 固定 ``captcha``），
  管理接口只回掩码，原文不出服务端。

默认使用内置图形验证码（``app/captcha.py``）。外部服务商只有站点密钥与 Secret
都配齐才会生效；配置不完整时自动回退内置图形验证码，避免把登录入口锁死。
"""

from __future__ import annotations

import json
import logging
import os
import urllib.parse
import urllib.request

from sqlalchemy.orm import Session

from . import secret_box, settings_store

log = logging.getLogger("uvicorn.error").getChild("cloudnetp.human_verify")

STORE_KEY = "captcha_config"
PURPOSE = "captcha"

PROVIDERS = ("builtin", "recaptcha_v2", "recaptcha_v3", "turnstile")
DEFAULT_SCORE = 0.5
MIN_SCORE = 0.1
MAX_SCORE = 1.0

TEXT_FIELDS = ("recaptchaV2SiteKey", "recaptchaV3SiteKey", "turnstileSiteKey")
SECRET_FIELDS = ("recaptchaV2Secret", "recaptchaV3Secret", "turnstileSecret")
DEFAULT_RECAPTCHA_URL = "https://www.google.com/recaptcha/api/siteverify"
DEFAULT_TURNSTILE_URL = "https://challenges.cloudflare.com/turnstile/v0/siteverify"
TIMEOUT = 6.0

_PROVIDER_LABELS = {
    "recaptcha_v2": "reCAPTCHA v2",
    "recaptcha_v3": "reCAPTCHA v3",
    "turnstile": "Cloudflare Turnstile",
}
_REQUIRED_FIELDS = {
    "recaptcha_v2": ("recaptchaV2SiteKey", "recaptchaV2Secret"),
    "recaptcha_v3": ("recaptchaV3SiteKey", "recaptchaV3Secret"),
    "turnstile": ("turnstileSiteKey", "turnstileSecret"),
}


def _read_store(db: Session) -> dict:
    raw = settings_store.get_value(db, STORE_KEY) or ""
    if not raw.strip():
        return {}
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _provider_of(raw: dict) -> str:
    provider = str(raw.get("provider") or "builtin").strip()
    return provider if provider in PROVIDERS else "builtin"


def _score_of(raw: dict) -> float:
    try:
        score = float(raw.get("recaptchaV3Score", DEFAULT_SCORE))
    except (TypeError, ValueError):
        return DEFAULT_SCORE
    return max(MIN_SCORE, min(MAX_SCORE, score))


def _decrypt(raw: dict) -> dict:
    """把落库配置还原成明文（只保留认识的键，脏数据不参与判定）。"""
    data: dict = {"provider": _provider_of(raw), "recaptchaV3Score": _score_of(raw)}
    for field in TEXT_FIELDS:
        data[field] = str(raw.get(field) or "").strip()
    for field in SECRET_FIELDS:
        stored = str(raw.get(field) or "")
        data[field] = secret_box.decrypt(stored, PURPOSE) if stored else ""
    return data


def _ready(provider: str, cfg: dict) -> bool:
    if provider == "builtin":
        return True
    fields = _REQUIRED_FIELDS.get(provider)
    return bool(fields and all(str(cfg.get(field) or "").strip() for field in fields))


def active_provider(db: Session) -> tuple[str, dict]:
    """返回当前实际生效的服务商与明文配置；外部配置不完整时回退 builtin。"""
    cfg = _decrypt(_read_store(db))
    provider = cfg["provider"]
    if provider != "builtin" and not _ready(provider, cfg):
        return "builtin", cfg
    return provider, cfg


def public_config(db: Session) -> dict:
    """给公开登录页的配置：只包含站点密钥等公开字段，绝不下发 Secret。"""
    provider, cfg = active_provider(db)
    if provider == "builtin":
        return {"provider": "builtin"}
    if provider == "recaptcha_v2":
        return {"provider": provider, "siteKey": cfg["recaptchaV2SiteKey"]}
    if provider == "recaptcha_v3":
        return {"provider": provider, "siteKey": cfg["recaptchaV3SiteKey"]}
    return {"provider": provider, "siteKey": cfg["turnstileSiteKey"]}


def admin_snapshot(db: Session) -> dict:
    """后台配置快照：Secret 只回布尔值与掩码。"""
    raw = _read_store(db)
    cfg = _decrypt(raw)
    provider = cfg["provider"]
    return {
        "provider": provider,
        "activeProvider": active_provider(db)[0],
        "ready": _ready(provider, cfg),
        "recaptchaV2SiteKey": cfg["recaptchaV2SiteKey"],
        "hasRecaptchaV2Secret": bool(cfg["recaptchaV2Secret"]),
        "recaptchaV2SecretMask": secret_box.mask_secret(cfg["recaptchaV2Secret"]),
        "recaptchaV3SiteKey": cfg["recaptchaV3SiteKey"],
        "hasRecaptchaV3Secret": bool(cfg["recaptchaV3Secret"]),
        "recaptchaV3SecretMask": secret_box.mask_secret(cfg["recaptchaV3Secret"]),
        "recaptchaV3Score": cfg["recaptchaV3Score"],
        "turnstileSiteKey": cfg["turnstileSiteKey"],
        "hasTurnstileSecret": bool(cfg["turnstileSecret"]),
        "turnstileSecretMask": secret_box.mask_secret(cfg["turnstileSecret"]),
        "providers": list(PROVIDERS),
    }


def save(db: Session, patch: dict) -> dict:
    """保存后台配置；不 commit，由调用方写审计后统一提交。"""
    if not isinstance(patch, dict):
        raise ValueError("人机验证配置格式不正确")
    current = dict(_read_store(db))
    # 先规范化旧数据，避免脏 provider 一直留在库里
    current["provider"] = _provider_of(current)

    if "provider" in patch:
        provider = str(patch.get("provider") or "").strip()
        if provider not in PROVIDERS:
            raise ValueError("不支持的人机验证方式")
        current["provider"] = provider

    if "recaptchaV3Score" in patch:
        try:
            score = float(patch.get("recaptchaV3Score"))
        except (TypeError, ValueError):
            raise ValueError("reCAPTCHA v3 分数阈值必须是 0.1–1.0 之间的数字") from None
        if not (MIN_SCORE <= score <= MAX_SCORE):
            raise ValueError("reCAPTCHA v3 分数阈值必须是 0.1–1.0 之间的数字")
        current["recaptchaV3Score"] = f"{score:.2f}".rstrip("0").rstrip(".")

    for field in TEXT_FIELDS:
        if field not in patch:
            continue
        text = str(patch.get(field) or "").strip()
        if text:
            current[field] = text[:2048]
        else:
            current.pop(field, None)

    for field in SECRET_FIELDS:
        if field not in patch:
            continue
        raw = str(patch.get(field) or "").strip()
        if not raw or raw == "__keep__":
            continue
        current[field] = secret_box.encrypt(raw, PURPOSE)

    effective = _decrypt(current)
    provider = effective["provider"]
    if provider != "builtin" and not _ready(provider, effective):
        label = _PROVIDER_LABELS[provider]
        raise ValueError(f"请填写 {label} 的站点密钥和密钥后再启用")

    settings_store.set_value(db, STORE_KEY, json.dumps(current, ensure_ascii=False))
    # 尚未 commit 时也要让快照读到新写入的行；由调用方审计后统一提交
    db.flush()
    return admin_snapshot(db)


def clear(db: Session) -> None:
    settings_store.set_value(db, STORE_KEY, "")


def _opener_for(url: str) -> urllib.request.OpenerDirector:
    """本机模拟验证地址（测试用）强制直连；其它目标按系统代理环境变量走。"""
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    if host in {"127.0.0.1", "localhost", "::1"}:
        return urllib.request.build_opener(urllib.request.ProxyHandler({}))
    return urllib.request.build_opener()


def _post_verify(url: str, data: dict) -> dict:
    body = urllib.parse.urlencode(data).encode("utf-8")
    req = urllib.request.Request(url, data=body, method="POST")
    req.add_header("Content-Type", "application/x-www-form-urlencoded")
    req.add_header("Accept", "application/json")
    req.add_header("User-Agent", "CloudNETP-HumanVerify")
    with _opener_for(url).open(req, timeout=TIMEOUT) as resp:
        raw = resp.read(128 * 1024)
    try:
        parsed = json.loads(raw.decode("utf-8", "replace"))
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def verify_token(db: Session, token: str, ip: str, action: str) -> tuple[bool, str]:
    """向外部服务商核验一次性 token。失败原因可直接展示给用户。"""
    provider, cfg = active_provider(db)
    if provider == "builtin":
        return False, "人机验证配置已变化，请刷新页面重试"
    if provider not in _REQUIRED_FIELDS:
        return False, "人机验证方式不可用"
    token = (token or "").strip()
    if not token:
        return False, "请完成人机验证"

    if provider in ("recaptcha_v2", "recaptcha_v3"):
        url = os.environ.get("CLOUDNETP_RECAPTCHA_VERIFY_URL", DEFAULT_RECAPTCHA_URL)
        secret = cfg["recaptchaV2Secret"] if provider == "recaptcha_v2" else cfg["recaptchaV3Secret"]
        payload = {"secret": secret, "response": token}
        if ip:
            payload["remoteip"] = ip
    else:
        url = os.environ.get("CLOUDNETP_TURNSTILE_VERIFY_URL", DEFAULT_TURNSTILE_URL)
        payload = {"secret": cfg["turnstileSecret"], "response": token}
        if ip:
            payload["remoteip"] = ip

    try:
        result = _post_verify(url, payload)
    except Exception as exc:  # noqa: BLE001 - 网络异常统一按验证服务不可用处理
        log.warning("人机验证服务请求失败（%s）：%s", provider, exc)
        return False, "人机验证服务暂时不可用，请稍后再试"

    if not result.get("success"):
        log.info("人机验证未通过（%s）：%s", provider, result.get("error-codes") or "")
        return False, "人机验证未通过，请重试"

    if provider == "recaptcha_v3":
        got_action = str(result.get("action") or "")
        if not got_action or (action and got_action != action):
            return False, "人机验证校验失败，请刷新后重试"
        try:
            score = float(result.get("score"))
        except (TypeError, ValueError):
            score = 0.0
        if score < float(cfg["recaptchaV3Score"]):
            return False, "人机验证评分过低，请重试"
    return True, ""


def verify_request(db: Session, request, payload, action: str) -> tuple[bool, str]:
    """统一核验入口：内置图形码走 ``captcha.verify``，外部服务商校验 token。"""
    provider, _cfg = active_provider(db)
    if provider == "builtin":
        # 运行时取模块属性，测试里的 monkeypatch（captcha.verify = ...）仍然生效
        from . import captcha as cap

        return cap.verify(payload.captcha_id, payload.captcha)
    token = str(getattr(payload, "captcha_token", "") or "").strip()
    if not token:
        return False, "请完成人机验证"
    from .security import client_ip

    return verify_token(db, token, client_ip(request), action)
