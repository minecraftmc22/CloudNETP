"""检查 GitHub main 分支有没有新版本。

只读取远端信息并缓存，**不会拉代码、不会重启服务**。运行环境限制：
- GitHub 直连不通时，可在 .env 配置 UPDATE_PROXY（例如 http://127.0.0.1:7897）。
- 未登录 GitHub API 有每小时 60 次的限额，这里默认缓存 10 分钟。
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from . import shared_state
from .config import BASE_DIR, settings

log = logging.getLogger("uvicorn.error").getChild("cloudnetp.update")

CACHE_TTL = 600  # 成功结果缓存 10 分钟
FAIL_TTL = 60  # 失败结果只缓存 1 分钟，网络恢复后能尽快重试
FORCE_COOLDOWN = 30  # 手动强制刷新最快 30 秒一次

_lock = threading.Lock()
_cache: dict = {"at": 0.0, "ttl": 0, "payload": None}
_last_force = 0.0
_token_cache: str | None = None


def _github_token() -> str:
    """只使用显式配置的 UPDATE_TOKEN；不自动向 git 凭据管理器索取（无终端时会弹窗/卡住）。"""
    global _token_cache
    if _token_cache is None:
        _token_cache = settings.UPDATE_TOKEN or ""
    return _token_cache


def _headers() -> dict:
    headers = {
        "User-Agent": "CloudNETP-update-check",
        "Accept": "application/vnd.github+json",
    }
    token = _github_token()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _openers() -> list[urllib.request.OpenerDirector]:
    """优先走配置的代理，失败再试直连；没配代理就只直连。"""
    proxy = settings.UPDATE_PROXY
    handlers = []
    if proxy:
        handlers.append(
            urllib.request.build_opener(
                urllib.request.ProxyHandler({"http": proxy, "https": proxy})
            )
        )
    handlers.append(urllib.request.build_opener(urllib.request.ProxyHandler({})))
    return handlers


def _fetch_json(url: str, timeout: int = 10) -> dict:
    last_error: Exception | None = None
    for opener in _openers():
        req = urllib.request.Request(
            url,
            headers=_headers(),
        )
        try:
            with opener.open(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            last_error = exc
            if exc.code == 404:
                raise
        except Exception as exc:  # noqa: BLE001 - 网络层异常统一转成检查失败
            last_error = exc
    raise last_error or RuntimeError("无法连接 GitHub")


def _version_parts(text: str | None) -> tuple[int, ...]:
    if not text:
        return ()
    return tuple(int(x) for x in re.findall(r"\d+", text)[:3])


def _friendly_error(exc: Exception) -> str:
    if isinstance(exc, urllib.error.HTTPError):
        if exc.code == 401:
            return "GitHub 令牌无效或已过期，请更新 UPDATE_TOKEN"
        if exc.code == 403:
            return "GitHub 接口限流（每小时 60 次）或令牌权限不足，稍后再试"
        if exc.code == 404:
            return "仓库不可访问：私有仓库请在 .env 配置 UPDATE_TOKEN"
        return f"GitHub 返回 {exc.code}"
    if isinstance(exc, TimeoutError):
        return "连接 GitHub 超时"
    reason = getattr(exc, "reason", exc)
    return f"无法连接 GitHub：{reason}"


def _check_remote() -> dict:
    repo = settings.UPDATE_REPO
    commit = _fetch_json(f"https://api.github.com/repos/{repo}/commits/main")
    contents = _fetch_json(
        f"https://api.github.com/repos/{repo}/contents/app/config.py?ref=main"
    )

    latest = None
    content = contents.get("content")
    if content:
        try:
            text = base64.b64decode(content).decode("utf-8", errors="ignore")
            matched = re.search(r'VERSION:\s*str\s*=\s*"([0-9]+(?:\.[0-9]+)*)"', text)
            if matched:
                latest = matched.group(1)
        except (ValueError, TypeError):
            latest = None

    commit_info = commit.get("commit", {}) if isinstance(commit, dict) else {}
    author = commit_info.get("author", {}) if isinstance(commit_info, dict) else {}
    message = (commit_info.get("message") or "").strip().splitlines()
    payload = {
        "ok": True,
        "current": settings.VERSION,
        "latest": latest,
        "hasUpdate": bool(latest)
        and _version_parts(latest) > _version_parts(settings.VERSION),
        "commit": {
            "sha": commit.get("sha", "")[:12] if isinstance(commit, dict) else "",
            "message": message[0][:200] if message else "",
            "date": author.get("date"),
            "url": commit.get("html_url") if isinstance(commit, dict) else None,
        },
        "checkedAt": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "cached": False,
        "error": None if latest else "读取版本号失败，只能看到最新提交",
    }
    return payload


_fetch_lock = threading.Lock()


def check(force: bool = False) -> dict:
    """返回检查结果；force 仅管理员可用（由路由层限制）。

    远端请求放在单飞锁里：普通用户同时点「检查更新」时只发一次 GitHub 请求，
    后到的等前一个写完缓存后直接读结果，不再各自打上游。
    """
    global _last_force
    now = time.time()
    with _lock:
        cached = _cache["payload"]
        fresh = cached and now - _cache["at"] < _cache["ttl"]
        if fresh and not force:
            result = dict(cached)
            result["cached"] = True
            return result
        if force and now - _last_force < FORCE_COOLDOWN and cached:
            result = dict(cached)
            result["cached"] = True
            result["throttled"] = True
            return result
        if force:
            _last_force = now

    with _fetch_lock:
        # 排队期间可能已经有别的请求刷新过缓存了；但 force 请求必须真正回源，
        # 否则「强制检查」永远读到上一次的缓存。
        with _lock:
            cached = _cache["payload"]
            if cached and not force and time.time() - _cache["at"] < _cache["ttl"]:
                result = dict(cached)
                result["cached"] = True
                return result
        try:
            payload = _check_remote()
            ttl = CACHE_TTL
        except Exception as exc:  # noqa: BLE001
            payload = {
                "ok": False,
                "current": settings.VERSION,
                "latest": None,
                "hasUpdate": False,
                "commit": None,
                "checkedAt": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                "cached": False,
                "error": _friendly_error(exc),
            }
            ttl = FAIL_TTL

        with _lock:
            _cache.update({"at": time.time(), "ttl": ttl, "payload": payload})
    return payload


# --------------------------------------------------------------------------- #
# 真正执行更新（手动 / 自动共用）
# --------------------------------------------------------------------------- #
_apply_lock = threading.Lock()
_auto_started = False


def _git(root: Path, args: list[str], timeout: int = 180) -> subprocess.CompletedProcess:
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never")
    return subprocess.run(
        ["git", *args],
        cwd=str(root),
        capture_output=True,
        text=True,
        timeout=timeout,
        env=env,
        check=False,
    )


def _git_error(result: subprocess.CompletedProcess) -> str:
    text = (result.stderr or result.stdout or "").strip()
    return text[-600:] if text else f"git 退出码 {result.returncode}"


def _read_local_version(root: Path) -> str | None:
    try:
        text = (root / "app" / "config.py").read_text(encoding="utf-8")
    except OSError:
        return None
    matched = re.search(r'VERSION:\s*str\s*=\s*"([0-9]+(?:\.[0-9]+)*)"', text)
    return matched.group(1) if matched else None


def _file_hash(path: Path) -> str:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return ""


def _schedule_restart() -> str:
    """返回 spawn / reload / skipped / failed。

    开发模式（RELOAD=true）由 uvicorn 的 WatchFiles 自动重载；
    生产模式拉起一个独立 helper，等端口释放后用同一个解释器重启 main.py。
    """
    if settings.RELOAD or os.environ.get("CLOUDNETP_RELOAD") == "1":
        return "reload"
    if os.environ.get("CLOUDNETP_RESTART_CMD"):
        flags = 0
        if os.name == "nt":
            flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
        subprocess.Popen(
            os.environ["CLOUDNETP_RESTART_CMD"],
            cwd=str(BASE_DIR),
            shell=True,
            creationflags=flags,
        )
        return "spawn"
    try:
        helper = BASE_DIR / "scripts" / "restart_helper.py"
        flags = 0
        if os.name == "nt":
            flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
        subprocess.Popen(
            [sys.executable, str(helper), str(os.getpid())],
            cwd=str(BASE_DIR),
            creationflags=flags,
            close_fds=True,
        )
        return "spawn"
    except OSError:
        return "failed"


def _exit_after(delay: float = 2.0) -> None:
    threading.Timer(delay, lambda: os._exit(0)).start()


def apply_update(
    *,
    restart: bool = True,
    trigger: str = "manual",
    root: Path | None = None,
) -> dict:
    """git fetch + merge --ff-only origin/main；工作区有未提交改动时强制丢弃后更新。"""
    base = Path(root or BASE_DIR)
    if not (base / ".git").exists():
        return {"ok": False, "updated": False, "error": "当前目录不是 git 仓库，无法自动更新"}

    with _apply_lock:
        try:
            branch = _git(base, ["rev-parse", "--abbrev-ref", "HEAD"], timeout=20).stdout.strip()
            if branch != "main":
                return {
                    "ok": False,
                    "updated": False,
                    "error": f"当前分支是 {branch or '未知'}，只支持在 main 分支自动更新",
                }

            fetch = _git(base, ["fetch", "--quiet", "origin", "main"], timeout=180)
            if fetch.returncode != 0:
                return {"ok": False, "updated": False, "error": f"拉取失败：{_git_error(fetch)}"}

            local = _git(base, ["rev-parse", "HEAD"], timeout=20).stdout.strip()
            remote = _git(base, ["rev-parse", "origin/main"], timeout=20).stdout.strip()
            if not remote:
                return {"ok": False, "updated": False, "error": "读不到 origin/main，请检查远端配置"}

            # 工作区有未提交改动时不再拦更新：先丢弃本地改动，再继续快进/对齐远端。
            dirty = _git(base, ["status", "--porcelain", "--untracked-files=no"], timeout=20).stdout.strip()
            forced = False
            forced_files: list[str] = []
            forced_reasons: list[str] = []
            if dirty:
                forced_files = [line.strip() for line in dirty.splitlines()[:8]]
                forced = True
                forced_reasons.append("dirty")
                reset = _git(base, ["reset", "--hard", "HEAD"], timeout=120)
                if reset.returncode != 0:
                    return {
                        "ok": False,
                        "updated": False,
                        "error": f"强制还原本地改动失败：{_git_error(reset)}",
                    }

            if local == remote:
                if forced:
                    return {
                        "ok": True,
                        "updated": False,
                        "forced": True,
                        "forcedReasons": forced_reasons,
                        "files": forced_files,
                        "fromVersion": _read_local_version(base),
                        "toVersion": _read_local_version(base),
                        "commit": remote[:12],
                        "message": "已强制丢弃未提交改动，当前已经是最新版本",
                    }
                return {
                    "ok": True,
                    "updated": False,
                    "fromVersion": _read_local_version(base),
                    "toVersion": _read_local_version(base),
                    "commit": remote[:12],
                    "message": "已经是最新版本",
                }

            from_version = _read_local_version(base)
            req_before = _file_hash(base / "requirements.txt")
            merge = _git(base, ["merge", "--ff-only", "origin/main"], timeout=120)
            if merge.returncode != 0:
                # 本地提交与远端分叉时也按「强制更新」处理：直接对齐到远端 main
                reset = _git(base, ["reset", "--hard", "origin/main"], timeout=120)
                if reset.returncode != 0:
                    return {
                        "ok": False,
                        "updated": False,
                        "error": f"合并失败：{_git_error(merge)}；强制更新也失败：{_git_error(reset)}",
                    }
                forced = True
                forced_reasons.append("diverged")

            to_version = _read_local_version(base)
            deps = "unchanged"
            if _file_hash(base / "requirements.txt") != req_before:
                pip = subprocess.run(
                    [sys.executable, "-m", "pip", "install", "-r", "requirements.txt"],
                    cwd=str(base),
                    capture_output=True,
                    text=True,
                    timeout=300,
                    check=False,
                    env=dict(os.environ, PIP_DISABLE_PIP_VERSION_CHECK="1"),
                )
                if pip.returncode != 0:
                    return {
                        "ok": False,
                        "updated": True,
                        "fromVersion": from_version,
                        "toVersion": to_version,
                        "error": "代码已更新，但依赖安装失败，请手动执行 pip install -r requirements.txt",
                        "detail": (pip.stderr or pip.stdout or "")[-600:],
                    }
                deps = "installed"

            restart_state = _schedule_restart() if restart else "skipped"
            # 热重载模式退出 worker，由 uvicorn reloader 拉起新代码；生产模式由 helper 拉起
            if restart and restart_state in {"spawn", "reload"}:
                _exit_after(2.0)

            message = "更新完成" + ("，服务正在重启" if restart_state in {"spawn", "reload"} else "，请手动重启服务")
            if forced:
                message = "已强制更新到最新版本" + (
                    "，服务正在重启" if restart_state in {"spawn", "reload"} else "，请手动重启服务"
                )
            result = {
                "ok": True,
                "updated": True,
                "trigger": trigger,
                "fromVersion": from_version,
                "toVersion": to_version,
                "commit": remote[:12],
                "deps": deps,
                "restart": restart_state,
                "message": message,
            }
            if forced:
                result["forced"] = True
                result["forcedReasons"] = forced_reasons
                result["files"] = forced_files
            return result
        except subprocess.TimeoutExpired:
            return {"ok": False, "updated": False, "error": "git 操作超时，请检查网络后重试"}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "updated": False, "error": f"更新失败：{exc}"}


def start_auto_watcher() -> None:
    """后台线程：按管理员配置的节奏自动更新（间隔或每天固定时刻）。"""
    global _auto_started
    if _auto_started:
        return
    _auto_started = True
    threading.Thread(target=_auto_loop, name="cloudnetp-auto-update", daemon=True).start()


def _schedule_config(db) -> tuple[bool, int, tuple[int, int] | None]:
    """读（开关，间隔小时，每天时刻）。时刻非法时按未配置处理。"""
    from . import settings_store

    enabled = settings_store.get_flag(db, "auto_update")
    interval = settings_store.get_int(db, "auto_update_interval_hours") or 6
    interval = max(1, min(168, interval))
    at_time: tuple[int, int] | None = None
    raw = (settings_store.get_value(db, "auto_update_time") or "").strip()
    parts = raw.split(":")
    if len(parts) == 2 and all(
        p.isascii() and p.isdigit() and len(p) == 2 for p in parts
    ):
        hour, minute = (int(p) for p in parts)
        if hour <= 23 and minute <= 59:
            at_time = (hour, minute)
    return enabled, interval, at_time


def _auto_due(at_time: tuple[int, int] | None, interval_hours: int, last_run: float, now: float) -> bool:
    """时刻模式：到了今天的 HH:MM 且今天这一趟还没跑过；间隔模式：距上次 ≥ 间隔。"""
    if at_time:
        target = (
            datetime.now()
            .replace(hour=at_time[0], minute=at_time[1], second=0, microsecond=0)
            .timestamp()
        )
        return now >= target and last_run < target
    return now - last_run >= interval_hours * 3600


def _auto_once(last_run: float) -> float:
    """跑一轮自动更新判断，返回新的 last_run。

    「已是最新」也返回当前时间：以前只在更新成功/失败时记时间，结果已是最新时
    每个 60 秒循环都会再 git fetch 一次。拆成函数是为了回归脚本能直接调。
    """
    from . import db_failover

    db = db_failover.current_sessionmaker()()
    try:
        enabled, interval, at_time = _schedule_config(db)
    finally:
        db.close()
    now = time.time()
    if enabled and _auto_due(at_time, interval, last_run, now):
        # 直接 git fetch + 快进即可判断并更新，不依赖 GitHub API 令牌
        apply_update(restart=True, trigger="auto")
        return time.time()
    return last_run


def _auto_loop() -> None:
    time.sleep(300)  # 启动后先稳 5 分钟，避免开机就折腾
    last_run = 0.0
    # 多实例只让 leader 执行自动更新/重启，避免各实例轮流 pull、重启打群架
    leader = shared_state.LeaderLease("leader:auto-update", ttl=600)
    while True:
        try:
            if leader.try_acquire():
                last_run = _auto_once(last_run)
        except Exception:  # noqa: BLE001 - 后台任务不能把服务带崩
            pass
        time.sleep(60)


def start_startup_check() -> None:
    """服务启动后自动检查一次更新（管理员开了开关才真正请求）。"""
    if os.environ.get("CLOUDNETP_STARTUP_CHECK_DONE") == "1":
        return
    os.environ["CLOUDNETP_STARTUP_CHECK_DONE"] = "1"

    def _run() -> None:
        time.sleep(45)  # 等数据库与网络栈就绪
        try:
            from . import db_failover, settings_store

            leader = shared_state.LeaderLease("leader:startup-update-check", ttl=120)
            if not leader.try_acquire():
                return
            db = db_failover.current_sessionmaker()()
            try:
                enabled = settings_store.get_flag(db, "startup_update_check")
            finally:
                db.close()
            if not enabled:
                return
            result = check(force=True)
            if result.get("hasUpdate"):
                log.info("启动检查：发现新版本 %s（当前 %s）", result.get("latest"), result.get("current"))
            elif result.get("ok"):
                log.info("启动检查：已是最新版本 %s", result.get("current"))
            else:
                log.warning("启动检查：失败（%s）", result.get("error"))
        except Exception:  # noqa: BLE001
            log.exception("启动检查更新出错")

    threading.Thread(target=_run, name="cloudnetp-startup-check", daemon=True).start()
