# -*- coding: utf-8 -*-
"""封禁与申诉冒烟：封禁详情、在线 403、登录票据、申诉提交、后台审核。

直接调路由函数（不起服务），把「谁被封 / 什么时候解 / 谁能审」钉住。

    ./.venv/Scripts/python.exe scripts/ban_smoke.py
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sys
import tempfile
from datetime import timedelta
from pathlib import Path
from urllib.parse import quote

ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="cloudnetp-ban-")).resolve()
DB = TMP / "ban.db"

os.environ["DATABASE_URL"] = f"sqlite:///{DB.as_posix()}"
os.environ["STORAGE_DIR"] = str(TMP / "storage")
os.environ["DB_FALLBACK_ENABLED"] = "0"
os.environ["DB_PROBE_INTERVAL"] = "0"
os.environ["DB_MIRROR_INTERVAL"] = "0"
sys.path.insert(0, str(ROOT))

from fastapi import HTTPException  # noqa: E402
from starlette.requests import Request  # noqa: E402
from starlette.responses import Response  # noqa: E402

from app import audit, ban_service, settings_store  # noqa: E402
from app.config import settings  # noqa: E402
from app.db import SessionLocal, engine, ensure_schema  # noqa: E402
from app.deps import get_current_user  # noqa: E402
from app.models import AuditLog, BanAppeal, User, utcnow  # noqa: E402
from app.routers import admin as admin_router  # noqa: E402
from app.routers import auth as auth_router  # noqa: E402
from app.routers import ban as ban_router  # noqa: E402
from app.schemas import (  # noqa: E402
    AdminAppealReviewIn,
    AdminUserPatchIn,
    AppealAttachIn,
    BanAppealIn,
    LoginIn,
)
from app.security import create_token, hash_password, sign_ban_ticket, verify_ban_ticket  # noqa: E402

PASS = FAIL = 0


def check(name: str, ok: bool, extra: str = "") -> None:
    global PASS, FAIL
    if ok:
        PASS += 1
        print(f"  OK   {name} {extra}")
    else:
        FAIL += 1
        print(f"  FAIL {name} {extra}")


def req(cookie: str | None = None, method: str = "POST", path: str = "/") -> Request:
    headers = []
    if cookie:
        headers.append((b"cookie", f"{settings.COOKIE_NAME}={cookie}".encode()))
    return Request(
        {
            "type": "http",
            "method": method,
            "path": path,
            "headers": headers,
            "query_string": b"",
            "client": ("127.0.0.1", 12345),
            "scheme": "http",
            "server": ("127.0.0.1", 8000),
        }
    )


def raw_request(
    path: str, body: bytes, headers: dict[str, str], query: str = ""
) -> Request:
    """裸 body 的 POST 请求：附件上传走 request.stream()，需要一个能分块产出的 receive。"""
    sent = False

    async def receive():
        nonlocal sent
        if sent:
            return {"type": "http.request", "body": b"", "more_body": False}
        sent = True
        return {"type": "http.request", "body": body, "more_body": False}

    pairs = [(key.lower().encode(), str(value).encode()) for key, value in headers.items()]
    return Request(
        {
            "type": "http",
            "method": "POST",
            "path": path,
            "headers": pairs,
            "query_string": query.encode(),
            "client": ("127.0.0.1", 12345),
            "scheme": "http",
            "server": ("127.0.0.1", 8000),
        },
        receive,
    )


def cookie_of(response: Response) -> str:
    raw = response.headers.get("set-cookie", "")
    for part in raw.split(";"):
        if "=" in part and settings.COOKIE_NAME in part:
            return part.split("=", 1)[1]
    return ""


def patch(db, me: User, target: User, **fields) -> dict:
    try:
        return {
            "status": 200,
            "data": admin_router.patch_user(
                target.id, AdminUserPatchIn(**fields), req(), db, me
            ),
        }
    except HTTPException as exc:
        return {"status": exc.status_code, "detail": exc.detail}


def new_user(db, name: str, role: int = 0, super_: bool = False) -> User:
    user = User(
        username=name,
        password_hash=hash_password("Passw0rd!2024"),
        role=role,
        is_super=super_,
        quota_bytes=1024**3,
        created_at=utcnow(),
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


def main() -> int:
    ensure_schema(engine)
    with SessionLocal() as db:
        sup = new_user(db, "bansup", role=1, super_=True)
        adm = new_user(db, "banadm", role=1)
        adm2 = new_user(db, "banadm2", role=1)
        alice = new_user(db, "aliceban")
        alice_token = create_token(alice.id, alice.token_version)

        print("== 1. 封禁写入详情 ==")
        out = patch(
            db,
            sup,
            alice,
            banned=True,
            ban_reason="测试原因：上传违规文件",
            ban_days=7,
        )
        check("封禁成功", out["status"] == 200, str(out))
        db.refresh(alice)
        check("banned=True", bool(alice.banned))
        check("原因落库", alice.ban_reason == "测试原因：上传违规文件", str(alice.ban_reason))
        check("有封禁时间", alice.banned_at is not None)
        check(
            "到期时间是 7 天后",
            alice.ban_until is not None
            and abs((alice.ban_until - (utcnow() + timedelta(days=7))).total_seconds()) < 120,
            str(alice.ban_until),
        )
        check("记了操作人", alice.banned_by == sup.id, str(alice.banned_by))
        check("没有踢会话（token_version 不变）", alice.token_version == 1, str(alice.token_version))

        # 已封禁再说一次「封禁」：接口只在状态变化时写，但重复封禁要能刷新原因/时长
        out = patch(db, sup, alice, banned=True, ban_reason="改判：30 天", ban_days=30)
        db.refresh(alice)
        check("重复封禁可改判", out["status"] == 200 and alice.ban_reason == "改判：30 天", str(alice.ban_reason))

        print("== 2. 在线请求得到结构化 403 ==")
        try:
            get_current_user(req(alice_token, "GET", "/api/me"), db)
            check("banned 会话被拦", False)
        except HTTPException as exc:
            detail = exc.detail or {}
            check("状态码 403", exc.status_code == 403, str(exc.status_code))
            check("detail 带 code=banned", detail.get("code") == "banned", str(detail.keys()))
            check("detail 带原因", detail.get("ban", {}).get("reason") == "改判：30 天", str(detail.get("ban")))
            check("detail 带票据", bool(detail.get("ticket")), str(detail.get("ticket"))[:16])

        print("== 3. 登录被拒并下发票据 ==")
        res = auth_router.login(
            LoginIn(username="aliceban", password="Passw0rd!2024"), req(), Response(), db
        )
        check("登录返回 403", getattr(res, "status_code", 0) == 403, str(getattr(res, "status_code", None)))
        body = json.loads(res.body.decode())
        detail = body.get("detail") or {}
        check("登录 detail 是结构化的", detail.get("code") == "banned", str(detail.keys()))
        check("登录 detail 带封禁信息", detail.get("ban", {}).get("permanent") is False, str(detail.get("ban")))
        ticket = detail.get("ticket", "")
        check("登录下发票据", bool(ticket))
        check("票据写进 cookie", ban_router.BAN_COOKIE in res.headers.get("set-cookie", ""), res.headers.get("set-cookie", ""))
        found = verify_ban_ticket(ticket)
        check("票据可校验", found and found[0] == alice.id, str(found))
        check("过期票据无效", verify_ban_ticket("1.2.3.abc") is None)

        print("== 4. 申诉页读信息 / 提交 ==")
        info = ban_router.ban_info(req(), db, ticket=ticket)
        check("能读到封禁信息", info["ban"]["active"] is True and info["ban"]["reason"] == "改判：30 天", str(info))
        check("还没有申诉记录", info["appeal"] is None, str(info.get("appeal")))

        out = ban_router.submit_appeal(BanAppealIn(message="我不是故意的，请再给一次机会", ticket=ticket), req(), db)
        check("提交成功", out.get("ok") is True and out.get("appeal"), str(out))
        appeal_id = out["appeal"]["id"]
        check("状态是待审核", out["appeal"]["status"] == "pending", out["appeal"]["status"])
        check("快照了封禁原因", out["appeal"]["banReason"] == "改判：30 天", out["appeal"]["banReason"])

        try:
            ban_router.submit_appeal(BanAppealIn(message="再交一次", ticket=ticket), req(), db)
            check("重复提交被拒", False)
        except HTTPException as exc:
            check("重复提交被拒", exc.status_code == 409, str(exc.status_code))

        try:
            ban_router.submit_appeal(BanAppealIn(message="空票据"), req(), db)
            check("没有票据/会话时 401", False)
        except HTTPException as exc:
            check("没有票据/会话时 401", exc.status_code == 401, str(exc.status_code))

        print("== 5. 后台审核 ==")
        lst = ban_router.list_appeals(db, sup, status_filter="pending", page=1, page_size=20)
        check("管理员能看到待审申诉", lst["total"] == 1, str(lst["total"]))
        row = lst["items"][0]
        check("列表带用户与封禁快照", row["username"] == "aliceban" and row["banReason"], str(row.keys()))
        check("列表带当前封禁状态", row["banned"] is True and row["currentBan"]["reason"], str(row.get("currentBan")))

        try:
            ban_router.review_appeal(
                appeal_id, AdminAppealReviewIn(approve=True, reply=""), req(), db, adm2
            )
            check("普通管理员能审普通用户", True)
        except HTTPException as exc:
            check("普通管理员能审普通用户", False, str(exc.detail))
        db.refresh(alice)
        check("通过后解封", alice.banned is False and alice.ban_reason is None, str(alice.banned))
        row = db.get(BanAppeal, appeal_id)
        check("申诉标记为已通过", row.status == "approved", row.status)
        check("审核人/时间已记", row.handled_by == adm2.id and row.handled_at is not None)

        try:
            ban_router.review_appeal(
                appeal_id, AdminAppealReviewIn(approve=False, reply=""), req(), db, sup
            )
            check("已处理过的申诉不能再审", False)
        except HTTPException as exc:
            check("已处理过的申诉不能再审", exc.status_code == 400, str(exc.status_code))

        # 解封后票据还能回来看结果
        after = ban_router.ban_info(req(), db, ticket=ticket)
        check("解封后仍能查看申诉结果", after["ban"]["active"] is False and after["appeal"]["status"] == "approved", str(after["ban"]))

        print("== 6. 驳回与再次申诉 ==")
        patch(db, sup, alice, banned=True, ban_reason="二次违规", ban_days=0)
        db.refresh(alice)
        check("永久封禁时长留空", alice.ban_until is None)
        out = ban_router.submit_appeal(BanAppealIn(message="我还是想解释一下", ticket=ticket), req(), db)
        second_id = out["appeal"]["id"]
        res = ban_router.review_appeal(
            second_id, AdminAppealReviewIn(approve=False, reply="证据不足"), req(), db, sup
        )
        db.refresh(alice)
        check("驳回后仍然封禁", alice.banned is True and res["status"] == "rejected", str(res))
        out = ban_router.submit_appeal(BanAppealIn(message="补充了新的说明材料", ticket=ticket), req(), db)
        check("驳回后可以再申诉", out.get("ok") is True and out["appeal"]["status"] == "pending")

        # 24 小时上限可配置：默认 3，提高后还能提交，调低后立即拦住
        third_id = out["appeal"]["id"]
        ban_router.review_appeal(
            third_id, AdminAppealReviewIn(approve=False, reply="仍不通过"), req(), db, sup
        )
        settings_store.set_value(db, "appeal_per_day", "5")
        db.commit()
        out = ban_router.submit_appeal(BanAppealIn(message="第四次说明", ticket=ticket), req(), db)
        check("提高申诉上限后可以继续提交", out.get("ok") is True, str(out)[:80])
        ban_router.review_appeal(
            out["appeal"]["id"], AdminAppealReviewIn(approve=False, reply=""), req(), db, sup
        )
        settings_store.set_value(db, "appeal_per_day", "1")
        db.commit()
        try:
            ban_router.submit_appeal(BanAppealIn(message="第五次说明", ticket=ticket), req(), db)
            check("调低申诉上限后按新值拦截", False)
        except HTTPException as exc:
            check(
                "调低申诉上限后按新值拦截",
                exc.status_code == 429 and "1 条" in str(exc.detail),
                f"{exc.status_code} {exc.detail}",
            )

        print("== 7. 管理员申诉归超管 ==")
        patch(db, sup, adm, banned=True, ban_reason="管理员违规", ban_days=3)
        db.refresh(adm)
        adm_ticket = ""
        try:
            get_current_user(req(create_token(adm.id, adm.token_version), "GET", "/api/me"), db)
        except HTTPException as exc:
            adm_ticket = (exc.detail or {}).get("ticket", "")
        check("管理员被封也有票据", bool(adm_ticket))
        out = ban_router.submit_appeal(BanAppealIn(message="请复核", ticket=adm_ticket), req(), db)
        adm_appeal_id = out["appeal"]["id"]
        try:
            ban_router.review_appeal(
                adm_appeal_id, AdminAppealReviewIn(approve=True, reply=""), req(), db, adm2
            )
            check("普通管理员不能审管理员的申诉", False)
        except HTTPException as exc:
            check("普通管理员不能审管理员的申诉", exc.status_code == 403, str(exc.status_code))
        ban_router.review_appeal(
            adm_appeal_id, AdminAppealReviewIn(approve=True, reply="已复核"), req(), db, sup
        )
        db.refresh(adm)
        check("超管能通过管理员的申诉", adm.banned is False)

        print("== 8. 申诉附件 ==")
        from app import appeal_attach_service as attach_svc
        from app import node_service, storage
        from app.models import AppealAttachment, Blob, BlockedBlob

        carol = new_user(db, "attachcarol")
        patch(db, sup, carol, banned=True, ban_reason="附件测试", ban_days=3)
        db.refresh(carol)
        carol_ticket = sign_ban_ticket(carol.id, str(int(carol.token_version)))
        carol_req = req()

        def att_prep(kind, name, size, digest):
            return ban_router.prepare_attachment(
                AppealAttachIn(kind=kind, name=name, size=size, sha256=digest, ticket=carol_ticket),
                carol_req,
                db,
            )

        try:
            att_prep("image", "a.png", 10, "a" * 64)
            check("默认关闭图片附件", False)
        except HTTPException as exc:
            check("默认关闭图片附件", exc.status_code == 403, str(exc.status_code))

        settings_store.set_value(db, "appeal_attach_image", "1")
        settings_store.set_value(db, "appeal_attach_image_mb", "1")
        db.commit()
        try:
            att_prep("image", "big.png", 2 * 1024 * 1024, "b" * 64)
            check("超过大小上限被拒", False)
        except HTTPException as exc:
            check("超过大小上限被拒", exc.status_code == 413, str(exc.status_code))

        db.add(BlockedBlob(sha256="c" * 64, reason="测试", blocked_by=sup.id))
        db.commit()
        try:
            att_prep("image", "blocked.png", 10, "c" * 64)
            check("封禁文件不能做附件", False)
        except HTTPException as exc:
            check("封禁文件不能做附件", exc.status_code == 403, str(exc.status_code))

        # 网盘已有同哈希：秒传引用，不再收内容，且引用计数 +1
        payload = b"cloudnetp-appeal-attach-demo"
        digest = hashlib.sha256(payload).hexdigest()
        tmp = storage.new_tmp_path()
        tmp.write_bytes(payload)
        storage.commit_tmp(tmp, digest)
        node_service.retain_blob(db, digest, len(payload))
        db.commit()
        before_ref = db.get(Blob, digest).ref_count
        out = att_prep("image", "reuse.png", len(payload), digest)
        instant = out.get("attachment") or {}
        check("网盘已有同哈希时秒传", bool(instant.get("id")), str(out)[:80])
        db.expire_all()
        check(
            "秒传会加一份引用",
            db.get(Blob, digest).ref_count == before_ref + 1,
            str(db.get(Blob, digest).ref_count),
        )
        ban_router.delete_attachment(instant["id"], carol_req, db, ticket=carol_ticket)
        db.expire_all()
        check(
            "删掉暂存附件会释放引用",
            db.get(Blob, digest).ref_count == before_ref,
            str(db.get(Blob, digest).ref_count),
        )

        body = b"brand-new-image-bytes"
        body_sha = hashlib.sha256(body).hexdigest()
        out = att_prep("image", "新图.png", len(body), body_sha)
        check("网盘没有同哈希时要求上传内容", out.get("upload") is True, str(out))

        def raw_upload(raw: bytes, declared: str, name: str):
            query = (
                f"ticket={quote(carol_ticket)}&kind=image"
                f"&size={len(raw)}&sha256={declared}"
            )
            request = raw_request(
                "/api/ban/appeal/attachment",
                raw,
                {
                    "content-length": str(len(raw)),
                    "x-file-name": quote(name),
                },
                query,
            )
            return asyncio.run(
                ban_router.upload_attachment(
                    request,
                    db,
                    ticket=carol_ticket,
                    kind="image",
                    size=len(raw),
                    sha256=declared,
                    filename=quote(name),
                )
            )

        res = raw_upload(body, body_sha, "新图.png")
        uploaded = res.get("attachment") or {}
        check("裸 body 上传落行", bool(uploaded.get("id")), str(res)[:80])
        check("文件按内容哈希落盘", storage.blob_exists(body_sha, len(body)))
        check("附件名解码正确", uploaded.get("name") == "新图.png", str(uploaded.get("name")))
        try:
            raw_upload(body, "d" * 64, "bad.png")
            check("内容哈希对不上被拒", False)
        except HTTPException as exc:
            check("内容哈希对不上被拒", exc.status_code == 409, str(exc.status_code))

        # 附件删掉后 blob 引用要真的归零：只有附件这一份引用时，行和磁盘文件都该消失
        lone = b"lone-attachment-bytes" * 12
        lone_sha = hashlib.sha256(lone).hexdigest()
        lone_res = raw_upload(lone, lone_sha, "单独附件.bin")
        lone_id = int((lone_res.get("attachment") or {}).get("id") or 0)
        check("单独附件已入库", bool(lone_id))
        lone_blob = db.get(Blob, lone_sha)
        check(
            "blob 只有附件这一份引用",
            lone_blob is not None and lone_blob.ref_count == 1,
            getattr(lone_blob, "ref_count", None),
        )
        ban_router.delete_attachment(lone_id, carol_req, db, ticket=carol_ticket)
        db.expire_all()
        check("删附件后 blob 记录清掉", db.get(Blob, lone_sha) is None)
        check("磁盘文件也回收", not storage.blob_exists(lone_sha))

        # 名额上限：每条申诉最多 5 个（含刚上传的这条）
        for i in range(4):
            db.add(
                AppealAttachment(
                    user_id=carol.id,
                    appeal_id=None,
                    sha256=f"{i:064d}",
                    name=f"占位{i}.png",
                    size=1,
                    kind="image",
                    created_at=utcnow(),
                )
            )
        db.commit()
        try:
            att_prep("image", "第六个.png", 10, "f" * 64)
            check("超过 5 个附件被拒", False)
        except HTTPException as exc:
            check("超过 5 个附件被拒", exc.status_code == 409, str(exc.status_code))

        out = ban_router.submit_appeal(
            BanAppealIn(
                message="附图说明", ticket=carol_ticket, attachment_ids=[uploaded["id"]]
            ),
            carol_req,
            db,
        )
        bound = (out.get("appeal") or {}).get("attachments") or []
        check(
            "提交申诉时附件一起绑定",
            len(bound) == 1 and bound[0]["id"] == uploaded["id"],
            str(bound)[:80],
        )
        row = db.get(AppealAttachment, uploaded["id"])
        check(
            "附件已挂到申诉",
            row is not None and row.appeal_id == (out.get("appeal") or {}).get("id"),
            str(getattr(row, "appeal_id", None)),
        )

        lst = ban_router.list_appeals(db, sup, status_filter="all", page=1, page_size=100)
        mine = next(
            (item for item in lst["items"] if item["id"] == out["appeal"]["id"]), None
        )
        check("后台列表带出附件", bool(mine and mine["attachments"]), str(mine and mine["attachments"]))

        from app import cleanup_service

        check(
            "孤儿清理会保护申诉附件",
            body_sha in cleanup_service._referenced_shas(db),
            body_sha[:12],
        )
        # 节点全删光也不代表能删文件：附件还引用着，release_blob 必须兜住
        node_service.release_blob(db, body_sha)
        db.flush()
        check(
            "附件引用还在时不删 blob",
            db.get(Blob, body_sha) is not None and storage.blob_exists(body_sha, len(body)),
            str(db.get(Blob, body_sha) is not None),
        )

        owner_resp = ban_router.get_attachment(uploaded["id"], carol_req, db, ticket=carol_ticket)
        check("主人能取自己的附件", getattr(owner_resp, "status_code", 0) == 200)
        check(
            "图片按扩展名内联",
            "image/png" in (owner_resp.headers.get("content-type") or ""),
            str(owner_resp.headers.get("content-type")),
        )
        admin_req = req(cookie=create_token(sup.id, sup.token_version))
        admin_resp = ban_router.get_attachment(uploaded["id"], admin_req, db, ticket="")
        check("管理员能取附件", getattr(admin_resp, "status_code", 0) == 200)
        other = new_user(db, "attachbob")
        other_req = req(cookie=create_token(other.id, other.token_version))
        try:
            ban_router.get_attachment(uploaded["id"], other_req, db, ticket="")
            check("别人不能取附件", False)
        except HTTPException as exc:
            check("别人不能取附件", exc.status_code == 403, str(exc.status_code))

        # 被设备下线（sid 撤销）后的管理员 cookie：不能再按 id 枚举附件
        from app import session_service

        admin_sess = session_service.start_session(db, sup, carol_req)
        db.commit()
        revoked_admin = req(cookie=create_token(sup.id, sup.token_version, sid=admin_sess.sid))
        code = getattr(
            ban_router.get_attachment(uploaded["id"], revoked_admin, db, ticket=""),
            "status_code",
            0,
        )
        check("撤销前管理员能取附件", code == 200, code)
        session_service.revoke_sid(db, sup.id, admin_sess.sid)
        db.commit()
        try:
            ban_router.get_attachment(uploaded["id"], revoked_admin, db, ticket="")
            check("撤销后管理员取附件被拒", False)
        except HTTPException as exc:
            check("撤销后管理员取附件被拒", exc.status_code == 403, str(exc.status_code))

        stale = AppealAttachment(
            user_id=carol.id,
            appeal_id=None,
            sha256="e" * 64,
            name="old.png",
            size=1,
            kind="image",
            created_at=utcnow() - timedelta(hours=48),
        )
        db.add(stale)
        db.commit()
        removed = attach_svc.purge_expired(db)
        check(
            "超过 24 小时的暂存附件被回收",
            removed >= 1 and db.get(AppealAttachment, stale.id) is None,
            str(removed),
        )

        print("== 8.6 申诉会话撤销 ==")
        from app import session_service

        sess = session_service.start_session(db, carol, carol_req)
        db.commit()
        revoked_req = req(cookie=create_token(carol.id, carol.token_version, sid=sess.sid))
        check(
            "带 sid 的会话能解析",
            ban_router._from_session(revoked_req, db) is not None,
        )
        session_service.revoke_sid(db, carol.id, sess.sid)
        db.commit()
        check(
            "会话被撤销后不再认这张 cookie",
            ban_router._from_session(revoked_req, db) is None,
        )
        try:
            ban_router._resolve(revoked_req, db)
            check("撤销会话解析 401", False)
        except HTTPException as exc:
            check("撤销会话解析 401", exc.status_code == 401, str(exc.status_code))
        try:
            ban_router.submit_appeal(BanAppealIn(message="撤销后的申诉"), revoked_req, db)
            check("撤销会话提交申诉被拒", False)
        except HTTPException as exc:
            check("撤销会话提交申诉被拒", exc.status_code == 401, str(exc.status_code))

        print("== 9. 到期自动解封 ==")
        patch(db, sup, alice, banned=True, ban_reason="临时", ban_days=1)
        db.refresh(alice)
        alice.ban_until = utcnow() - timedelta(minutes=1)
        db.commit()
        check("到期判定", ban_service.is_expired(alice) is True)
        before = alice.token_version
        user = get_current_user(req(create_token(alice.id, before), "GET", "/api/me"), db)
        check("到期后直接放行", user.id == alice.id)
        db.refresh(alice)
        check("到期后清空封禁字段", alice.banned is False and alice.ban_reason is None)
        logs = db.query(AuditLog).filter(AuditLog.action == "ban_expired").count()
        check("自动解封有审计", logs >= 1, str(logs))

        print("== 10. 审计动作字典 ==")
        check("ai_tool 不再显示「其它操作」", audit.describe("ai_tool")["label"] == "看板娘调用工具", audit.describe("ai_tool")["label"])
        unknown = [a for a in audit.ACTIONS if audit.describe(a)["label"] == "其它操作"]
        check("所有登记动作都有中文名", not unknown, str(unknown))
        check("申诉动作已登记", audit.describe("admin_appeal_approve")["group"] == "管理")

        print("== 11. 解封后能正常登录 ==")
        res = auth_router.login(
            LoginIn(username="aliceban", password="Passw0rd!2024"), req(), Response(), db
        )
        check("解封后登录成功", isinstance(res, dict) and res.get("user", {}).get("username") == "aliceban", str(type(res)))

    print()
    print(f"通过 {PASS} / {PASS + FAIL}")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
