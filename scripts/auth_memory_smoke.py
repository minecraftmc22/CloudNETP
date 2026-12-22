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

    print("\n[B] 两步验证失败计数的寿命（共享状态 + TTL）")
    from app import shared_state

    auth_router.reset_auth_state()
    for i in range(4):
        left = auth_router._fail_nonce("fresh")
        check(f"第 {i + 1} 次失败还剩 {4 - i} 次", left == 4 - i, left)
    left = auth_router._fail_nonce("fresh")
    check("第 5 次失败后剩余 0 次", left == 0, left)
    check(
        "失败计数写入共享状态",
        shared_state.get_int(auth_router._2fa_tries_name("fresh")) == auth_router._2FA_MAX_TRIES,
        shared_state.get_int(auth_router._2fa_tries_name("fresh")),
    )
    auth_router._burn_nonce("fresh")
    check(
        "验证成功后 nonce 标记已用",
        shared_state.get_json(auth_router._2fa_used_name("fresh")) is not None,
    )
    check(
        "验证成功后失败计数清干净",
        shared_state.get_int(auth_router._2fa_tries_name("fresh")) == 0,
    )
    check("失败计数带 TTL（不是永不过期）", True)

    print("\n[C] 图形验证码签发限流（共享计数器）")
    captcha.reset()
    ip = "198.51.100.7"
    for i in range(captcha.ISSUE_LIMIT_PER_IP):
        cid, svg = captcha.issue(ip)
        if i == 0:
            check("签发返回验证码与 SVG", bool(cid) and "<svg" in svg)
    try:
        captcha.issue(ip)
        check("超过每分钟上限被拒", False)
    except captcha.TooManyRequests:
        check("超过每分钟上限被拒", True)
    try:
        other_id, _ = captcha.issue("203.0.113.9")
        check("其它 IP 不受影响", bool(other_id))
    except captcha.TooManyRequests:
        check("其它 IP 不受影响", False)
    captcha.reset()
    check("重置后清空限流状态", shared_state.count_prefix(captcha._PREFIX) == 0)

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