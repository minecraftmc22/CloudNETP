# -*- coding: utf-8 -*-
"""群禁言回归：被禁言的人不能发消息，也不能靠「转发」绕过。

  A. 正常发消息成功
  B. 禁言后 send_message → 403
  C. 禁言后 forward 到被禁言的群 → 403（本次修复）
  D. 转发到另一个没禁言的群仍然可以（禁言按群生效）
  E. 禁言到期后可以继续转发

跑法：
    ./.venv/Scripts/python.exe scripts/chat_mute_smoke.py
"""

from __future__ import annotations

import os
import sys
import tempfile
from datetime import timedelta
from pathlib import Path

_TMP = Path(tempfile.mkdtemp(prefix="cloudnetp-mute-"))
os.environ.update(
    DATABASE_URL=f"sqlite:///{(_TMP / 'mute.db').as_posix()}",
    STORAGE_DIR=str(_TMP / "storage"),
    DB_FALLBACK_ENABLED="0",
    DB_PROBE_INTERVAL="0",
    DB_MIRROR_INTERVAL="0",
)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi import HTTPException  # noqa: E402
from sqlalchemy import select  # noqa: E402

from app import chat_service  # noqa: E402
from app.db import SessionLocal, engine, ensure_schema  # noqa: E402
from app.models import ChatConversation, ChatMember, User, utcnow  # noqa: E402
from app.security import hash_password  # noqa: E402

PASS = FAIL = 0


def check(name: str, ok: bool, extra: object = "") -> None:
    global PASS, FAIL
    if ok:
        PASS += 1
        print(f"  OK   {name} {extra}")
    else:
        FAIL += 1
        print(f"  FAIL {name}  ({extra})")


def denied(fn) -> int:
    try:
        fn()
    except HTTPException as exc:
        return exc.status_code
    return 0


def group(db, owner: User, member: User, title: str) -> ChatConversation:
    conv = ChatConversation(
        kind="group", title=title, owner_id=owner.id, created_at=utcnow(), updated_at=utcnow()
    )
    db.add(conv)
    db.flush()
    db.add_all(
        [
            ChatMember(conversation_id=conv.id, user_id=owner.id, role="owner", joined_at=utcnow()),
            ChatMember(conversation_id=conv.id, user_id=member.id, role="member", joined_at=utcnow()),
        ]
    )
    db.commit()
    db.refresh(conv)
    return conv


def main() -> int:
    ensure_schema(engine)
    with SessionLocal() as db:
        alice = User(username="mutealice", password_hash=hash_password("Smoke12345"), created_at=utcnow())
        bob = User(username="mutebob", password_hash=hash_password("Smoke12345"), created_at=utcnow())
        db.add_all([alice, bob])
        db.commit()
        db.refresh(alice)
        db.refresh(bob)

        g1 = group(db, alice, bob, "禁言测试群")
        g2 = group(db, alice, bob, "另一个群")

        print("\n[A] 正常发消息")
        msg = chat_service.send_message(db, bob, g1.id, kind="text", body="大家好")
        db.commit()
        check("未禁言时可以发消息", msg.id > 0, msg.id)

        print("\n[B] 禁言后发消息")
        member = db.scalars(
            select(ChatMember).where(
                ChatMember.conversation_id == g1.id, ChatMember.user_id == bob.id
            )
        ).one()
        member.mute_until = utcnow() + timedelta(hours=1)
        db.commit()
        code = denied(lambda: chat_service.send_message(db, bob, g1.id, kind="text", body="还能发吗"))
        check("禁言后发消息 403", code == 403, code)

        print("\n[C] 禁言后转发")
        code = denied(lambda: chat_service.forward(db, bob, msg.id, [g1.id]))
        check("禁言后转发到本群 403", code == 403, code)

        print("\n[D] 转发到没禁言的群")
        result = chat_service.forward(db, bob, msg.id, [g2.id])
        db.commit()
        check("另一个群不受影响", result.get("count") == 1, result.get("count"))

        print("\n[E] 禁言到期")
        member.mute_until = utcnow() - timedelta(minutes=1)
        db.commit()
        result = chat_service.forward(db, bob, msg.id, [g1.id])
        db.commit()
        check("到期后可以继续转发", result.get("count") == 1, result.get("count"))

    print(f"\n结果：{PASS} 通过，{FAIL} 失败")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())