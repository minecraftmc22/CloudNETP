# -*- coding: utf-8 -*-
"""回收站超期清理的配额回归：物理删除后 used_bytes 要跟着降。

  A. 造一个已删除超过保留期的文件 + 一个正常文件
  B. purge_expired 删掉回收站里那条
  C. used_bytes 重算成只剩正常文件的大小（以前会停在旧值，用户明明没文件却传不进去）

跑法：
    ./.venv/Scripts/python.exe scripts/trash_purge_smoke.py
"""

from __future__ import annotations

import hashlib
import os
import sys
import tempfile
from datetime import timedelta
from pathlib import Path

_TMP = Path(tempfile.mkdtemp(prefix="cloudnetp-purge-"))
os.environ.update(
    DATABASE_URL=f"sqlite:///{(_TMP / 'purge.db').as_posix()}",
    STORAGE_DIR=str(_TMP / "storage"),
    DB_FALLBACK_ENABLED="0",
    DB_PROBE_INTERVAL="0",
    DB_MIRROR_INTERVAL="0",
)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import select  # noqa: E402

from app import node_service as ns, storage  # noqa: E402
from app.db import SessionLocal, engine, ensure_schema  # noqa: E402
from app.models import Node, User, utcnow  # noqa: E402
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


def blob(data: bytes) -> tuple[str, int]:
    digest = hashlib.sha256(data).hexdigest()
    storage.ensure_blob_dirs(digest).write_bytes(data)
    return digest, len(data)


def main() -> int:
    ensure_schema(engine)
    with SessionLocal() as db:
        user = User(
            username="purgeuser",
            password_hash=hash_password("Smoke12345"),
            quota_bytes=10 * 1024**2,
            created_at=utcnow(),
        )
        db.add(user)
        db.commit()
        db.refresh(user)

        old_sha, old_size = blob(b"old-trash-" * 400)  # 4000 字节
        keep_sha, keep_size = blob(b"keep-me-" * 200)  # 1600 字节
        old = ns.create_file(db, user, None, "old.bin", old_sha, old_size, "application/octet-stream")
        keep = ns.create_file(db, user, None, "keep.bin", keep_sha, keep_size, "application/octet-stream")
        db.commit()
        old_id, keep_id = old.id, keep.id
        # 进回收站 40 天（保留期 30 天）
        old.deleted_at = utcnow() - timedelta(days=40)
        db.commit()
        user.used_bytes = 999_999  # 模拟历史计数虚高的状态
        db.commit()

        print("\n[A] 清理前的状态")
        check("回收站条目还在", db.get(Node, old_id) is not None)
        check("used_bytes 被写成虚高值", user.used_bytes == 999_999, user.used_bytes)

        print("\n[B] 超期清理")
        removed = ns.purge_expired(db, days=30)
        db.commit()
        db.expire_all()
        check("删掉了 1 条", removed == 1, removed)
        check("回收站条目已物理删除", db.get(Node, old_id) is None)
        check("正常文件还在", db.get(Node, keep_id) is not None)

        print("\n[C] 配额重算")
        db.refresh(user)
        check("used_bytes 降到只剩正常文件", user.used_bytes == keep_size, f"{user.used_bytes} != {keep_size}")
        check("被删文件不再占配额", user.used_bytes < old_size + keep_size)

    print(f"\n结果：{PASS} 通过，{FAIL} 失败")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())