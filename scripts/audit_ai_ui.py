# -*- coding: utf-8 -*-
"""审核分组 + AI 审核 UI 回归（单端口 + 假 OpenAI）。

  1. 旧深链 #/admin/reports 落到「审核 → 举报审核」
  2. 四个子页签；AI 页配置卡保存、密钥掩码、测试连接
  3. 待审核队列跑 AI、显示建议、一键采纳并处置
  4. 自动处置开关保存后回显

    ./.venv/Scripts/python.exe scripts/audit_ai_ui.py
"""

from __future__ import annotations

import json
import os
import queue
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PY = ROOT / ".venv" / "Scripts" / "python.exe"
CHROME = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
OUT = Path(tempfile.gettempdir()) / "cloudnetp_shots"
OUT.mkdir(exist_ok=True)
urllib.request.install_opener(urllib.request.build_opener(urllib.request.ProxyHandler({})))

PASS = FAIL = 0


def check(label: str, ok: bool, extra: str = "") -> None:
    global PASS, FAIL
    if ok:
        PASS += 1
        print(f"  OK   {label} {extra}")
    else:
        FAIL += 1
        print(f"  FAIL {label} {extra}")


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    replies: queue.Queue = queue.Queue()

    def log_message(self, *args):
        return

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(length)
        content = Handler.replies.get(timeout=10)
        obj = {"choices": [{"message": {"content": content}}]}
        data = json.dumps(obj).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def wait_up(base: str, proc: subprocess.Popen, log_path: Path) -> bool:
    for _ in range(120):
        if proc.poll() is not None:
            return False
        try:
            with urllib.request.urlopen(f"{base}/api/version", timeout=2) as resp:
                if resp.status == 200:
                    return True
        except Exception:
            time.sleep(0.5)
    print(log_path.read_text(encoding="utf-8", errors="replace")[-2000:])
    return False


