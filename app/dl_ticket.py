"""续传票据的字节预算。

分享 / 取件码的下载计次只给「第一段」扣一次，后续分段带票据免费。但票据本身
是可以重放的：拿到票据后反复发 ``Range: bytes=1-``（等于整包）就能无限下载。
所以每张票据只覆盖**一份文件**的传输量：

- 首个请求计次后按实际下发的字节数建立预算（文件大小 - 本次已发）；
- 后续 Range 分段从预算里扣，扣得动就按续传处理，不重复计次；
- 预算不够（重放整包、把同一份再来一遍）就当作新下载计次，并换一张新票据。

多实例下预算放共享运行态（shared_state：单实例默认进程内存、MySQL 或
SHARED_STATE_BACKEND=db 落库），A 实例首段建立预算、B 实例续传同样能原子扣减；
重启/过期后预算丢失，第一次续传会多计一次，之后重新建立，属于安全默认值。
"""

from __future__ import annotations

import hashlib

from . import shared_state

MAX_ENTRIES = 20000
_PREFIX = "dlt:"


class _BudgetView:
    """测试/兼容视图：旧代码直接对 _budgets 做 clear()/len()。"""

    def clear(self) -> None:
        shared_state.clear_prefix(_PREFIX)

    def __len__(self) -> int:
        return shared_state.count_prefix(_PREFIX)


_budgets = _BudgetView()


def _key(ticket: str) -> str:
    return _PREFIX + hashlib.sha256(ticket.encode("utf-8", "replace")).hexdigest()[:32]


def forget(ticket: str) -> None:
    if not ticket:
        return
    shared_state.delete(_key(ticket))


def grant(ticket: str, total: int, used: int, ttl: float) -> int:
    """新票据的预算：一份文件减去本次已经下发的字节，返回剩余额度。"""
    total = max(0, int(total))
    used = max(0, int(used))
    remaining = max(0, total - used)
    if ticket:
        shared_state.set_int(_key(ticket), remaining, max(1.0, float(ttl)))
        # 硬上限：防止攻击者在 TTL 内不断换票据把状态表撑大
        shared_state.limit_prefix(_PREFIX, MAX_ENTRIES)
    return remaining


def claim(ticket: str, need: int, ttl: float | None = None) -> bool:
    """从票据预算里扣一段；扣得动返回 True（视为续传），否则 False（应重新计次）。"""
    if not ticket:
        return False
    need = max(0, int(need))
    return shared_state.take_int(_key(ticket), need)
