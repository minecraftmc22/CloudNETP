# -*- coding: utf-8 -*-
"""AI 审核服务回归：配置、三类对象、模型解析、一键处置、自动阈值、权限。

不依赖外部服务：假 OpenAI / Anthropic 上游 + 临时 SQLite，直接调 service。
    ./.venv/Scripts/python.exe scripts/ai_audit_smoke.py
"""

from __future__ import annotations

import json
import os
import queue
import shutil
import sys
import tempfile
import threading
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="cloudnetp-ai-audit-")).resolve()
os.environ["DATABASE_URL"] = f"sqlite:///{(TMP / 'ui.db').as_posix()}"
os.environ["STORAGE_DIR"] = str(TMP / "storage")
os.environ["DB_FALLBACK_ENABLED"] = "0"
os.environ["DB_PROBE_INTERVAL"] = "0"
os.environ["DB_MIRROR_INTERVAL"] = "0"
sys.path.insert(0, str(ROOT))

from fastapi import HTTPException  # noqa: E402
from sqlalchemy import select, text  # noqa: E402

from app import ai_audit_config, ai_audit_service, audit  # noqa: E402
from app.db import SessionLocal, engine, ensure_schema  # noqa: E402
from app.deps import require_admin  # noqa: E402
from app.models import (  # noqa: E402
    AiAudit,
    BanAppeal,
    ChatReport,
    Notice,
    ShareReport,
    User,
    utcnow,
)
from app.security import hash_password  # noqa: E402

PASS = FAIL = 0


def check(label: str, ok: bool, extra: str = "") -> None:
    global PASS, FAIL
    if ok:
        PASS += 1
        print(f"  OK   {label} {extra}")
    else:
        FAIL += 1
        print(f"  FAIL {label} {extra}")


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    replies: queue.Queue = queue.Queue()
    requests: list[tuple[str, dict]] = []

    def log_message(self, *args):  # noqa: D401
        return

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        body = json.loads(raw or b"{}")
        Handler.requests.append((self.path, body))
        content = Handler.replies.get(timeout=10)
        if self.path.endswith("/messages"):
            obj = {"content": [{"type": "text", "text": content}]}
        else:
            obj = {"choices": [{"message": {"content": content}}]}
        data = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def reply(
    verdict: str,
    confidence: int,
    reason: str = "",
    user_reply: str = "",
    ban_days: int | None = None,
) -> None:
    Handler.replies.put(
        json.dumps(
            {
                "verdict": verdict,
                "confidence": confidence,
                "reason": reason or "测试理由",
                "user_reply": user_reply or f"给用户：{reason or '测试理由'}",
                "ban_days": ban_days,
            },
            ensure_ascii=False,
        )
    )