def main() -> int:
    fake = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=fake.serve_forever, daemon=True).start()
    fake_base = f"http://127.0.0.1:{fake.server_port}/v1"

    tmp = Path(tempfile.mkdtemp(prefix="cloudnetp-audit-ui-")).resolve()
    db_path = tmp / "ui.db"
    shutil.copy(ROOT / "dev.db", db_path)
    os.environ["DATABASE_URL"] = f"sqlite:///{db_path.as_posix()}"
    os.environ["STORAGE_DIR"] = str(tmp / "storage")
    os.environ["DB_FALLBACK_ENABLED"] = "0"
    os.environ["DB_PROBE_INTERVAL"] = "0"
    os.environ["DB_MIRROR_INTERVAL"] = "0"

    sys.path.insert(0, str(ROOT))
    from app.config import settings
    from app.db import SessionLocal, engine, ensure_schema
    from app.models import ShareReport, User, utcnow
    from app.security import create_token, hash_password

    ensure_schema(engine)
    with SessionLocal() as s:
        admin = User(
            username="auditboss",
            password_hash=hash_password("Passw0rd!2024"),
            role=1,
            is_super=True,
            created_at=utcnow(),
        )
        s.add(admin)
        s.commit()
        admin_id, admin_ver = admin.id, admin.token_version
        report = ShareReport(
            share_id=0,
            token="r" * 20,
            first_name="广告样本.txt",
            size=12,
            reason="垃圾广告",
            status="pending",
            created_at=utcnow(),
        )
        s.add(report)
        s.commit()
        report_id = report.id
    token = create_token(admin_id, admin_ver)

    port = free_port()
    base = f"http://127.0.0.1:{port}"
    env = os.environ.copy()
    env.update(
        {
            "PORT": str(port),
            "ADMIN_PORT": "0",
            "HOST": "127.0.0.1",
            "RELOAD": "false",
            "DB_FALLBACK_ENABLED": "0",
            "DB_PROBE_INTERVAL": "0",
            "DB_MIRROR_INTERVAL": "0",
            "SECRET_KEY": settings.SECRET_KEY,
        }
    )
    log_path = tmp / "server.log"
    log_file = open(log_path, "w", encoding="utf-8", errors="replace")
    proc = subprocess.Popen(
        [str(PY), "run.py"], cwd=str(ROOT), env=env, stdout=log_file, stderr=subprocess.STDOUT
    )

    try:
        if not wait_up(base, proc, log_path):
            print(log_path.read_text(encoding="utf-8", errors="replace")[-2500:])
            return 1
        check("隔离实例已启动", True, base)

        from playwright.sync_api import sync_playwright

        errors: list[str] = []
        with sync_playwright() as p:
            try:
                browser = p.chromium.launch(channel="chrome", headless=True)
            except Exception:
                browser = p.chromium.launch(executable_path=CHROME, headless=True)
            ctx = browser.new_context(viewport={"width": 1440, "height": 1000})
            ctx.add_cookies([{"name": settings.COOKIE_NAME, "value": token, "url": base}])
            page = ctx.new_page()
            page.add_init_script(
                "document.addEventListener('DOMContentLoaded', () => {"
                "  const s = document.createElement('style');"
                "  s.textContent = '#mascot{display:none!important}';"
                "  document.head.appendChild(s);"
                "});"
            )
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            page.on("console", lambda msg: errors.append(msg.text) if msg.type == "error" else None)

            print("\n[A] 旧深链 → 审核/举报审核")
            page.goto(f"{base}/#/admin/reports", wait_until="domcontentloaded")
            page.wait_for_selector('.admin-subtab[data-audit-section="reports"]', timeout=25000)
            check(
                "旧深链落在举报审核",
                page.locator('[data-audit-section="reports"]').evaluate(
                    "el => el.classList.contains('is-active')"
                ),
            )
            check("四个审核子页签", page.locator("[data-audit-section]").count() == 4)

            print("\n[B] AI 配置卡")
            page.click('.admin-subtab[data-audit-section="ai"]')
            page.wait_for_selector("[data-ai-audit-card]", timeout=20000)
            page.fill('[data-ai-audit="baseUrl"]', fake_base)
            page.fill('[data-ai-audit="key"]', "sk-ui-123456")
            page.fill('[data-ai-audit="model"]', "ui-model")
            page.select_option('[data-ai-audit="protocol"]', "openai")
            page.fill('[data-ai-audit="autoIntervalValue"]', "30")
            page.select_option('[data-ai-audit="autoIntervalUnit"]', "seconds")
            page.evaluate(
                """() => {
                    const box = document.querySelector('[data-ai-audit-flag="enabled"]');
                    box.checked = true;
                    box.dispatchEvent(new Event('change', { bubbles: true }));
                }"""
            )
            page.click('[data-ai-audit-act="save"]')
            page.wait_for_timeout(1500)
            placeholder = page.get_attribute('[data-ai-audit="key"]', "placeholder") or ""
            check("保存后密钥只回掩码", "3456" in placeholder and "sk-ui" not in placeholder, placeholder)
            check("地址回显", page.input_value('[data-ai-audit="baseUrl"]') == fake_base)
            cfg_now = page.evaluate(
                "async () => (await (await fetch('/api/admin/ai-audit/config', { credentials: 'include' })).json()).config"
            )
            check("间隔按秒回显", cfg_now.get("autoIntervalSeconds") == 30, str(cfg_now.get("autoIntervalSeconds")))

            print("\n[C] 测试连接")
            Handler.replies.put("ok")
            page.click('[data-ai-audit-act="test"]')
            page.wait_for_timeout(1500)
            status = (page.text_content("[data-ai-audit-status]") or "").strip()
            check("测试连接成功", "连接正常" in status, status)

            print("\n[C2] 一键 AI 审核")
            Handler.replies.put(
                json.dumps(
                    {
                        "verdict": "approve",
                        "confidence": 91,
                        "reason": "批量判定：明显广告",
                        "user_reply": "给用户的批量回复",
                    },
                    ensure_ascii=False,
                )
            )
            page.click('[data-ai-audit-act="batch"]')
            page.wait_for_selector(".ai-audit-row [data-ai-apply]", timeout=30000)
            row_text = page.text_content(".ai-audit-row") or ""
            check("一键审核出建议", "建议通过" in row_text, row_text[:80])
            check("行内显示给用户的回复", "给用户的批量回复" in row_text, row_text[:120])

            print("\n[D] 队列跑 AI + 一键采纳")
            page.wait_for_selector(".ai-audit-row", timeout=20000)
            Handler.replies.put(
                json.dumps(
                    {
                        "verdict": "approve",
                        "confidence": 93,
                        "reason": "明显广告",
                        "user_reply": "举报已处理",
                    },
                    ensure_ascii=False,
                )
            )
            page.click(".ai-audit-row [data-ai-run]")
            page.wait_for_selector(".ai-audit-row [data-ai-apply]", timeout=20000)
            check("出现建议通过", "建议通过" in (page.text_content(".ai-audit-row") or ""))
            page.click(".ai-audit-row [data-ai-apply]")
            page.wait_for_selector(".dialog", timeout=10000)
            page.click('[data-act="ok"]')
            page.wait_for_timeout(1200)
            check("处置后行从待审核消失", page.locator(".ai-audit-row").count() == 0)
            count_text = (
                page.text_content("[data-ai-audit-queue] .settings-card__head .admin-badge")
                or ""
            ).strip()
            check("处置后待审计数立即刷新", count_text == "0", count_text)
            with SessionLocal() as s:
                row = s.get(ShareReport, report_id)
                check("举报已通过", row is not None and row.status == "approved", str(getattr(row, "status", "")))

            print("\n[E] 自动处置开关")
            page.evaluate(
                """() => {
                    const box = document.querySelector('[data-ai-audit-flag="autoEnabled"]');
                    box.checked = true;
                    box.dispatchEvent(new Event('change', { bubbles: true }));
                }"""
            )
            page.fill('[data-ai-audit="autoMinConfidence"]', "90")
            page.click('[data-ai-audit-act="save"]')
            page.wait_for_timeout(1500)
            check(
                "自动处置开启回显",
                "自动处置已开启" in (page.text_content("[data-ai-audit-card]") or ""),
            )
            page.screenshot(path=str(OUT / "audit_ai.png"))
            ctx.close()
            browser.close()

        print("\n[F] 控制台")
        check("没有 JS 报错", not errors, str(errors[:3]))

    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        log_file.close()
        fake.shutdown()
        shutil.rmtree(tmp, ignore_errors=True)

    print(f"\n===== {PASS} 通过 / {FAIL} 失败 =====")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
