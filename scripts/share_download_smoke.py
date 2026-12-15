# -*- coding: utf-8 -*-
"""分享创建 + 下载计次回归（含 Range 绕过）与取件码计次。

  A. 创建单文件 / 文件夹分享成功（防止 blocked_in_subtree 重名那类 500）
  B. 文件夹里有被拉黑文件 → 创建分享 403
  C. 限 1 次的分享：普通 GET 计 1 次，第二次 410
  D. `Range: bytes=0-` / `bytes=1-` 也算一次（不能再无限下）
  E. 带续传票据的中间 Range 不计次；次数用完后在途分段仍能下完
  F. 取件码同样：Range 不再绕过，限 1 次后 410
  G. 模块级函数没有重名（本次事故的系统性检查）

跑法：
    ./.venv/Scripts/python.exe scripts/share_download_smoke.py
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PY = ROOT / ".venv" / "Scripts" / "python.exe"
TMP = Path(tempfile.mkdtemp(prefix="cloudnetp-share-dl-"))
_DB = TMP / "smoke.db"
os.environ.update(
    DATABASE_URL=f"sqlite:///{_DB.as_posix()}",
    STORAGE_DIR=str(TMP / "storage"),
    DB_FALLBACK_ENABLED="0",
    DB_PROBE_INTERVAL="0",
    DB_MIRROR_INTERVAL="0",
)
sys.path.insert(0, str(ROOT))
urllib.request.install_opener(urllib.request.build_opener(urllib.request.ProxyHandler({})))

from sqlalchemy import select  # noqa: E402

from app import node_service as ns, storage  # noqa: E402
from app.config import settings  # noqa: E402
from app.db import SessionLocal, engine, ensure_schema  # noqa: E402
from app.models import (  # noqa: E402
    BlockedBlob,
    Node,
    QuickPickupItem,
    QuickTransfer,
    Share,
    User,
    utcnow,
)
from app.security import create_token, hash_password  # noqa: E402

PASS = FAIL = 0
BASE = ""
COOKIE = ""
FILE_ID = 0
FOLDER_ID = 0
EXTRA_ID = 0
TEXT_ID = 0
PAYLOAD = b"share-download-smoke-body-" * 64


def check(name: str, ok: bool, extra: object = "") -> None:
    global PASS, FAIL
    if ok:
        PASS += 1
        print(f"  OK   {name} {extra}")
    else:
        FAIL += 1
        print(f"  FAIL {name}  ({extra})")


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def wait_up(base: str, proc: subprocess.Popen, log_path: Path) -> bool:
    for _ in range(150):
        if proc.poll() is not None:
            return False
        try:
            with urllib.request.urlopen(f"{base}/api/version", timeout=2) as resp:
                if resp.status == 200:
                    return True
        except Exception:
            time.sleep(0.4)
    print(log_path.read_text(encoding="utf-8", errors="replace")[-2000:])
    return False


def http(
    path: str,
    *,
    method: str = "GET",
    body: dict | None = None,
    headers: dict[str, str] | None = None,
    cookie: str = "",
) -> tuple[int, dict[str, str], bytes, object]:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        BASE + path,
        method=method,
        data=data,
        headers={"Content-Type": "application/json", **(headers or {})},
    )
    if cookie:
        req.add_header("Cookie", cookie)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, dict(resp.headers), resp.read(), resp.headers
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers), exc.read(), exc.headers


def set_cookie_value(headers, name: str) -> str:
    for raw in headers.get_all("Set-Cookie") or []:
        first = raw.split(";", 1)[0]
        if "=" in first:
            key, value = first.split("=", 1)
            if key.strip() == name:
                return value
    return ""


def create_share(**extra) -> tuple[int, dict]:
    payload = {"expiresDays": 1, **extra}
    status, _headers, body, _raw = http(
        "/api/shares",
        method="POST",
        body=payload,
        headers={"Origin": BASE},
        cookie=COOKIE,
    )
    try:
        data = json.loads(body or b"{}")
    except ValueError:
        data = {}
    return status, data


def share_count(token: str) -> int | None:
    with SessionLocal() as db:
        row = db.scalars(select(Share).where(Share.token == token)).first()
        return int(row.download_count) if row else None


def download(token: str, *, range_header: str = "", cookie: str = ""):
    headers = {"Range": range_header} if range_header else {}
    if cookie:
        headers["Cookie"] = cookie
    return http(f"/api/public/shares/{token}/download", headers=headers)


def seed() -> None:
    global COOKIE, FILE_ID, FOLDER_ID, EXTRA_ID, TEXT_ID
    ensure_schema(engine)
    digest = hashlib.sha256(PAYLOAD).hexdigest()
    storage.ensure_blob_dirs(digest).write_bytes(PAYLOAD)
    extra = b"share-download-smoke-extra-" * 40
    extra_sha = hashlib.sha256(extra).hexdigest()
    storage.ensure_blob_dirs(extra_sha).write_bytes(extra)
    bad = b"blocked-content-" * 32
    bad_sha = hashlib.sha256(bad).hexdigest()
    storage.ensure_blob_dirs(bad_sha).write_bytes(bad)
    text_body = b"share text preview line\n" * 40
    text_sha = hashlib.sha256(text_body).hexdigest()
    storage.ensure_blob_dirs(text_sha).write_bytes(text_body)
    with SessionLocal() as db:
        user = User(
            username="dlsmoke",
            password_hash=hash_password("Smoke12345"),
            role=0,
            quota_bytes=64 * 1024**2,
            created_at=utcnow(),
        )
        db.add(user)
        db.commit()
        db.refresh(user)
        file_node = ns.create_file(
            db, user, None, "demo.bin", digest, len(PAYLOAD), "application/octet-stream"
        )
        extra_node = ns.create_file(
            db, user, None, "extra.bin", extra_sha, len(extra), "application/octet-stream"
        )
        text_node = ns.create_file(
            db, user, None, "note.txt", text_sha, len(text_body), "text/plain"
        )
        # 干净的文件夹（可以正常分享）与带黑名单文件的文件夹（分享要被拒）分开
        folder = ns.create_folder(db, user, None, "clean-folder")
        ns.create_file(db, user, folder.id, "inner.bin", digest, len(PAYLOAD), "application/octet-stream")
        bad_folder = ns.create_folder(db, user, None, "blocked-folder")
        ns.create_file(db, user, bad_folder.id, "bad.bin", bad_sha, len(bad), "application/octet-stream")
        db.add(BlockedBlob(sha256=bad_sha, reason="smoke", blocked_by=user.id))
        db.commit()
        FILE_ID, FOLDER_ID = file_node.id, folder.id
        EXTRA_ID = extra_node.id
        TEXT_ID = text_node.id
        COOKIE = f"{settings.COOKIE_NAME}={create_token(user.id, user.token_version)}"


def main() -> int:
    seed()
    port = free_port()
    global BASE
    BASE = f"http://127.0.0.1:{port}"
    env = os.environ.copy()
    env.update(
        PORT=str(port),
        ADMIN_PORT="0",
        HOST="127.0.0.1",
        RELOAD="false",
        SECRET_KEY=settings.SECRET_KEY,
    )
    log_path = TMP / "server.log"
    log = open(log_path, "w", encoding="utf-8", errors="replace")
    proc = subprocess.Popen([str(PY), "run.py"], cwd=str(ROOT), env=env, stdout=log, stderr=subprocess.STDOUT)
    try:
        if not wait_up(BASE, proc, log_path):
            print("服务没起来")
            return 1

        print("\n[A] 创建分享")
        status, data = create_share(nodeId=FILE_ID)
        token_a = (data.get("share") or {}).get("token", "")
        check("单文件分享创建成功", status == 200 and bool(token_a), f"{status} {str(data)[:80]}")
        status, data = create_share(nodeIds=[FOLDER_ID])
        check("文件夹分享创建成功", status == 200 and bool((data.get("share") or {}).get("token")), status)
        status, data = create_share(nodeIds=[FOLDER_ID, FILE_ID])
        check("合集分享创建成功", status == 200 and (data.get("share") or {}).get("itemCount") == 2, status)

        print("\n[B] 黑名单拦截")
        blocked_id = seed_blocked_file_id()
        status, data = create_share(nodeId=blocked_id)
        check("被拉黑文件创建分享被拒", status == 403, f"{status} {str(data)[:80]}")
        status, data = create_share(nodeId=FILE_ID)
        check("正常文件仍可分享", status == 200, status)

        print("\n[B2] 分享创建之后才被拉黑：整夹转存仍要拦")
        status, data = create_share(nodeIds=[FOLDER_ID])
        folder_token = (data.get("share") or {}).get("token", "")
        check("干净的文件夹可以先分享", status == 200 and bool(folder_token), status)
        seed_late_blocked()
        status, _h, body, _r = http(
            f"/api/public/shares/{folder_token}/save",
            method="POST",
            body={"parentId": None},
            headers={"Origin": BASE},
            cookie=COOKIE,
        )
        check("整夹转存撞到黑名单 403", status == 403, f"{status} {body[:80]}")

        print("\n[C] 限 1 次：普通 GET")
        status, data = create_share(nodeId=FILE_ID, maxDownloads=1)
        token = (data.get("share") or {}).get("token", "")
        code, _h, body, _r = download(token)
        check("第一次下载 200 且内容正确", code == 200 and body == PAYLOAD, code)
        code, _h, _b, _r = download(token)
        check("第二次下载 410", code == 410, code)

        print("\n[D] Range 不能绕过次数")
        status, data = create_share(nodeId=FILE_ID, maxDownloads=1)
        token = (data.get("share") or {}).get("token", "")
        code, _h, body, _r = download(token, range_header="bytes=0-")
        check("Range: bytes=0- 计一次（206）", code == 206 and body == PAYLOAD, code)
        check("计数到 1", share_count(token) == 1, share_count(token))
        code, _h, _b, _r = download(token, range_header="bytes=0-")
        check("再拿 Range: bytes=0- 被拒 410", code == 410, code)

        status, data = create_share(nodeId=FILE_ID, maxDownloads=1)
        token = (data.get("share") or {}).get("token", "")
        code, _h, body, _r = download(token, range_header="bytes=1-")
        check("Range: bytes=1- 计一次（206）", code == 206 and body == PAYLOAD[1:], code)
        code, _h, _b, _r = download(token, range_header="bytes=1-")
        check("再拿 Range: bytes=1- 被拒 410", code == 410, code)

        print("\n[E] 续传票据")
        status, data = create_share(nodeId=FILE_ID, maxDownloads=5)
        token = (data.get("share") or {}).get("token", "")
        # 用一个小分段开头：首段计次后剩下的字节才是这张票据的预算
        code, headers, body, raw = download(token, range_header="bytes=0-7")
        ticket_name = f"cn_dl_{token[:12]}"
        ticket = set_cookie_value(raw, ticket_name)
        check("第一段下发续传票据", code == 206 and body == PAYLOAD[:8] and bool(ticket), f"{code} {ticket[:16]}")
        code, _h, body, _r = download(token, range_header="bytes=8-", cookie=f"{ticket_name}={ticket}")
        check("带票据的中间段不计次", code == 206 and body == PAYLOAD[8:] and share_count(token) == 1, share_count(token))
        code, _h, _b, _r = download(token, range_header="bytes=8-")
        check("没票据的中间段照样计次", code == 206 and share_count(token) == 2, share_count(token))

        print("\n[E2] 票据不能重放整包（bytes=1- 无限下载）")
        status, data = create_share(nodeId=FILE_ID, maxDownloads=2)
        token = (data.get("share") or {}).get("token", "")
        code, headers, _body, raw = download(token, range_header="bytes=0-7")
        ticket_name = f"cn_dl_{token[:12]}"
        ticket = set_cookie_value(raw, ticket_name)
        # 重放整包：票据预算只剩 len-8，bytes=1- 要 len-1，扣不动 → 必须重新计次
        code, _h, body, _r = download(token, range_header="bytes=1-", cookie=f"{ticket_name}={ticket}")
        check("票据 + bytes=1- 计第二次", code == 206 and body == PAYLOAD[1:] and share_count(token) == 2, f"{code} {share_count(token)}")
        code, _h, _b, _r = download(token, range_header="bytes=1-", cookie=f"{ticket_name}={ticket}")
        check("额度用完后再重放整包 410", code == 410, code)

        status, data = create_share(nodeId=FILE_ID, maxDownloads=1)
        token = (data.get("share") or {}).get("token", "")
        code, headers, body, raw = download(token, range_header="bytes=0-7")
        ticket_name = f"cn_dl_{token[:12]}"
        ticket = set_cookie_value(raw, ticket_name)
        code, _h, _b, _r = download(token, range_header="bytes=8-", cookie=f"{ticket_name}={ticket}")
        check("次数用完后在途分段仍能下完", code == 206 and share_count(token) == 1, f"{code} {share_count(token)}")

        print("\n[F] 取件码计次")
        status, _h, body, _r = http(
            "/api/quick/terms", method="POST", body={"accepted": True}, headers={"Origin": BASE}, cookie=COOKIE
        )
        check("先同意快传规范", status == 200, status)
        code, _h, body, _r = http(
            "/api/quick/pickups",
            method="POST",
            body={"nodeIds": [FILE_ID], "days": 7, "maxUses": 1},
            headers={"Origin": BASE},
            cookie=COOKIE,
        )
        pickup = json.loads(body or b"{}").get("pickup") or {}
        pickup_code = pickup.get("code", "")
        check("生成取件码", code == 200 and bool(pickup_code), f"{code} {pickup_code}")

        def pickup_dl(*, range_header: str = "", cookie: str = ""):
            headers = {"Range": range_header} if range_header else {}
            return http(
                f"/api/public/quick/pickup/{pickup_code}/download?nodeId={FILE_ID}",
                headers=headers,
                cookie=cookie,
            )

        code, _h, body, _r = pickup_dl(range_header="bytes=0-")
        check("取件码 Range: bytes=0- 计一次", code == 206 and body == PAYLOAD, code)
        code, _h, _b, _r = pickup_dl()
        check("用完后再下 410", code == 410, code)

        code, _h, body, _r = http(
            "/api/quick/pickups",
            method="POST",
            body={"nodeIds": [FILE_ID], "days": 7, "maxUses": 1},
            headers={"Origin": BASE},
            cookie=COOKIE,
        )
        pickup_code = (json.loads(body or b"{}").get("pickup") or {}).get("code", "")
        code, _h, _b, _r = pickup_dl()
        check("新取件码第一次下载 200", code == 200, code)
        code, _h, _b, _r = pickup_dl(range_header="bytes=0-")
        check("第二次换 Range 也被拒 410", code == 410, code)

        print("\n[F3] 取件码票据不能重放整包")
        code, _h, body, _r = http(
            "/api/quick/pickups",
            method="POST",
            body={"nodeIds": [FILE_ID], "days": 7, "maxUses": 2},
            headers={"Origin": BASE},
            cookie=COOKIE,
        )
        pickup_code = (json.loads(body or b"{}").get("pickup") or {}).get("code", "")
        code, _h, body, raw = pickup_dl(range_header="bytes=0-7")
        ticket_name = f"cn_dl_pickup_{pickup_code}"
        ticket = set_cookie_value(raw, ticket_name)
        check("取件码首段下发票据", code == 206 and bool(ticket), f"{code} {ticket[:16]}")
        code, _h, body, _r = pickup_dl(range_header="bytes=1-", cookie=f"{ticket_name}={ticket}")
        check("取件码票据 + bytes=1- 计第二次", code == 206 and body == PAYLOAD[1:], f"{code} {pickup_code}")
        code, _h, _b, _r = pickup_dl(range_header="bytes=1-", cookie=f"{ticket_name}={ticket}")
        check("取件码额度用完后再重放 410", code == 410, code)

        print("\n[F2] 多文件取件码：转存要扣每个文件的次数")
        code, _h, body, _r = http(
            "/api/quick/pickups",
            method="POST",
            body={"nodeIds": [FILE_ID, EXTRA_ID], "days": 7, "maxUses": 1},
            headers={"Origin": BASE},
            cookie=COOKIE,
        )
        multi = json.loads(body or b"{}").get("pickup") or {}
        multi_code = multi.get("code", "")
        saved = 0
        if code == 200 and multi_code:
            code2, _h, body2, _r = http(
                f"/api/quick/pickups/code/{multi_code}/save",
                method="POST",
                body={"parentId": None},
                headers={"Origin": BASE},
                cookie=COOKIE,
            )
            saved = int(json.loads(body2 or b"{}").get("saved") or 0)
        check("两个文件都转存成功", code == 200 and saved == 2, f"{code} {saved}")
        with SessionLocal() as db:
            qt = db.scalars(
                select(QuickTransfer).where(QuickTransfer.code == multi_code)
            ).first()
            rows = (
                db.scalars(
                    select(QuickPickupItem).where(QuickPickupItem.quick_id == qt.id)
                ).all()
                if qt
                else []
            )
            uses = sorted(int(row.uses) for row in rows)
        check("每个文件的次数都扣了", uses == [1, 1], uses)
        code, _h, _b, _r = http(
            f"/api/quick/pickups/code/{multi_code}/save",
            method="POST",
            body={"parentId": None},
            headers={"Origin": BASE},
            cookie=COOKIE,
        )
        check("次数用完后不能再转存", code == 410, code)

        print("\n[F3] items 模式缺省值回落到顶层设置")
        code, _h, body, _r = http(
            "/api/quick/pickups",
            method="POST",
            body={"items": [{"nodeId": FILE_ID}], "days": 30, "maxUses": 3},
            headers={"Origin": BASE},
            cookie=COOKIE,
        )
        pickup = json.loads(body or b"{}").get("pickup") or {}
        with SessionLocal() as db:
            qt = db.scalars(
                select(QuickTransfer).where(QuickTransfer.code == pickup.get("code"))
            ).first()
            row = (
                db.scalars(
                    select(QuickPickupItem).where(QuickPickupItem.quick_id == qt.id)
                ).first()
                if qt
                else None
            )
            days_left = (qt.expires_at - utcnow()).days if qt and qt.expires_at else -1
            max_uses = int(row.max_uses) if row and row.max_uses is not None else None
        check("日期按顶层 30 天落库", code == 200 and days_left >= 29, f"{code} {days_left}")
        check("次数按顶层 3 落库", max_uses == 3, max_uses)

        print("\n[H] 在线预览 / 读文本也计次")
        status, data = create_share(nodeId=TEXT_ID, maxDownloads=1)
        token = (data.get("share") or {}).get("token", "")
        code, _h, body, _r = http(f"/api/public/shares/{token}/text")
        check("第一次读文本 200", code == 200 and b"share text preview" in body, code)
        check("读了就算一次", share_count(token) == 1, share_count(token))
        code, _h, _b, _r = http(f"/api/public/shares/{token}/text")
        check("第二次读文本被拒 410", code == 410, code)

        status, data = create_share(nodeId=TEXT_ID, maxDownloads=1)
        token = (data.get("share") or {}).get("token", "")
        code, _h, body, _r = http(f"/api/public/shares/{token}/preview")
        check("第一次预览 200", code == 200 and b"share text preview" in body, code)
        code, _h, _b, _r = http(f"/api/public/shares/{token}/preview")
        check("第二次预览被拒 410", code == 410, code)

        print("\n[I] 转存也消耗下载次数")
        status, data = create_share(nodeId=FILE_ID, maxDownloads=1)
        token = (data.get("share") or {}).get("token", "")
        code, _h, body, _r = http(
            f"/api/public/shares/{token}/save",
            method="POST",
            body={"nodeId": FILE_ID, "parentId": None},
            headers={"Origin": BASE},
            cookie=COOKIE,
        )
        check("第一次转存 200", code == 200, f"{code} {body[:80]}")
        check("转存计一次", share_count(token) == 1, share_count(token))
        code, _h, body, _r = http(
            f"/api/public/shares/{token}/save",
            method="POST",
            body={"nodeId": FILE_ID, "parentId": None},
            headers={"Origin": BASE},
            cookie=COOKIE,
        )
        check("次数用完后不能再转存 410", code == 410, f"{code} {body[:80]}")

        print("\n[G] 模块级函数不重名")
        dups = []
        for path in sorted((ROOT / "app").rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            seen: dict[str, int] = {}
            for node in tree.body:
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    seen[node.name] = seen.get(node.name, 0) + 1
            dups.extend(f"{path.name}:{name}" for name, count in seen.items() if count > 1)
        check("app/ 里没有重名的顶层定义", not dups, str(dups[:5]))
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        log.close()

    print(f"\n结果：{PASS} 通过，{FAIL} 失败")
    return 1 if FAIL else 0


def seed_late_blocked() -> None:
    """分享创建后再往文件夹里塞一个被拉黑文件，模拟「先分享、后被举报」。"""
    with SessionLocal() as db:
        user = db.scalars(select(User).where(User.username == "dlsmoke")).first()
        if user is None:
            return
        payload = b"late-blocked-content-" * 20
        digest = hashlib.sha256(payload).hexdigest()
        storage.ensure_blob_dirs(digest).write_bytes(payload)
        ns.create_file(db, user, FOLDER_ID, "late.bin", digest, len(payload), "application/octet-stream")
        db.add(BlockedBlob(sha256=digest, reason="late", blocked_by=user.id))
        db.commit()


def seed_blocked_file_id() -> int:
    """返回种子里那个被拉黑文件的节点 id（单独分享它应当 403）。"""
    with SessionLocal() as db:
        row = db.scalar(select(BlockedBlob).limit(1))
        user = db.scalars(select(User).where(User.username == "dlsmoke")).first()
        if row is None or user is None:
            return 0
        node = db.scalars(
            select(Node).where(Node.user_id == user.id, Node.blob_sha256 == row.sha256)
        ).first()
        return int(node.id) if node else 0


if __name__ == "__main__":
    sys.exit(main())