def main() -> int:
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    fake_base = f"http://127.0.0.1:{server.server_port}/v1"

    ensure_schema(engine)
    with SessionLocal() as db:
        admin = User(
            username="auditadmin",
            password_hash=hash_password("Passw0rd!2024"),
            role=1,
            is_super=True,
            created_at=utcnow(),
        )
        admin2 = User(
            username="auditadmin2",
            password_hash=hash_password("Passw0rd!2024"),
            role=1,
            is_super=False,
            created_at=utcnow(),
        )
        normal = User(
            username="audituser",
            password_hash=hash_password("Passw0rd!2024"),
            created_at=utcnow(),
        )
        target = User(
            username="audittarget",
            password_hash=hash_password("Passw0rd!2024"),
            banned=True,
            ban_reason="spam",
            banned_at=utcnow(),
            created_at=utcnow(),
        )
        chat_target = User(
            username="auditchat",
            password_hash=hash_password("Passw0rd!2024"),
            created_at=utcnow(),
        )
        db.add_all([admin, admin2, normal, target, chat_target])
        db.commit()
        db.refresh(admin)
        db.refresh(admin2)
        db.refresh(normal)
        db.refresh(target)
        db.refresh(chat_target)

        report = ShareReport(
            share_id=0,
            token="t" * 20,
            first_name="bad.txt",
            size=10,
            reason="垃圾广告",
            status="pending",
            created_at=utcnow(),
        )
        chat = ChatReport(
            message_id=999999,
            conversation_id=0,
            reporter_id=normal.id,
            target_id=chat_target.id,
            reason="辱骂",
            snapshot="[text] 你是个坏人",
            status="pending",
            created_at=utcnow(),
        )
        appeal = BanAppeal(
            user_id=target.id,
            message="我不是故意的，请解封",
            status="pending",
            ban_reason="spam",
            created_at=utcnow(),
        )
        db.add_all([report, chat, appeal])
        db.commit()
        for row in (report, chat, appeal):
            db.refresh(row)

        print("\n[A] 配置与权限")
        check("普通用户不能进后台", _is_denied(lambda: require_admin(normal)))
        check("普通管理员可以进后台", require_admin(admin2).id == admin2.id)
        cfg = ai_audit_config.save(
            db,
            {
                "enabled": True,
                "baseUrl": fake_base,
                "key": "sk-test-123456",
                "model": "audit-model",
                "autoEnabled": False,
                "autoMinConfidence": 90,
                "autoIntervalSeconds": 30,
            },
        )
        check("配置已就绪", cfg["ready"] is True)
        check("自动处置间隔回显", cfg.get("autoIntervalSeconds") == 30, str(cfg.get("autoIntervalSeconds")))
        check(
            "旧分钟配置换算成秒",
            ai_audit_config._decrypt({"autoIntervalMinutes": 2}).get("autoIntervalSeconds") == 120,
        )
        check("密钥只回掩码", cfg["hasKey"] and "sk-test" not in json.dumps(cfg))
        raw = db.execute(
            text("select v from system_settings where k='ai_audit_config'")
        ).scalar() or ""
        check("密钥密文入库", "enc:" in raw and "sk-test" not in raw)

        print("\n[B] 三类对象 AI 审核")
        reply("approve", 92, "广告内容明显", user_reply="举报已处理，相关分享已下架")
        result = ai_audit_service.run(db, "report", report.id, admin_id=admin.id)
        check("分享举报判定通过", result["verdict"] == "approve" and result["confidence"] == 92)
        check(
            "管理员理由与用户回复分开",
            result["reason"] == "广告内容明显"
            and result["userReply"] == "举报已处理，相关分享已下架",
            str(result),
        )
        q = ai_audit_service.queue(db, kind="all", limit=10, me=admin)
        item = next(x for x in q["items"] if x["kind"] == "report" and x["id"] == report.id)
        check("队列带出 AI 结果", item["ai"] and item["ai"]["verdict"] == "approve")
        check("队列带出用户回复", item["ai"]["userReply"] == "举报已处理，相关分享已下架")

        reply("reject", 80, "没有证据")
        result = ai_audit_service.run(db, "chat", chat.id, admin_id=admin.id)
        check("聊天举报判定驳回", result["verdict"] == "reject")

        reply("approve", 95, "申诉合理")
        result = ai_audit_service.run(db, "appeal", appeal.id, admin_id=admin.id)
        check("申诉判定通过", result["verdict"] == "approve")

        print("\n[C] 一键处置")
        ai_audit_service.apply(db, "report", report.id, admin=admin)
        db.expire_all()
        check("分享举报已通过", db.get(ShareReport, report.id).status == "approved")
        ai_audit_service.apply(db, "chat", chat.id, admin=admin)
        db.expire_all()
        check("聊天举报已驳回", db.get(ChatReport, chat.id).status == "rejected")
        ai_audit_service.apply(db, "appeal", appeal.id, admin=admin, reply="通过申诉")
        db.expire_all()
        check("申诉已通过并解封", db.get(BanAppeal, appeal.id).status == "approved")
        check("用户已解封", db.get(User, target.id).banned is False)
        applied = db.scalar(
            select(AiAudit).where(
                AiAudit.target_type == "appeal", AiAudit.target_id == appeal.id
            )
        )
        check("结果标记为已处置", applied is not None and applied.applied is True)

        print("\n[C2] 申诉驳回时 AI 改封禁时长")
        target.banned = True
        target.ban_reason = "spam"
        target.banned_at = utcnow()
        target.ban_until = None
        db.add(target)
        appeal3 = BanAppeal(
            user_id=target.id,
            message="再给我一次机会",
            status="pending",
            ban_reason="spam",
            created_at=utcnow(),
        )
        db.add(appeal3)
        db.commit()
        db.refresh(appeal3)
        reply(
            "reject",
            88,
            "重复违规，维持封禁",
            user_reply="维持封禁，请 7 天后再申诉",
            ban_days=7,
        )
        result = ai_audit_service.run(db, "appeal", appeal3.id, admin_id=admin.id)
        check("AI 给出封禁天数", result["banDays"] == 7, str(result.get("banDays")))
        check("用户回复入库", result["userReply"] == "维持封禁，请 7 天后再申诉")
        ai_audit_service.apply(db, "appeal", appeal3.id, admin=admin)
        db.expire_all()
        row3 = db.get(BanAppeal, appeal3.id)
        target = db.get(User, target.id)
        check("申诉已驳回", row3.status == "rejected", row3.status)
        check("用户看到 AI 回复", row3.reply == "维持封禁，请 7 天后再申诉", str(row3.reply))
        check("账号仍在封禁", target.banned is True)
        check(
            "封禁到期时间改为 7 天后",
            target.ban_until is not None
            and timedelta(days=6, hours=23) < target.ban_until - utcnow() <= timedelta(days=7, minutes=1),
            str(target.ban_until),
        )

        print("\n[C3] AI 无法决定 -> 通知管理员")
        target3 = User(
            username="audituncertain",
            password_hash=hash_password("Passw0rd!2024"),
            banned=True,
            ban_reason="spam",
            banned_at=utcnow(),
            created_at=utcnow(),
        )
        db.add(target3)
        db.commit()
        db.refresh(target3)
        appeal4 = BanAppeal(
            user_id=target3.id,
            message="证据不足的申诉",
            status="pending",
            ban_reason="spam",
            created_at=utcnow(),
        )
        db.add(appeal4)
        db.commit()
        db.refresh(appeal4)
        notice_title = "AI 无法判断是否解封，请人工审核"
        before = db.query(Notice).filter(Notice.title == notice_title).count()
        reply("uncertain", 20, "材料不足，无法判断")
        ai_audit_service.run(db, "appeal", appeal4.id, admin_id=admin.id)
        after = db.query(Notice).filter(Notice.title == notice_title).count()
        check("AI 不确定时通知管理员", after > before, f"{before} -> {after}")
        reply("uncertain", 20, "材料仍然不足")
        ai_audit_service.run(db, "appeal", appeal4.id, admin_id=admin.id)
        again = db.query(Notice).filter(Notice.title == notice_title).count()
        check("同一结论重跑不重复通知", again == after, f"{after} -> {again}")

        print("\n[C4] 管理员重审已处理申诉")
        reply("reject", 91, "重审后仍驳回", user_reply="重审结论：维持封禁", ban_days=3)
        reaudit = ai_audit_service.rerun_appeal(db, appeal3.id, admin_id=admin.id)
        db.expire_all()
        re_row = db.get(BanAppeal, appeal3.id)
        check(
            "重审返回新 AI 结论",
            reaudit.get("ok") is True and reaudit["aiAudit"]["verdict"] == "reject",
            str(reaudit)[:160],
        )
        check("重审把已处理申诉重置回待审核", re_row.status == "pending", re_row.status)
        check(
            "重审结果带出原始输出（思考材料）",
            bool(reaudit.get("aiAudit", {}).get("raw")),
            str((reaudit.get("aiAudit", {}) or {}).get("raw", ""))[:60],
        )

        print("\n[D] uncertain 不允许采纳")
        extra = ShareReport(
            share_id=0,
            token="u" * 20,
            first_name="maybe.txt",
            size=1,
            reason="不确定",
            status="pending",
            created_at=utcnow(),
        )
        db.add(extra)
        db.commit()
        db.refresh(extra)
        reply("uncertain", 30, "证据不足")
        ai_audit_service.run(db, "report", extra.id, admin_id=admin.id)
        check(
            "uncertain 采纳被拒",
            _is_denied(lambda: ai_audit_service.apply(db, "report", extra.id, admin=admin)),
        )

        print("\n[E] 管理员申诉权限")
        target2 = User(
            username="auditadmin3",
            password_hash=hash_password("Passw0rd!2024"),
            role=1,
            is_super=False,
            banned=True,
            ban_reason="test",
            banned_at=utcnow(),
            created_at=utcnow(),
        )
        db.add(target2)
        db.commit()
        db.refresh(target2)
        appeal2 = BanAppeal(
            user_id=target2.id,
            message="我是管理员",
            status="pending",
            ban_reason="test",
            created_at=utcnow(),
        )
        db.add(appeal2)
        db.commit()
        db.refresh(appeal2)
        reply("approve", 99, "看起来合理")
        ai_audit_service.run(db, "appeal", appeal2.id, admin_id=admin2.id)
        check(
            "普通管理员不能采纳管理员申诉",
            _is_denied(
                lambda: ai_audit_service.apply(db, "appeal", appeal2.id, admin=admin2)
            ),
        )

        print("\n[F] 自动处置与阈值")
        ai_audit_config.save(db, {"autoEnabled": True, "autoMinConfidence": 90})
        # 已经有 AI 结论、但还没点采纳的：自动处置也应该直接处理
        auto_ready = ShareReport(
            share_id=0, token="f" * 20, first_name="auto-ready.txt", size=1,
            reason="已有结论", status="pending", created_at=utcnow(),
        )
        db.add(auto_ready)
        db.commit()
        db.refresh(auto_ready)
        reply("reject", 97, "已有明确结论", user_reply="已自动驳回")
        ai_audit_service.run(db, "report", auto_ready.id, admin_id=admin.id)
        auto_ok = ShareReport(
            share_id=0, token="a" * 20, first_name="auto-ok.txt", size=1,
            reason="明显违规", status="pending", created_at=utcnow(),
        )
        auto_low = ShareReport(
            share_id=0, token="b" * 20, first_name="auto-low.txt", size=1,
            reason="看不清", status="pending", created_at=utcnow(),
        )
        db.add_all([auto_ok, auto_low])
        db.commit()
        db.refresh(auto_ok)
        db.refresh(auto_low)
        reply("approve", 96, "高置信度")
        reply("approve", 20, "低置信度")
        ai_audit_service._auto_cycle(db, ai_audit_config.resolved(db))
        db.expire_all()
        check("已有结论的待审项被自动采纳", db.get(ShareReport, auto_ready.id).status == "rejected")
        ready_review = db.scalar(
            select(AiAudit).where(
                AiAudit.target_type == "report", AiAudit.target_id == auto_ready.id
            )
        )
        check("自动采纳会标记 applied", ready_review is not None and ready_review.applied is True)
        check("高置信度自动通过", db.get(ShareReport, auto_ok.id).status == "approved")
        check("低置信度留在人工", db.get(ShareReport, auto_low.id).status == "pending")

        # 申诉：只自动驳回，建议解封永远留给人工；自动驳回不改封禁时长
        appeal_reject = BanAppeal(
            user_id=target.id, message="申诉甲", status="pending",
            ban_reason="spam", created_at=utcnow(),
        )
        appeal_approve = BanAppeal(
            user_id=target.id, message="申诉乙", status="pending",
            ban_reason="spam", created_at=utcnow(),
        )
        db.add_all([appeal_reject, appeal_approve])
        db.commit()
        db.refresh(appeal_reject)
        db.refresh(appeal_approve)
        db.add_all(
            [
                AiAudit(
                    target_type="appeal", target_id=appeal_reject.id, verdict="reject",
                    reason="材料空洞", user_reply="申诉未通过", ban_days=3650,
                    confidence=96, model="test", applied=False, created_at=utcnow(),
                ),
                AiAudit(
                    target_type="appeal", target_id=appeal_approve.id, verdict="approve",
                    reason="理由具体", user_reply="已解封",
                    confidence=96, model="test", applied=False, created_at=utcnow(),
                ),
            ]
        )
        db.commit()
        ban_before = (db.get(User, target.id).banned, db.get(User, target.id).ban_until)
        ai_audit_service._auto_adopt(db, ai_audit_config.resolved(db))
        db.expire_all()
        check("申诉高置信度驳回自动执行", db.get(BanAppeal, appeal_reject.id).status == "rejected")
        check("申诉建议解封不自动执行", db.get(BanAppeal, appeal_approve.id).status == "pending")
        target_now = db.get(User, target.id)
        check(
            "自动驳回不采用 AI 的建议天数（封禁时长不变）",
            target_now is not None and (target_now.banned, target_now.ban_until) == ban_before,
            str((target_now.banned, target_now.ban_until)),
        )

        # 「建议解封」的申诉不能占住自动处置名额：取前 5 条是按时间排的
        blockers = [
            BanAppeal(
                user_id=target.id, message=f"占位申诉 {i}", status="pending",
                ban_reason="spam", created_at=utcnow() - timedelta(minutes=30 - i),
            )
            for i in range(5)
        ]
        behind = BanAppeal(
            user_id=target.id, message="排在后面但该自动驳回", status="pending",
            ban_reason="spam", created_at=utcnow(),
        )
        db.add_all([*blockers, behind])
        db.commit()
        for row in blockers:
            db.refresh(row)
            db.add(
                AiAudit(
                    target_type="appeal", target_id=row.id, verdict="approve",
                    confidence=96, model="test", applied=False, created_at=utcnow(),
                )
            )
        db.refresh(behind)
        db.add(
            AiAudit(
                target_type="appeal", target_id=behind.id, verdict="reject",
                confidence=96, model="test", applied=False, created_at=utcnow(),
            )
        )
        db.commit()
        ai_audit_service._auto_adopt(db, ai_audit_config.resolved(db))
        db.expire_all()
        check(
            "建议解封的申诉不占后面自动驳回的名额",
            db.get(BanAppeal, behind.id).status == "rejected",
            str(db.get(BanAppeal, behind.id).status),
        )
        ai_audit_config.save(db, {"autoEnabled": False})

        print("\n[G] Anthropic 协议")
        ai_audit_config.save(db, {"protocol": "anthropic"})
        anthropic_report = ShareReport(
            share_id=0, token="c" * 20, first_name="claude.txt", size=1,
            reason="测试协议", status="pending", created_at=utcnow(),
        )
        db.add(anthropic_report)
        db.commit()
        db.refresh(anthropic_report)
        reply("reject", 77, "claude 判定")
        result = ai_audit_service.run(db, "report", anthropic_report.id, admin_id=admin.id)
        check("Anthropic 也能解析", result["verdict"] == "reject")
        paths = [path for path, _ in Handler.requests]
        check("确实走了 /messages", any(p.endswith("/messages") for p in paths), str(paths[-1:]))

        print("\n[G2] 一键批量审核")
        batch1 = ShareReport(
            share_id=0, token="d" * 20, first_name="batch-1.txt", size=1,
            reason="批量 1", status="pending", created_at=utcnow(),
        )
        batch2 = ShareReport(
            share_id=0, token="e" * 20, first_name="batch-2.txt", size=1,
            reason="批量 2", status="pending", created_at=utcnow(),
        )
        db.add_all([batch1, batch2])
        db.commit()
        db.refresh(batch1)
        db.refresh(batch2)
        reply("approve", 90, "批量通过", user_reply="已处理 1")
        reply("reject", 85, "批量驳回", user_reply="已处理 2")
        batch = ai_audit_service.batch_run(db, kind="report", limit=5, admin_id=admin.id)
        check("一键审核跑了 2 条", batch["ran"] == 2 and batch["failed"] == 0, str(batch)[:100])
        check(
            "批量结果已入库",
            db.scalar(
                select(AiAudit).where(
                    AiAudit.target_type == "report", AiAudit.target_id == batch1.id
                )
            )
            is not None,
        )

        print("\n[H] 审计动作")
        check("AI 审核动作有中文名", audit.describe("ai_audit_run")["label"] == "AI 审核")
        check("自动处置动作有中文名", audit.describe("ai_audit_auto_apply")["label"] == "AI 自动处置")
        check("安全入口动作有中文名", audit.describe("admin_security_entry")["label"] == "修改后台安全入口")

        print("\n[H2] 畸形上游响应不崩")
        extract = ai_audit_service._extract_response_text
        check("choices 里不是对象", extract({"choices": ["oops"]}, "openai") == "")
        check("choices 不是数组", extract({"choices": {"0": "x"}}, "openai") == "")
        check("message 不是对象", extract({"choices": [{"message": "x"}]}, "openai") == "")
        check("最外层不是对象", extract(["x"], "openai") == "")
        check("anthropic 内容块不是对象", extract({"content": ["x"]}, "anthropic") == "")
        check(
            "正常结构仍能取正文",
            extract({"choices": [{"message": {"content": "ok"}}]}, "openai") == "ok",
        )

    server.shutdown()
    shutil.rmtree(TMP, ignore_errors=True)
    print(f"\n===== {PASS} 通过 / {FAIL} 失败 =====")
    return 1 if FAIL else 0


def _is_denied(fn) -> bool:
    try:
        fn()
    except HTTPException as exc:
        return exc.status_code in (400, 403, 404)
    except ai_audit_service.AiAuditError:
        return True
    return False


if __name__ == "__main__":
    raise SystemExit(main())
