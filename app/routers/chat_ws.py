"""聊天 WebSocket：浏览器连上后按会话订阅，服务端增量推送新消息/撤回更新。

认证复用登录 Cookie（Handshake 里的 cloudnetp_session），不额外发明 token；
每个连接 1 秒查一次当前订阅会话的增量（与 HTTP 轮询同口径），客户端收到
``messages`` 事件即可直接追加/DOM 更新，不再发 3 秒 HTTP 轮询；连接断开时
前端自动回退到原来的轮询。

协议：
  C -> S: {"type":"subscribe","conversationId":1,"afterId":123,"recalledSince":"..."}
  C -> S: {"type":"ping"}
  S -> C: {"type":"ready"}
  S -> C: {"type":"subscribed","conversationId":1,"latestId":123}
  S -> C: {"type":"messages","conversationId":1,"items":[...],"updated":[...],"latestId":...}
  S -> C: {"type":"error","message":"..."}   同一次订阅内连续失败只报一次
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, HTTPException, WebSocket, WebSocketDisconnect

from .. import chat_service as cs
from .. import session_service
from ..config import settings
from ..db import get_db
from ..deps import get_current_user  # noqa: F401 - 文档引用：WebSocket 复用同一套会话语义
from ..models import User
from ..security import decode_token

log = logging.getLogger("uvicorn.error").getChild("cloudnetp.chat_ws")

router = APIRouter(prefix="/api/chat", tags=["chat"])

POLL_SECONDS = 1.0


def _ws_user(db, token: str | None) -> User | None:
    if not token:
        return None
    payload = decode_token(token)
    if not payload:
        return None
    user = db.get(User, int(payload.get("u", 0) or 0))
    if not user or int(payload.get("v", 0)) != int(user.token_version or 0):
        return None
    sid = payload.get("s")
    if sid:
        row = session_service.find_by_sid(db, str(sid))
        if not row or row.user_id != user.id or row.revoked_at is not None:
            return None
    if user.banned:
        return None
    return user


@router.websocket("/ws")
async def chat_ws(websocket: WebSocket) -> None:
    """聊天实时通道：握手认证成功后接受，按订阅推送增量。"""
    token = websocket.cookies.get(settings.COOKIE_NAME)
    if not token:
        # 兼容不能带 Cookie 的客户端用 query 传 token（仅用于测试/脚本）
        token = websocket.query_params.get("token")
    with db_session() as session:
        user = _ws_user(session, token)
        if user is None:
            await websocket.close(code=4401)
            return
        user_id = user.id

    await websocket.accept()
    await websocket.send_json({"type": "ready"})
    sub_conv_id: int | None = None
    after_id = 0
    recall_since: str | None = None
    last_poll = 0.0
    error_notified = False
    wake = asyncio.Event()
    gone = False

    async def poll_once():
        nonlocal after_id, recall_since, last_poll, sub_conv_id, error_notified
        if sub_conv_id is None or gone:
            return
        now = asyncio.get_event_loop().time()
        if now - last_poll < 0.4:
            return
        last_poll = now
        started = datetime.now(timezone.utc)
        try:
            with db_session() as s:
                me = _ws_user(s, token)
                if me is None:
                    done = await websocket.close(code=4401)
                    raise WebSocketDisconnect(code=4401)
                data = cs.ws_sync(s, me, sub_conv_id, after_id, recall_since)
        except WebSocketDisconnect:
            raise
        except HTTPException as exc:
            # 会话不存在 / 不在会话里：这次订阅的每次轮询都会得到同一个结果，
            # 只报一次，不再每秒推一条相同的 error。订阅保留不退：主备切换后
            # 次库可能短暂读不到刚建的会话，一次 404 不该让连接从此静默。
            detail = exc.detail
            message = detail.get("message") if isinstance(detail, dict) else detail
            if not error_notified:
                await websocket.send_json({"type": "error", "message": str(message or exc.message)})
                error_notified = True
            return
        except Exception as exc:  # noqa: BLE001 - 瞬时 DB 抖动等，保留订阅下一轮再试
            # 异常原文可能带 SQL / 连接信息，只进服务端日志，不下发客户端
            if error_notified:
                log.debug("chat ws sync failed (conv=%s)", sub_conv_id, exc_info=exc)
            else:
                log.warning("chat ws sync failed (conv=%s)", sub_conv_id, exc_info=exc)
                error_notified = True
                await websocket.send_json({"type": "error", "message": "系统繁忙，请稍后重试"})
            return
        error_notified = False
        items = data.get("items") or []
        updated = data.get("updated") or []
        after_id = max(int(after_id or 0), int(data.get("latestId") or 0))
        # 与前端 HTTP 轮询一致的 30 秒重叠窗口，重复的撤回更新由前端 recallSynced 去重
        recall_since = (started - timedelta(seconds=30)).isoformat().replace("+00:00", "Z")
        if items or updated:
            await websocket.send_json(
                {
                    "type": "messages",
                    "conversationId": sub_conv_id,
                    "items": items,
                    "updated": updated,
                    "latestId": after_id,
                }
            )

    async def receiver():
        nonlocal sub_conv_id, after_id, recall_since, last_poll, error_notified, gone
        try:
            while True:
                raw = await websocket.receive_json()
                if not isinstance(raw, dict):
                    continue
                kind = str(raw.get("type") or "")
                if kind == "ping":
                    await websocket.send_json({"type": "pong"})
                elif kind == "subscribe":
                    try:
                        cid = int(raw.get("conversationId"))
                    except (TypeError, ValueError):
                        continue
                    sub_conv_id = cid
                    after_id = max(0, int(raw.get("afterId") or 0))
                    recall_since = str(raw.get("recalledSince") or "") or None
                    last_poll = 0.0
                    error_notified = False
                    await websocket.send_json(
                        {"type": "subscribed", "conversationId": cid, "latestId": after_id}
                    )
                    wake.set()
                elif kind == "unsubscribe":
                    sub_conv_id = None
        except WebSocketDisconnect:
            gone = True
            return
        except (ValueError, TypeError, RuntimeError):
            gone = True
            return

    async def poller():
        while not gone:
            try:
                await asyncio.wait_for(wake.wait(), timeout=1.0)
            except asyncio.TimeoutError:
                pass
            wake.clear()
            if gone:
                return
            try:
                await poll_once()
            except WebSocketDisconnect:
                return

    try:
        await asyncio.gather(receiver(), poller())
    except WebSocketDisconnect:
        return
    except Exception:  # noqa: BLE001
        log.debug("chat websocket closed", exc_info=True)


def db_session():
    """每次轮询起一个短会话，避免长连接持有脏 Session。"""
    from .. import db_failover

    return db_failover.current_sessionmaker()()
