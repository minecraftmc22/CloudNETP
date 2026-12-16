"""注销账号：把一个人留下的所有痕迹一次清干净。

管理员删用户走的是 ``admin_service.purge_user``（节点 / 分享 / 上传会话 / 设置 / 头像），
自己注销还要多清几样：长期对话、AI 历史会话、快传与取件码、歌词偏好、意见反馈、封禁申诉，
以及指向这些内容的举报记录。blob 的引用计数由 ``purge_user`` 里的 ``release_blob`` 负责，
引用归零时物理文件才会真正删掉——别人还在用的同一份内容不会受影响。

删除顺序的两条硬约束（0.6.69）：

* **不能对自己要删的表写 ``DELETE ... WHERE id IN (SELECT ... FROM 同一张表)``**。
  SQLite 允许，MySQL 会直接报 1093（``You can't specify target table for update in
  FROM clause``），注销接口就会在验证码校验之后 500。这里一律先把 id 取成 Python
  列表再拼 ``IN``，两套库行为一致。
* 申诉附件与个人表情不是 ``users`` 的外键级联能带干净的：附件按 blob 引用计数
  计费、表情文件直接放在 ``storage/chat``。必须在删用户之前逐条处理，否则注销后
  磁盘上会留下永远没人认领的文件。
"""

from __future__ import annotations

from collections import Counter

from sqlalchemy import delete, func, or_, select
from sqlalchemy.orm import Session

from . import admin_service, chat_service, node_service, profile_service
from .models import (
    AiChatMessage,
    AiChatSession,
    AppealAttachment,
    AudioPref,
    BanAppeal,
    Feedback,
    Node,
    QuickPickupItem,
    QuickTransfer,
    Share,
    ShareReport,
    Sticker,
    User,
    UserSetting,
)


def _count(db: Session, stmt) -> int:
    return int(db.scalar(stmt) or 0)


def _ids(db: Session, stmt) -> list[int]:
    """先把 id 全部取成 Python 列表。

    ``DELETE ... WHERE col IN (SELECT ...)`` 在 MySQL 上只要子查询碰到同一张表就会
    报 1093；取成列表后两套库都能跑。这些 id 列表本来就要在下面反复用，多一次查询
    换来的是「注销在任何库上都不会炸」。
    """
    return [int(value) for value in db.scalars(stmt).all() if value is not None]


def purge_account(db: Session, user: User, *, drop_avatar_file: bool = True) -> dict:
    """删除该账号及其全部数据，返回删掉了多少东西（给审计和前端提示用）。"""
    uid = user.id
    avatar = user.avatar
    # 封禁头像时原文件暂存在这里，删号时也要一起清掉
    saved_avatar = user.ban_avatar_saved
    cover = user.profile_cover
    settings_row = db.scalar(select(UserSetting).where(UserSetting.user_id == uid))
    background = settings_row.background_image if settings_row is not None else None

    # 子查询统一在 Python 侧物化成列表：见模块注释里的 MySQL 1093 约束。
    # 节点 id 要在删节点之前取，删完就查不到了。
    node_ids = _ids(db, select(Node.id).where(Node.user_id == uid))
    share_ids = _ids(db, select(Share.id).where(Share.user_id == uid))
    # 站内快传的接收方也算「跟他有关」：不清掉，对方列表里会留一条指向不存在用户的消息
    quick_ids = _ids(
        db,
        select(QuickTransfer.id).where(
            or_(QuickTransfer.owner_id == uid, QuickTransfer.peer_id == uid)
        ),
    )
    session_ids = _ids(db, select(AiChatSession.id).where(AiChatSession.user_id == uid))

    counts = {
        "nodes": len(node_ids),
        "shares": len(share_ids),
        "chats": len(session_ids),
        "quick": len(quick_ids),
        "feedback": _count(
            db, select(func.count()).select_from(Feedback).where(Feedback.user_id == uid)
        ),
    }

    # 申诉附件：直接删行不会释放 blob 引用。顺序必须是「先删行并落库、再 release_blob」，
    # 反过来时 release_blob 的归零兜底会查到自己这行附件、把 ref_count 又加回 1（
    # appeal_attach_service._release 里记的同一个坑）。同一份内容可能被多个附件引用，
    # 按出现次数递减。
    attachment_shas = [
        str(sha)
        for sha in db.scalars(
            select(AppealAttachment.sha256).where(AppealAttachment.user_id == uid)
        ).all()
        if sha
    ]
    db.execute(delete(AppealAttachment).where(AppealAttachment.user_id == uid))
    db.flush()
    for sha, times in Counter(attachment_shas).items():
        node_service.release_blob(db, sha, times)

    # 个人表情：文件在 storage/chat 下、不进 blob 表，CASCADE 只删行不删盘
    sticker_files = [
        str(name)
        for name in db.scalars(select(Sticker.file).where(Sticker.user_id == uid)).all()
        if name
    ]

    # 举报记录先清：share_id / quick_id 都不是外键，留着会指向空气
    if share_ids:
        db.execute(delete(ShareReport).where(ShareReport.share_id.in_(share_ids)))
    if quick_ids:
        db.execute(delete(ShareReport).where(ShareReport.quick_id.in_(quick_ids)))
        # 快传与取件项（取件项没有外键，必须显式删）
        db.execute(delete(QuickPickupItem).where(QuickPickupItem.quick_id.in_(quick_ids)))
        db.execute(delete(QuickTransfer).where(QuickTransfer.id.in_(quick_ids)))
    # 看板娘：消息 → 会话；长期记忆存在 user_settings 里，跟着设置一起没
    if session_ids:
        db.execute(delete(AiChatMessage).where(AiChatMessage.session_id.in_(session_ids)))
    db.execute(delete(AiChatSession).where(AiChatSession.user_id == uid))
    # 每首歌的歌词偏好挂在节点上
    if node_ids:
        db.execute(delete(AudioPref).where(AudioPref.node_id.in_(node_ids)))
    # 反馈与申诉属于账号数据，一并删除
    db.execute(delete(Feedback).where(Feedback.user_id == uid))
    db.execute(delete(BanAppeal).where(BanAppeal.user_id == uid))

    # 节点 / 分享 / 上传会话 / 设置 / 好友 / 通知 / 用户本身 + blob 引用归零
    result = admin_service.purge_user(db, user)

    # 行都删完了再动磁盘：外键与 ref_count 都已经落定，删文件不会让事务回滚。
    # 表情文件可能还被群聊 / 私聊里的历史表情消息引用，交给 drop_sticker_file
    # 自己按引用判断，别把别人聊天记录里的表情删成 404。
    for name in dict.fromkeys(sticker_files):
        chat_service.drop_sticker_file(name, db)
    if drop_avatar_file:
        profile_service.drop_avatar(avatar)
        if saved_avatar and saved_avatar != avatar:
            profile_service.drop_avatar(saved_avatar)
        profile_service.drop_cover(cover)
        if background:
            path = profile_service.background_path(background)
            if path is not None:
                path.unlink(missing_ok=True)
    return {**result, "chats": counts["chats"], "quick": counts["quick"], "feedback": counts["feedback"]}
