# -*- coding: utf-8 -*-
"""WebDAV 不暴露快传暂存节点（``Node.quick_owned``）回归。

快传的暂存文件不占用户配额、也不属于「我的文件」，网盘列表与搜索都过滤了它；
WebDAV 的路径解析 / 目录列表如果漏了同一个过滤，挂载后就能看到并改删这些文件。

  A. 根目录列表只出现正常文件
  B. 按名字找快传节点返回 None；正常文件（含大小写）能命中
  C. 路径解析对快传节点视为不存在

跑法：
    ./.venv/Scripts/python.exe scripts/dav_quick_owned_smoke.py
"""

from __future__ import annotations

import hashlib
import os
import sys
import tempfile
from pathlib import Path

_TMP = Path(tempfile.mkdtemp(prefix="cloudnetp-dav-qo-"))
os.environ.update(
    DATABASE_URL=f"sqlite:///{(_TMP / 'dav.db').as_posix()}",
    STORAGE_DIR=str(_TMP / "storage"),
    DB_FALLBACK_ENABLED="0",
    DB_PROBE_INTERVAL="0",
    DB_MIRROR_INTERVAL="0",
)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import dav_service as dav, node_service as ns, storage  # noqa: E402
from app.db import SessionLocal, engine, ensure_schema  # noqa: E402
from app.models import User, utcnow  # noqa: E402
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
            username="davqo",
            password_hash=hash_password("Smoke12345"),
            quota_bytes=10 * 1024**2,
            created_at=utcnow(),
        )
        db.add(user)
        db.commit()
        db.refresh(user)

        visible_sha, visible_size = blob(b"visible-content-" * 20)
        hidden_sha, hidden_size = blob(b"quick-staging-content-" * 20)
        visible = ns.create_file(db, user, None, "visible.txt", visible_sha, visible_size, "text/plain")
        hidden = ns.create_file(
            db, user, None, "hidden.txt", hidden_sha, hidden_size, "text/plain", quick=True
        )
        db.commit()

        print("\n[A] 目录列表")
        names = [node.name for node in dav.children(db, user.id, None)]
        check("只列出正常文件", names == ["visible.txt"], names)
        check("快传节点不在列表里", "hidden.txt" not in names, names)

        print("\n[B] 按名字查找")
        check(
            "按名字找不到快传节点",
            dav.child_by_name(db, user.id, None, "hidden.txt") is None,
        )
        found = dav.child_by_name(db, user.id, None, "VISIBLE.TXT")
        check("正常文件能命中（大小写不敏感）", found is not None and found.id == visible.id)

        print("\n[C] 路径解析")
        _parent, node, _name = dav.resolve(db, user.id, ["hidden.txt"])
        check("快传节点按不存在处理", node is None)
        _parent, node, _name = dav.resolve(db, user.id, ["visible.txt"])
        check("正常文件能解析到", node is not None and node.id == visible.id)

    print(f"\n结果：{PASS} 通过，{FAIL} 失败")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())