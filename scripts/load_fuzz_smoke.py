# -*- coding: utf-8 -*-
"""接口稳定性 / 畸形输入 / 轻量压力冒烟（隔离临时实例，不碰真实库）。

并发向公开/受保护接口发正常与畸形请求，验证：
  - 任何请求都不会返回 5xx（参数错误 4xx / 未登录 401 / 不存在 404 都算正常）
  - 高并发下服务仍能在超时内响应（记录 p95 与总耗时）
  - 压测后实例仍存活且 /api/version 正常

    ./.venv/Scripts/python.exe scripts/load_fuzz_smoke.py [--requests 300] [--workers 16]
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

RUNNER = r"""
import sys
sys.path.insert(0, sys.argv[1])
import uvicorn
import app.main as m
uvicorn.run(m.app, host="127.0.0.1", port=int(sys.argv[2]), log_level="warning")
"""


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def wait_up(base: str, proc: subprocess.Popen) -> bool:
    for _ in range(120):
        if proc.poll() is not None:
            return False
        try:
            with OPENER.open(base + "/api/version", timeout=2) as resp:
                if resp.status == 200:
                    return True
        except Exception:
            time.sleep(0.25)
    return False


def request(base: str, method: str, path: str, body: bytes | None = None, headers: dict | None = None):
    req = urllib.request.Request(base + path, data=body, method=method)
    for key, value in (headers or {}).items():
        req.add_header(key, value)
    try:
        with OPENER.open(req, timeout=15) as resp:
            resp.read()
            return int(resp.status)
    except urllib.error.HTTPError as exc:
        try:
            exc.read()
        except Exception:
            pass
        return int(exc.code)
    except Exception:
        return 0


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--requests", type=int, default=300)
    parser.add_argument("--workers", type=int, default=16)
    args = parser.parse_args()

    tmp = Path(tempfile.mkdtemp(prefix="cloudnetp-loadfuzz-"))
    port = free_port()
    base = f"http://127.0.0.1:{port}"
    env = dict(os.environ)
    env.update(
        DATABASE_URL=f"sqlite:///{(tmp / 'load.db').as_posix()}",
        STORAGE_DIR=str(tmp / "storage"),
        DB_FALLBACK_ENABLED="0",
        DB_PROBE_INTERVAL="0",
        DB_MIRROR_INTERVAL="0",
        SECRET_KEY="load-fuzz-smoke-secret",
        SHARED_STATE_BACKEND="db",
        PYTHONUTF8="1",
    )
    log_path = tmp / "server.log"
    log_fh = log_path.open("w", encoding="utf-8")
    proc = subprocess.Popen(
        [sys.executable, "-c", RUNNER, str(ROOT), str(port)],
        cwd=str(ROOT),
        env=env,
        stdout=log_fh,
        stderr=subprocess.STDOUT,
    )
    try:
        if not wait_up(base, proc):
            print("FAIL: 隔离测试实例启动失败")
            print(log_path.read_text(encoding="utf-8", errors="replace")[-1200:])
            return 1

        # 固定混合用例：正常读、参数畸形、未登录写、坏 JSON、越界路径、编码异常
        cases = [
            ("GET", "/api/version", None, None),
            ("GET", "/api/meta", None, None),
            ("GET", "/api/nodes?parentId=abc", None, None),
            ("GET", "/api/nodes?parentId=99999999999999999999", None, None),
            ("GET", "/api/nodes/%7E%00", None, None),
            ("GET", "/api/search?q=" + urllib.parse.quote("%00%ff" * 8), None, None),
            ("GET", "/api/public/shares/" + "x" * 80, None, None),
            ("GET", "/dav/", None, None),
            ("GET", "/%2e%2e/%2e%2e/etc/passwd", None, None),
            ("POST", "/api/auth/login", b"{bad json", {"Content-Type": "application/json"}),
            ("POST", "/api/auth/login", json.dumps({"username": "", "password": ""}).encode(), {"Content-Type": "application/json"}),
            ("POST", "/api/auth/forgot/link", json.dumps({"account": "x", "email": "y"}).encode(), {"Content-Type": "application/json"}),
            ("POST", "/api/chat/messages/forward", json.dumps({"messageIds": [1], "conversationIds": [1]}).encode(), {"Content-Type": "application/json"}),
        ]

        codes: dict[int, int] = {}
        latencies: list[float] = []
        failures: list[str] = []
        lock = __import__("threading").Lock()

        def one(index: int):
            method, path, body, headers = cases[index % len(cases)]
            started = time.perf_counter()
            code = request(base, method, path, body, headers)
            elapsed = time.perf_counter() - started
            with lock:
                codes[code] = codes.get(code, 0) + 1
                latencies.append(elapsed)
                if code == 0 or code >= 500:
                    failures.append(f"{method} {path} -> {code}")

        started_all = time.perf_counter()
        with ThreadPoolExecutor(max_workers=max(1, min(64, args.workers))) as pool:
            list(pool.map(one, range(max(1, args.requests))))
        total = time.perf_counter() - started_all
        latencies.sort()
        p95 = latencies[int(len(latencies) * 0.95) - 1] if latencies else 0.0
        after = request(base, "GET", "/api/version")
        ok = not failures and after == 200
        print(f"请求 {len(latencies)} 次，并发 {args.workers}，总耗时 {total:.2f}s，p95 {p95 * 1000:.1f}ms")
        print(f"状态分布：{dict(sorted(codes.items()))}")
        print(f"压测后存活：/api/version -> {after}")
        if failures:
            print(f"FAIL: 共有 {len(failures)} 个 5xx/连接失败，示例：{failures[:5]}")
        print("结果：通过" if ok else "结果：失败")
        return 0 if ok else 1
    finally:
        try:
            proc.terminate()
            proc.wait(timeout=8)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        log_fh.close()
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
