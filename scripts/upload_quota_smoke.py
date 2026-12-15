# -*- coding: utf-8 -*-
"""上传请求体上限 + 配额预占回归（0.6.64）。

覆盖审计 14 / 15：
  A. /api/uploads/init 这种 JSON 接口不能再靠「前缀是 /api/uploads/」绕过 32 MiB
     上限（未登录 33 MiB → 413，而不是完整读入后 401）
  B. 分片 PUT / 群文件 / 裸上传仍走各自的流式上限（不会被 JSON 上限误伤）
  C. 配额要把「还没完成的上传会话」算进来：1 MiB 配额不能同时 init 3 个 512 KiB
  D. 过配额导致的 413 会作废会话并清掉分片，不在盘上留半截文件
  E. _COLUMN_PATCHES 没有重复表名（重复键会让新补列静默失效）

    ./.venv/Scripts/python.exe scripts/upload_quota_smoke.py
"""

from __future__ import annotations

import ast
import concurrent.futures
import http.client
import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PY = ROOT / ".venv" / "Scripts" / "python.exe"
TMP = Path(tempfile.mkdtemp(prefix="cloudnetp-upload-quota-"))
DB_PATH = TMP / "test.db"
os.environ.update(
    DATABASE_URL=f"sqlite:///{DB_PATH.as_posix()}",
    STORAGE_DIR=str(TMP / "storage"),
    DB_FALLBACK_ENABLED="0",
    DB_PROBE_INTERVAL="0",
    DB_MIRROR_INTERVAL="0",
    SECRET_KEY="upload-quota-smoke-secret",
)
sys.path.insert(0, str(ROOT))
urllib.request.install_opener(urllib.request.build_opener(urllib.request.ProxyHandler({})))

from app import storage  # noqa: E402
from app.config import settings  # noqa: E402
from app.db import SessionLocal, engine, ensure_schema  # noqa: E402
from app.models import UploadSession, User, utcnow  # noqa: E402
from app.security import create_token, hash_password  # noqa: E402

PASS = FAIL = 0
BASE = ""
COOKIE = ""
UID = 0
KB = 1024


def check(label: str, ok: bool, extra: object = "") -> None:
    global PASS, FAIL
    if ok:
        PASS += 1
        print(f"  OK   {label} {extra}")
    else:
        FAIL += 1
        print(f"  FAIL {label}  ({extra})")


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
    print(log_path.read_text(encoding="utf-8", errors="replace")[-2500:])
    return False


def call(
    path: str,
    *,
    method: str = "GET",
    body: bytes | None = None,
    json_body: dict | None = None,
    cookie: str | None = None,
    headers: dict[str, str] | None = None,
):
    if cookie is None:
        cookie = COOKIE
    if json_body is not None:
        body = json.dumps(json_body).encode()
    req = urllib.request.Request(BASE + path, method=method, data=body)
    if json_body is not None:
        req.add_header("Content-Type", "application/json")
    else:
        req.add_header("Content-Type", "application/octet-stream")
    for key, value in (headers or {}).items():
        req.add_header(key, value)
    if cookie:
        req.add_header("Cookie", cookie)
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def declared_only(path: str, declared: int, content_type: str = "application/json"):
    """只发请求头不发 body：服务端应凭 Content-Length 立刻 413（真实客户端会 early-close）。"""
    conn = http.client.HTTPConnection("127.0.0.1", int(BASE.rsplit(":", 1)[1]), timeout=15)
    try:
        conn.putrequest("POST", path)
        conn.putheader("Content-Type", content_type)
        conn.putheader("Content-Length", str(declared))
        conn.endheaders()
        resp = conn.getresponse()
        return resp.status, resp.read()
    finally:
        conn.close()


def init(name: str, size: int, chunk: int = 512 * KB):
    status, body = call(
        "/api/uploads/init",
        method="POST",
        json_body={
            "name": name,
            "size": size,
            "parentId": None,
            "sha256": None,
            "mime": "application/octet-stream",
            "chunkSize": chunk,
            "quick": False,
        },
    )
    try:
        data = json.loads(body or b"{}")
    except json.JSONDecodeError:
        data = {}
    return status, data


