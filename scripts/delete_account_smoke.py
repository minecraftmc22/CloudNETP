# -*- coding: utf-8 -*-
"""注销账号冒烟：身份校验、数据清理、唯一管理员保护、审计与登录态清理。

直接调路由函数（不起服务），把「删谁的、删了什么、什么人不能删」钉住。

    ./.venv/Scripts/python.exe scripts/delete_account_smoke.py
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="cloudnetp-delacc-")).resolve()
DB = TMP / "delacc.db"

os.environ["DATABASE_URL"] = f"sqlite:///{DB.as_posix()}"
os.environ["STORAGE_DIR"] = str(TMP / "storage")
os.environ["DB_FALLBACK_ENABLED"] = "0"
os.environ["DB_PROBE_INTERVAL"] = "0"
os.environ["DB_MIRROR_INTERVAL"] = "0"
sys.path.insert(0, str(ROOT))

from fastapi import HTTPException  # noqa: E402
from sqlalchemy import func, select  # noqa: E402
from starlette.requests import Request  # noqa: E402
from starlette.responses import Response  # noqa: E402

from app.config import settings  # noqa: E402
from app.db import SessionLocal, ensure_schema, engine  # noqa: E402
from app.models import (  # noqa: E402
    AiChatMessage,
    AiChatSession,
    AudioPref,
    AuditLog,
    Blob,
    Feedback,
    Node,
    QuickPickupItem,
    QuickTransfer,
    Share,
    ShareReport,
    User,
    UserSetting,
    utcnow,
)
from app.routers import auth as auth_router  # noqa: E402
from app.schemas import AccountDeleteIn  # noqa: E402
from app.security import hash_password, verify_password  # noqa: E402

PASS = FAIL = 0


def check(name: str, ok: bool, extra: str = "") -> None:
    global PASS, FAIL
    if ok:
        PASS += 1
        print(f"  OK   {name} {extra}")
    else:
        FAIL += 1
        print(f"  FAIL {name} {extra}")


def req(cookie: str | None = None) -> Request:
    headers = []
    if cookie:
        headers.append((b"cookie", f"{settings.COOKIE_NAME}={cookie}".encode()))
    return Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/api/me/delete",
            "headers": headers,
            "query_string": b"",
            "client": ("127.0.0.1", 12345),
            "scheme": "http",
            "server": ("127.0.0.1", 8000),
        }
    )


def make_user(db, name: str, *, email: str | None = None, role: int = 0, is_super: bool = False) -> User:
    user = User(
        username=name,
        password_hash=hash_password("Passw0rd!2024"),
        email=email,
        email_verified=False,
        role=role,
        is_super=is_super,
        quota_bytes=10 * 1024**3,
        token_version=1,
        created_at=utcnow(),
    )
    db.add(user)
    db.flush()
    return user


def count(db, model, where) -> int:
    return int(db.scalar(select(func.count()).select_from(model).where(where)) or 0)


ensure_schema(engine)

SHA = "b" * 64

with SessionLocal() as db:
    victim = make_user(db, "delvictim", email="victim@example.com")
    # 0.6.0 起注销要求「已验证邮箱 + 邮件服务就绪」才验验证码；钉行为需要已验证
    victim.email_verified = True
    other = make_user(db, "delother", role=1, is_super=True)
    admin = make_user(db, "deladmin", role=0)

    # 两个用户各有一个节点指向同一份 blob：删掉 victim 后 blob 仍在（ref_count 要降）
    db.add(Blob(sha256=SHA, size=1024, ref_count=2, created_at=utcnow()))

    folder = Node(user_id=victim.id, parent_id=None, name="文档", type="folder", created_at=utcnow())
    db.add(folder)
    db.flush()
    node = Node(
        user_id=victim.id,
        parent_id=folder.id,
        name="账单.pdf",
        type="file",
        size=1024,
        blob_sha256=SHA,
        created_at=utcnow(),
    )
    other_node = Node(
        user_id=other.id,
        parent_id=None,
        name="同一份.pdf",
        type="file",
        size=1024,
        blob_sha256=SHA,
        created_at=utcnow(),
    )
    db.add_all([node, other_node])
    db.flush()

    share = Share(
        token="tok-" + "x" * 20,
        user_id=victim.id,
        node_id=node.id,
        created_at=utcnow(),
    )
    db.add(share)
    db.flush()
    db.add(
        ShareReport(
            share_id=share.id,
            quick_id=None,
            token=share.token,
            first_name="账单.pdf",
            size=1024,
            is_folder=False,
            reason="测试",
            created_at=utcnow(),
        )
    )

    quick = QuickTransfer(
        kind="pickup",
        owner_id=victim.id,
        token="qt-" + "y" * 20,
        code="ABC123",
        name="账单.pdf",
        created_at=utcnow(),
        updated_at=utcnow(),
    )
    db.add(quick)
    db.flush()
    db.add(QuickPickupItem(quick_id=quick.id, node_id=node.id, created_at=utcnow()))

    session = AiChatSession(user_id=victim.id, title="聊点啥", created_at=utcnow(), updated_at=utcnow())
    db.add(session)
    db.flush()
    db.add(
        AiChatMessage(
            session_id=session.id,
            role="user",
            content="你好",
            images="[]",
            created_at=utcnow(),
        )
    )
    db.add(Feedback(user_id=victim.id, kind="idea", title="t", content="c", created_at=utcnow()))
    db.add(AudioPref(node_id=node.id, mode="auto"))
    db.add(UserSetting(user_id=victim.id))
    db.commit()

    victim_id, other_id, share_id, quick_id, session_id, node_id = (
        victim.id,
        other.id,
        share.id,
        quick.id,
        session.id,
        node.id,
    )

print("== 身份校验 ==")
# 0.6.0 起的流程是「密码 + 发到绑定邮箱的验证码」：邮件服务就绪且邮箱已验证时
# 必须带验证码。冒烟环境没有 SMTP，这里把 ready 与 verify 换成假实现来钉行为。
from app import email_code as email_code_mod  # noqa: E402

_real_ready = auth_router.mail_config.ready
_real_verify = email_code_mod.verify
auth_router.mail_config.ready = lambda: True
email_code_mod.verify = (
    lambda scene, email, code: (
        bool(code == "246810" and email == "victim@example.com"),
        "" if (code == "246810" and email == "victim@example.com") else "验证码不正确",
    )
)

try:
    with SessionLocal() as db:
        victim = db.get(User, victim_id)
        try:
            auth_router.delete_me(
                AccountDeleteIn(password="wrong-pass", email_code="246810"),
                req(),
                Response(),
                victim,
                db,
            )
            check("密码错被拒", False)
        except HTTPException as exc:
            check("密码错被拒", exc.status_code == 400, str(exc.detail))

        try:
            auth_router.delete_me(AccountDeleteIn(password="Passw0rd!2024"), req(), Response(), victim, db)
            check("绑了邮箱必须填验证码", False)
        except HTTPException as exc:
            check("绑了邮箱必须填验证码", exc.status_code == 400, str(exc.detail))

        try:
            auth_router.delete_me(
                AccountDeleteIn(password="Passw0rd!2024", email_code="000000"),
                req(),
                Response(),
                victim,
                db,
            )
            check("验证码错被拒", False)
        except HTTPException as exc:
            check("验证码错被拒", exc.status_code == 400, str(exc.detail))

        check("三次失败后账号还在", db.get(User, victim_id) is not None)

    print("== 正常注销 ==")
    with SessionLocal() as db:
        victim = db.get(User, victim_id)
        response = Response()
        out = auth_router.delete_me(
            AccountDeleteIn(password="Passw0rd!2024", email_code="246810"),
            req(),
            response,
            victim,
            db,
        )
        check("注销成功", out.get("deleted") is True, str(out))
        check("返回删了多少", out.get("nodes", 0) >= 2, str(out))
        cookie_header = response.headers.get("set-cookie", "")
        check(
            "清了登录 cookie",
            settings.COOKIE_NAME in cookie_header and "Max-Age=0" in cookie_header,
            cookie_header[:80],
        )
finally:
    auth_router.mail_config.ready = _real_ready
    email_code_mod.verify = _real_verify

with SessionLocal() as db:
    check("用户已删除", db.get(User, victim_id) is None)
    check("节点已删除", count(db, Node, Node.user_id == victim_id) == 0)
    check("分享已删除", count(db, Share, Share.user_id == victim_id) == 0)
    check("举报记录已删除", count(db, ShareReport, ShareReport.share_id == share_id) == 0)
    check("快传已删除", count(db, QuickTransfer, QuickTransfer.id == quick_id) == 0)
    check("取件项已删除", count(db, QuickPickupItem, QuickPickupItem.quick_id == quick_id) == 0)
    check("AI 会话已删除", count(db, AiChatSession, AiChatSession.user_id == victim_id) == 0)
    check("AI 消息已删除", count(db, AiChatMessage, AiChatMessage.session_id == session_id) == 0)
    check("歌词偏好已删除", count(db, AudioPref, AudioPref.node_id == node_id) == 0)
    check("意见反馈已删除", count(db, Feedback, Feedback.user_id == victim_id) == 0)
    check("设置已删除", count(db, UserSetting, UserSetting.user_id == victim_id) == 0)

    blob = db.get(Blob, SHA)
    check("共用 blob 还在（别人也在用）", blob is not None and int(blob.ref_count) == 1, str(blob.ref_count if blob else None))
    check("别人的节点没被动", count(db, Node, Node.user_id == other_id) == 1)

    log = db.scalars(
        select(AuditLog).where(AuditLog.action == "account_delete").order_by(AuditLog.id.desc())
    ).first()
    check("记了审计", log is not None)
    check("审计里写了用户名", log is not None and "delvictim" in (log.detail or ""), (log.detail or "")[:80])
    check("审计不挂在已删用户上", log is not None and log.user_id is None)

print("== 没绑邮箱：只验密码 ==")
with SessionLocal() as db:
    plain = make_user(db, "delplain")
    db.commit()
    plain_id = plain.id
with SessionLocal() as db:
    plain = db.get(User, plain_id)
    out = auth_router.delete_me(AccountDeleteIn(password="Passw0rd!2024"), req(), Response(), plain, db)
    check("无邮箱也能注销", out.get("deleted") is True)
    check("无邮箱账号已删除", db.get(User, plain_id) is None)

print("== 唯一管理员 / 最后一个超管 ==")
with SessionLocal() as db:
    solo = make_user(db, "delsolo", role=1, is_super=True)
    db.commit()
    solo_id = solo.id
    # 先把其它管理员降级，确保只剩他
    for row in db.scalars(select(User).where(User.role == 1)).all():
        if row.id != solo_id:
            row.role = 0
            row.is_super = False
    db.commit()

with SessionLocal() as db:
    solo = db.get(User, solo_id)
    try:
        auth_router.delete_me(AccountDeleteIn(password="Passw0rd!2024"), req(), Response(), solo, db)
        check("最后一个管理员不能注销", False)
    except HTTPException as exc:
        check("最后一个管理员不能注销", exc.status_code == 400, str(exc.detail))

with SessionLocal() as db:
    # 造两个管理员：一个超管 + 一个普通管理员，普通管理员可以注销自己
    sup = make_user(db, "delsup2", role=1, is_super=True)
    plain_admin = make_user(db, "deladm2", role=1)
    db.commit()
    plain_admin_id = plain_admin.id
with SessionLocal() as db:
    plain_admin = db.get(User, plain_admin_id)
    out = auth_router.delete_me(
        AccountDeleteIn(password="Passw0rd!2024"), req(), Response(), plain_admin, db
    )
    check("有别的管理员时可以注销", out.get("deleted") is True)

print("== 审计动作有中文名 ==")
from app import audit  # noqa: E402

check("account_delete 已登记", "account_delete" in audit.ACTIONS)
check(
    "标签是「注销账号」",
    audit.ACTIONS["account_delete"]["label"] == "注销账号",
    audit.ACTIONS["account_delete"]["label"],
)
check("密码校验函数可用", verify_password("Passw0rd!2024", hash_password("Passw0rd!2024")))

print("== 注销语句不能是 MySQL 禁止的「同表 DELETE + 子查询」==")
# 0.6.69 之前的 delete(QuickTransfer).where(id.in_(select(QuickTransfer.id)...)) 在 SQLite
# 上一切正常，MySQL 上必报 1093，线上表现就是「输入验证码后 500」。这里按 SQL 结构扫一遍，
# 任何 delete(X) 的 WHERE 里出现对 X 自己的子查询都算失败。
import re  # noqa: E402
from pathlib import Path  # noqa: E402

src = Path(ROOT / "app" / "account_service.py").read_text(encoding="utf-8")
self_ref = []
for match in re.finditer(r"delete\((\w+)\)\.where\((.*?)\)\n", src, re.S):
    model, cond = match.group(1), match.group(2)
    if f"select({model}.id)" in cond or f"select({model}" in cond:
        self_ref.append(model)
check("注销服务里没有自引用 DELETE", not self_ref, str(self_ref))

# 防御性断言：purge_account 里所有 IN 子句的目标 id 都应来自 Python 列表
check("删快传用的是 id 列表", "id.in_(quick_ids)" in src and "id.in_(select" not in src)

print("== 注销要顺手清掉附件 blob 引用 / 表情与壁纸文件 ==")
from app import node_service as ns  # noqa: E402
from app import storage as st  # noqa: E402
from app.models import AppealAttachment, BanAppeal, Sticker  # noqa: E402

ATT_SHA = "c" * 64
notice_png = b"\x89PNG\r\n\x1a\n" + b"0" * 32
with SessionLocal() as db:
    rich = make_user(db, "delrich")
    db.commit()
    rich_id = rich.id
    # 共用 blob：节点一份 + 申诉附件一份，删除账号后只该减到这个用户的引用为止
    db.add(Blob(sha256=ATT_SHA, size=len(notice_png), ref_count=2, created_at=utcnow()))
    db.add(
        Node(
            user_id=rich_id,
            parent_id=None,
            name="申诉截图.png",
            type="file",
            size=len(notice_png),
            blob_sha256=ATT_SHA,
            created_at=utcnow(),
        )
    )
    appeal = BanAppeal(user_id=rich_id, message="冤枉", status="pending", created_at=utcnow())
    db.add(appeal)
    db.flush()
    db.add(
        AppealAttachment(
            user_id=rich_id,
            appeal_id=appeal.id,
            sha256=ATT_SHA,
            name="申诉截图.png",
            size=len(notice_png),
            kind="image",
            created_at=utcnow(),
        )
    )
    sticker_file = f"stk-{rich_id:016x}.webp"
    db.add(Sticker(user_id=rich_id, name="猫猫", file=sticker_file, size=128, created_at=utcnow()))
    db.add(
        UserSetting(
            user_id=rich_id,
            background_image=f"{rich_id}-0123456789ab.webp",
        )
    )
    db.commit()
    sticker_path = settings.chat_dir / sticker_file
    sticker_path.parent.mkdir(parents=True, exist_ok=True)
    sticker_path.write_bytes(b"sticker")
    bg_path = settings.background_dir / f"{rich_id}-0123456789ab.webp"
    bg_path.parent.mkdir(parents=True, exist_ok=True)
    bg_path.write_bytes(b"bg")
    st.commit_tmp  # noqa: B018  只为确认 storage 模块可导入

with SessionLocal() as db:
    rich = db.get(User, rich_id)
    out = auth_router.delete_me(AccountDeleteIn(password="Passw0rd!2024"), req(), Response(), rich, db)
    check("带附件与表情的账号能注销", out.get("deleted") is True, str(out))

with SessionLocal() as db:
    check("附件行已删", count(db, AppealAttachment, AppealAttachment.user_id == rich_id) == 0)
    blob = db.get(Blob, ATT_SHA)
    check("附件 blob 引用已释放（不再残留）", blob is None, str(blob.ref_count if blob else None))
check("表情文件已从磁盘删除", not sticker_path.exists(), str(sticker_path))
check("壁纸文件已从磁盘删除", not bg_path.exists(), str(bg_path))
check("blob 磁盘文件也删了", not st.blob_path(ATT_SHA).exists())

print("== 删表情不裂图（消息还在引用就保留文件） ==")
from app import chat_service as cs  # noqa: E402
from app.models import ChatConversation, ChatMember, ChatMessage, Sticker  # noqa: E402

with SessionLocal() as db:
    owner = make_user(db, "stkowner")
    friend = make_user(db, "stkfriend")
    db.commit()
    owner_id, friend_id = owner.id, friend.id
    conv = ChatConversation(
        kind="direct", title="", owner_id=owner_id,
        direct_key=f"{min(owner_id, friend_id)}-{max(owner_id, friend_id)}",
        created_at=utcnow(), updated_at=utcnow(),
    )
    db.add(conv)
    db.flush()
    db.add(ChatMember(conversation_id=conv.id, user_id=owner_id, joined_at=utcnow()))
    db.add(ChatMember(conversation_id=conv.id, user_id=friend_id, joined_at=utcnow()))
    sticker_file = f"stk-{0xABCDEF0123456789:016x}.webp"
    st_row = Sticker(user_id=owner_id, name="猫猫", file=sticker_file, size=6, created_at=utcnow())
    db.add(st_row)
    db.flush()
    path = settings.chat_dir / sticker_file
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"stkimg")
    db.add(
        ChatMessage(
            conversation_id=conv.id,
            sender_id=owner_id,
            kind="sticker",
            body="",
            payload='{"name":"%s","stickerId":%d}' % (sticker_file, st_row.id),
            created_at=utcnow(),
        )
    )
    db.commit()
    sticker_id = st_row.id

with SessionLocal() as db:
    row = db.get(Sticker, sticker_id)
    out = cs.delete_sticker(db, db.get(User, owner_id), sticker_id)
    db.commit()
    check("删表情记录成功", row is not None and out == sticker_file, out)
    cs.drop_sticker_file(out, db)
    check("被消息引用的表情文件不删", path.exists())

with SessionLocal() as db:
    # 把消息撤回（引用清空）后再删同文件（用一张新的表情模拟）
    orphan_file = f"stk-{0x1111111111111111:016x}.webp"
    opath = settings.chat_dir / orphan_file
    opath.write_bytes(b"orphan")
    cs.drop_sticker_file(orphan_file, db)
    check("没被引用的表情文件照常删掉", not opath.exists())

print("== password_set：改密/重置/管理员重置后不再开放 init ==")
from app.routers import admin as admin_router  # noqa: E402
from app.schemas import PasswordInitIn, ResetPasswordIn  # noqa: E402
from app.security import sign_reset  # noqa: E402

with SessionLocal() as db:
    oauth_user = make_user(db, "pwoauth")
    oauth_user.password_set = False
    oauth_user.status = getattr(oauth_user, "status", None)  # no-op，保持对象有效
    db.commit()
    oauth_id = oauth_user.id

# a) 忘记密码重置 → password_set=True，init 被拒
with SessionLocal() as db:
    u = db.get(User, oauth_id)
    token = sign_reset(u.id, u.password_hash)
    auth_router.reset_password(ResetPasswordIn(token=token, password="ResetPass123!"), req(), db)
    db.commit()
with SessionLocal() as db:
    u = db.get(User, oauth_id)
    check("重置后 password_set=True", u.password_set is True)
    try:
        auth_router.init_password(PasswordInitIn(password="HackPass123!"), req(), Response(), u, db)
        check("重置后 init 被拒", False)
    except HTTPException as exc:
        check("重置后 init 被拒", exc.status_code == 400 and "已经设置过" in str(exc.detail), str(exc.detail))

# b) 管理员重置 → password_set=True
with SessionLocal() as db:
    target = make_user(db, "pwadminreset")
    target.password_set = False
    boss = make_user(db, "pwboss", role=1, is_super=True)
    db.commit()
    target_id = target.id
    boss_id = boss.id
with SessionLocal() as db:
    admin_router.reset_password(target_id, req(), db, db.get(User, boss_id))
    db.commit()
with SessionLocal() as db:
    u = db.get(User, target_id)
    check("管理员重置后 password_set=True", u.password_set is True)
    try:
        auth_router.init_password(PasswordInitIn(password="HackPass123!"), req(), Response(), u, db)
        check("管理员重置后 init 被拒", False)
    except HTTPException as exc:
        check("管理员重置后 init 被拒", exc.status_code == 400, str(exc.detail))

print()
print(f"通过 {PASS} / {PASS + FAIL}")
sys.exit(1 if FAIL else 0)
