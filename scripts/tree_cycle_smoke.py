# -*- coding: utf-8 -*-
"""目录树深度 / 环的回归。

以前 ``ancestor_ids`` / ``subtree_ids`` 用 ``MAX_DEPTH=64`` 截断：
目录建到 66 层后，把顶层移进最深子目录时环检测查不到祖先，父链真的成环；
``subtree_ids`` 也会漏掉最深两层的节点。

  A. 70 层链：ancestor_ids 不漏根、subtree_ids 不漏最深
  B. 把顶层移进自己的深层子目录 → 400 拒绝
  C. 人为造环后遍历能停、不重复；breadcrumb 不死循环
  D. 超深子树一次 purge 干净

跑法：
    ./.venv/Scripts/python.exe scripts/tree_cycle_smoke.py
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

_TMP = Path(tempfile.mkdtemp(prefix="cloudnetp-tree-"))
os.environ.update(
    DATABASE_URL=f"sqlite:///{(_TMP / 'tree.db').as_posix()}",
    STORAGE_DIR=str(_TMP / "storage"),
    DB_FALLBACK_ENABLED="0",
    DB_PROBE_INTERVAL="0",
    DB_MIRROR_INTERVAL="0",
)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi import HTTPException  # noqa: E402
from sqlalchemy import func, select  # noqa: E402

from app import node_service as ns  # noqa: E402
from app.db import SessionLocal, engine, ensure_schema  # noqa: E402
from app.models import Node, User, utcnow  # noqa: E402
from app.security import hash_password  # noqa: E402

DEPTH = 70
PASS = FAIL = 0


def check(name: str, ok: bool, extra: object = "") -> None:
    global PASS, FAIL
    if ok:
        PASS += 1
        print(f"  OK   {name} {extra}")
    else:
        FAIL += 1
        print(f"  FAIL {name}  ({extra})")


def main() -> int:
    ensure_schema(engine)
    with SessionLocal() as db:
        user = User(
            username="treeuser",
            password_hash=hash_password("Smoke12345"),
            created_at=utcnow(),
        )
        db.add(user)
        db.commit()
        db.refresh(user)

        top = ns.create_folder(db, user, None, "L0")
        chain = [top]
        parent = top
        for index in range(1, DEPTH):
            parent = ns.create_folder(db, user, parent.id, f"L{index}")
            chain.append(parent)
        db.commit()
        deepest = chain[-1]
        ids = [node.id for node in chain]

        print("\n[A] 70 层链的遍历")
        check("ancestor_ids 不漏根", ids[0] in ns.ancestor_ids(db, user.id, deepest.id), len(ids))
        subtree = ns.subtree_ids(db, user.id, ids[0])
        check("subtree_ids 不漏最深", ids[-1] in subtree, len(subtree))
        check("subtree_ids 节点数正确", len(subtree) == DEPTH, len(subtree))

        print("\n[B] 深层移动成环被拒")
        try:
            ns.move_node(db, user, top, deepest.id)
            check("移进自己的子孙被拒", False)
        except HTTPException as exc:
            check("移进自己的子孙被拒", exc.status_code == 400, exc.status_code)

        print("\n[C] 人为造环后遍历能停")
        top.parent_id = deepest.id
        db.commit()
        ancestors = ns.ancestor_ids(db, user.id, deepest.id)
        check("ancestor_ids 遇环返回结果", ids[0] in ancestors, len(ancestors))
        looped = ns.subtree_ids(db, user.id, ids[0])
        check("subtree_ids 遇环不重复", len(looped) == len(set(looped)), len(looped))
        check("subtree_ids 遇环仍收全", set(looped) == set(ids), f"{len(looped)}/{DEPTH}")
        trail = ns.breadcrumb(db, user.id, deepest.id)
        check("breadcrumb 不死循环", 1 < len(trail) <= DEPTH + 1, len(trail))
        top.parent_id = None
        db.commit()

        print("\n[D] 超深子树一次 purge 干净")
        removed = ns.purge_node(db, user, top)
        db.commit()
        left = int(
            db.scalar(select(func.count()).select_from(Node).where(Node.user_id == user.id)) or 0
        )
        check("删掉整条链", removed == DEPTH, removed)
        check("库里没有残留节点", left == 0, left)

    print(f"\n结果：{PASS} 通过，{FAIL} 失败")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())