def main() -> int:
    global BASE, COOKIE, UID
    ensure_schema(engine)
    with SessionLocal() as db:
        user = User(
            username="quota-smoke",
            password_hash=hash_password("Passw0rd!2024"),
            quota_bytes=1024 * KB,
            created_at=utcnow(),
        )
        db.add(user)
        db.commit()
        db.refresh(user)
        UID = user.id
        COOKIE = f"{settings.COOKIE_NAME}={create_token(user.id, user.token_version)}"

    print("[0] 路由匹配（14）")
    from app.main import _skip_body_limit

    for method, path, want in [
        ("POST", "/api/uploads/init", False),
        ("PUT", "/api/uploads/abc123/0", True),
        ("PUT", "/api/nodes/upload", True),
        ("POST", "/api/nodes/upload", False),
        ("PUT", "/api/conversations/5/files", True),
        ("PUT", "/api/public/quick/drop/tok/sid/0", True),
        ("POST", "/api/ban/appeal/attachment", True),
        ("POST", "/api/auth/login", False),
        ("POST", "/dav/whatever", True),
    ]:
        got = _skip_body_limit(method, path)
        check(f"{method} {path} → {'放行' if want else '限 32MiB'}", got is want, got)

    # 补列字典不能有重复表名：Python 字典重复键会静默覆盖，新补列会整段失效
    tree = ast.parse((ROOT / "app" / "db.py").read_text(encoding="utf-8"))
    dup_keys: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign):
            continue
        names = [t.id for t in node.targets if isinstance(t, ast.Name)]
        if "_COLUMN_PATCHES" not in names or not isinstance(node.value, ast.Dict):
            continue
        keys = [k.value for k in node.value.keys if isinstance(k, ast.Constant)]
        dup_keys = [k for k in set(keys) if keys.count(k) > 1]
    with SessionLocal() as db:
        from app.db import _COLUMN_PATCHES

        cols = _COLUMN_PATCHES.get("users") or {}
        check("补列字典无重复表名", not dup_keys, dup_keys)
        for name in ("avatar_banned", "name_banned", "ban_avatar_saved", "ban_name_saved"):
            check(f"users.{name} 在补列清单里", name in cols, name)

    port = free_port()
    BASE = f"http://127.0.0.1:{port}"
    env = {
        **os.environ,
        "PORT": str(port),
        "HOST": "127.0.0.1",
        "RELOAD": "false",
        "DB_FALLBACK_ENABLED": "0",
        "DB_PROBE_INTERVAL": "0",
        "DB_MIRROR_INTERVAL": "0",
    }
    log_path = TMP / "server.log"
    log_file = open(log_path, "w", encoding="utf-8", errors="replace")
    proc = subprocess.Popen(
        [str(PY), "run.py"], cwd=str(ROOT), env=env, stdout=log_file, stderr=subprocess.STDOUT
    )
    try:
        if not wait_up(BASE, proc, log_path):
            print(log_path.read_text(encoding="utf-8", errors="replace")[-2500:])
            return 1
        check("测试实例已启动", True, BASE)

        print("\n[A] JSON 接口超限（14）")
        # 只发头、不真发 33 MiB：服务端必须在读 body 之前就拒绝
        code, _ = declared_only("/api/uploads/init", 33 * 1024 * 1024)
        check("未登录 33MiB 打 /uploads/init 被 413", code == 413, code)
        code, _ = declared_only("/api/auth/login", 33 * 1024 * 1024)
        check("33MiB 打 /auth/login 被 413", code == 413, code)

        print("\n[B] 分片上传仍可用")
        code, data = init("small.bin", 512 * KB)
        sid = str(data.get("sessionId") or "")
        check("正常 init 200", code == 200 and bool(sid), f"{code} {data.get('detail', '')}")
        if sid:
            code, _ = call(f"/api/uploads/{sid}/0", method="PUT", body=b"a" * (512 * KB))
            check("512KiB 分片 PUT 200", code == 200, code)
            code, _ = call(f"/api/uploads/{sid}", method="DELETE")
            check("取消会话 200", code == 200, code)

        print("\n[C] 配额预占（15）")
        sids: dict[str, str] = {}
        for name in ("a.bin", "b.bin", "c.bin"):
            code, data = init(name, 512 * KB)
            sids[name] = str(data.get("sessionId") or "")
            check(f"init {name} → {code}", code == (200 if name != "c.bin" else 413), f"{code} {data.get('detail', '')}")
        with SessionLocal() as db:
            rows = db.query(UploadSession).filter(UploadSession.status == "uploading").all()
            check("只建了两个会话", len(rows) == 2, len(rows))
        check(
            "两个会话的分片目录都在盘上",
            all(storage.session_dir(sid).is_dir() for sid in sids.values() if sid),
            list(sids.values()),
        )

        print("\n[D] 过配额 413 会清分片（15）")
        a_sid = sids["a.bin"]
        code, _ = call(f"/api/uploads/{a_sid}/0", method="PUT", body=b"a" * (512 * KB))
        check("A 分片落盘", code == 200, code)
        # 管理员把配额调小，模拟「传到一半空间不够了」
        con = sqlite3.connect(DB_PATH)
        con.execute("UPDATE users SET quota_bytes=? WHERE id=?", (256 * KB, UID))
        con.commit()
        con.close()
        code, body = call(f"/api/uploads/{a_sid}/complete", method="POST", body=b"")
        check("complete 因配额 413", code == 413, f"{code} {body[:80]}")
        check("A 的分片目录已删除", not storage.session_dir(a_sid).is_dir(), a_sid)
        with SessionLocal() as db:
            row = db.get(UploadSession, a_sid)
            check("A 会话标记 aborted", row is not None and row.status == "aborted", row.status if row else None)
        # 剩下的会话收尾，别让后台 GC 干扰
        b_sid = sids.get("b.bin")
        if b_sid:
            call(f"/api/uploads/{b_sid}", method="DELETE")

        print("\n[E] 直传并发配额预留（06）")
        con = sqlite3.connect(DB_PATH)
        con.execute("UPDATE users SET quota_bytes=?, used_bytes=0 WHERE id=?", (4096, UID))
        con.commit()
        con.close()
        with SessionLocal() as db:
            db.query(UploadSession).filter(UploadSession.user_id == UID).update(
                {"status": "aborted"}
            )
            db.commit()

        def direct(i: int):
            return call(
                f"/api/nodes/upload?name=race{i}.bin",
                method="PUT",
                body=b"x" * 4000,
            )

        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(direct, range(8)))
        successes = sum(1 for code, _body in results if code == 201)
        check("8 个并发 4000B 只成功 1 个", successes == 1, [c for c, _ in results])
        with SessionLocal() as db:
            used = int(db.get(User, UID).used_bytes or 0)
        check("最终用量不超过 4096", 0 < used <= 4096, used)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        log_file.close()

    print(f"\n===== {PASS} 通过 / {FAIL} 失败 =====")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())