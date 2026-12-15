"""续传票据的字节预算。

分享 / 取件码的下载计次只给「第一段」扣一次，后续分段带票据免费。但票据本身
是可以重放的：拿到票据后反复发 ``Range: bytes=1-``（等于整包）就能无限下载。
所以每张票据只覆盖**一份文件**的传输量：

- 首个请求计次后按实际下发的字节数建立预算（文件大小 - 本次已发）；
- 后续 Range 分段从预算里扣，扣得动就按续传处理，不重复计次；
- 预算不够（重放整包、把同一份再来一遍）就当作新下载计次，并换一张新票据。

预算放进程内存：下载都在前台进程处理，重启后票据仍在（签名有效），只是预算
丢失——第一次续传会多计一次，之后重新建立，属于可接受的安全默认值。
"""

from __future__ import annotations

import hashlib
import threading
import time

# 票据基数：每个用户、每个分享/取件码各一张，正常并发量远小于这个数。
MAX_ENTRIES = 20000

_lock = threading.Lock()
# key -> (过期时间, 剩余可免费下发的字节数)
_budgets: dict[str, tuple[float, int]] = {}


def _key(ticket: str) -> str:
    return hashlib.sha256(ticket.encode("utf-8", "replace")).hexdigest()[:32]


def _prune(now: float) -> None:
    # 只在超出容量时清一轮过期项；平时不做全表扫描
    if len(_budgets) <= MAX_ENTRIES:
        return
    for key, (expires, _remaining) in list(_budgets.items()):
        if expires <= now:
            _budgets.pop(key, None)


def forget(ticket: str) -> None:
    if not ticket:
        return
    with _lock:
        _budgets.pop(_key(ticket), None)


def grant(ticket: str, total: int, used: int, ttl: float) -> int:
    """新票据的预算：一份文件减去本次已经下发的字节，返回剩余额度。"""
    total = max(0, int(total))
    used = max(0, int(used))
    remaining = max(0, total - used)
    now = time.time()
    with _lock:
        _prune(now)
        _budgets[_key(ticket)] = (now + max(1.0, float(ttl)), remaining)
    return remaining


def claim(ticket: str, need: int, ttl: float | None = None) -> bool:
    """从票据预算里扣一段；扣得动返回 True（视为续传），否则 False（应重新计次）。"""
    need = max(0, int(need))
    key = _key(ticket)
    now = time.time()
    with _lock:
        item = _budgets.get(key)
        if item is None:
            return False
        expires, remaining = item
        if expires <= now:
            _budgets.pop(key, None)
            return False
        if remaining < need:
            return False
        _budgets[key] = (expires, remaining - need)
        return True