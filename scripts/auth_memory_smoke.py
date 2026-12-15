# -*- coding: utf-8 -*-
"""验证码计数与内存限流表的回归。

  1. 邮箱验证码：输对不算失败；第 5 次输错立刻销毁，不会多给一次机会
  2. 两步验证的失败计数有寿命：过期 / 孤儿键会被清掉，成功验证也清两份表
  3. 图形验证码的签发日志按窗口裁剪，不会每个 IP 留一个永久键

跑法：
    ./.venv/Scripts/python.exe scripts/auth_memory_smoke.py
"""

from __future__ import annotations

import os
import sys
import tempfile
import time
from pathlib import Path

_TMP = Path(tempfile.mkdtemp(prefix="cloudnetp-auth-mem-"))
os.environ.update(
    DATABASE_URL=f"sqlite:///{(_TMP / 'mem.db').as_posix()}",
    STORAGE_DIR=str(_TMP / "storage"),
    DB_FALLBACK_ENABLED="0",
    DB_PROBE_INTERVAL="0",
    DB_MIRROR_INTERVAL="0",
)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import captcha, email_code  # noqa: E402
from app.routers import auth as auth_router  # noqa: E402

PASS = FAIL = 0


def check(name: str, ok: bool, extra: object = "") -> None:
    global PASS, FAIL
    if ok:
        PASS += 1
        print(f"  OK   {name} {extra}")
    else:
        FAIL += 1
        print(f"  FAIL {name}  ({extra})")


def issue_code(scene: str, target: str, code: str) -> None:
    key = email_code._key(scene, target)
    now = time.time()
    email_code._codes[key] = email_code.Challenge(
        code=code, expires_at=now + 300, sent_at=now
    )


def main() -> int:
    print("\n[A] 邮箱验证码：先比对后计数")
    issue_code("reset", "a@example.com", "123456")
    ok, msg = email_code.verify("reset", "a@example.com", "000000")
    check("第 1 次输错还可尝试 4 次", not ok and "4 次" in msg, msg)
    ok, msg = email_code.verify("reset", "a@example.com", "123456")
    check("输对直接通过", ok, msg)
    check("通过后立即作废", email_code._key("reset", "a@example.com") not in email_code._codes)

    issue_code("reset", "b@example.com", "654321")
    for i in range(4):
        ok, msg = email_code.verify("reset", "b@example.com", "000000")
        check(f"第 {i + 1} 次输错", not ok, msg)
    ok, msg = email_code.verify("reset", "b@example.com", "000000")
    check("第 5 次输错直接锁定", not ok and "尝试次数过多" in msg, msg)
    check("第 5 次就销毁验证码", email_code._key("reset", "b@example.com") not in email_code._codes)
    ok, msg = email_code.verify("reset", "b@example.com", "654321")
    check("第 6 次连正确码也不认", not ok and "已失效" in msg, msg)

    print("\n[B] 两步验证失败计数的寿命")
    now = time.time()
    with auth_router._2fa_lock:
        auth_router._2fa_tries.update({"live": 2, "stale": 3, "orphan": 1})
        auth_router._2fa_tries_exp.update({"live": now + 900, "stale": now - 1})
        auth_router._purge_2fa(now)
        check("保留未到期的计数", auth_router._2fa_tries.get("live") == 2, auth_router._2fa_tries)
        check("清掉过期的计数", "stale" not in auth_router._2fa_tries, auth_router._2fa_tries)
        check("清掉没有过期记录的孤儿键", "orphan" not in auth_router._2fa_tries, auth_router._2fa_tries)
    auth_router._fail_nonce("fresh")
    with auth_router._2fa_lock:
        check("新失败会登记过期时间", "fresh" in auth_router._2fa_tries_exp)
    auth_router._burn_nonce("fresh")
    with auth_router._2fa_lock:
        check("验证成功后两张表都清干净", "fresh" not in auth_router._2fa_tries and "fresh" not in auth_router._2fa_tries_exp)

    print("\n[C] 图形验证码签发日志")
    now = time.time()
    with captcha._lock:
        captcha._issue_log["203.0.113.9"] = [now - 120]
        captcha._issue_log["198.51.100.7"] = [now - 1]
        captcha._purge(now)
        check("清掉窗口外的 IP", "203.0.113.9" not in captcha._issue_log, list(captcha._issue_log))
        check("保留窗口内的 IP", "198.51.100.7" in captcha._issue_log, list(captcha._issue_log))

    print("\n[D] 取件码限流：输对不清空试错桶")
    from collections import deque

    from fastapi import HTTPException

    from app import quick_service as qs

    ip = "203.0.113.200"
    qs._pickup_tries.pop(ip, None)
    stamp = time.time()
    qs._pickup_tries[ip] = deque([stamp - i for i in range(qs._PICKUP_LIMIT)])
    try:
        qs.pickup_guard(ip)
        check("打满后立即 429", False)
    except HTTPException as exc:
        check("打满后立即 429", exc.status_code == 429, exc.status_code)
    qs.pickup_hit(ip)  # 命中一条合法取件码
    try:
        qs.pickup_guard(ip)
        check("命中合法码后仍然限流", False)
    except HTTPException as exc:
        check("命中合法码后仍然限流", exc.status_code == 429, exc.status_code)

    print(f"\n结果：{PASS} 通过，{FAIL} 失败")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())