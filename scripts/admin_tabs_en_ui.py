# -*- coding: utf-8 -*-
"""英文界面下管理后台分类栏（左侧竖排）的排版回归。

用法：python scripts/admin_tabs_en_ui.py <port>
      （需要一个已启动的实例；脚本自己从当前库签管理员会话）
"""
import base64
import json
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

import websocket  # type: ignore

sys.path.insert(0, r"D:/User Files/Study Files/Python/CloudNETP")
urllib.request.install_opener(urllib.request.build_opener(urllib.request.ProxyHandler({})))
from app.config import settings  # noqa: E402
from app.db import SessionLocal  # noqa: E402
from app.models import User  # noqa: E402
from app.security import create_token  # noqa: E402

PORT = sys.argv[1] if len(sys.argv) > 1 else "8161"
BASE = f"http://127.0.0.1:{PORT}"
CHROME = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
OUT = Path(tempfile.gettempdir()) / "cloudnetp_shots"

with SessionLocal() as db:
    admin = db.query(User).filter(User.role == 1).order_by(User.id.asc()).first()
    admin_token = create_token(admin.id, admin.token_version)

passed = failed = 0


def check(name, cond, extra=""):
    global passed, failed
    mark = "PASS" if cond else "FAIL"
    if cond:
        passed += 1
    else:
        failed += 1
    print(f"[{mark}] {name}  {extra}")


def launch_cdp(port, token, width=1280, height=900, mobile=False):
    profile = Path(tempfile.mkdtemp(prefix=f"cdp_en_{port}_"))
    proc = subprocess.Popen(
        [CHROME, "--headless=new", f"--remote-debugging-port={port}",
         f"--user-data-dir={profile}", "--no-first-run", "--hide-scrollbars",
         f"--window-size={width},{height}", "about:blank"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    target = None
    for _ in range(60):
        try:
            pages = [t for t in json.load(urllib.request.urlopen(
                f"http://127.0.0.1:{port}/json/list", timeout=2)) if t.get("type") == "page"]
            if pages:
                target = pages[0]
                break
        except Exception:
            time.sleep(0.4)
    ws = websocket.create_connection(target["webSocketDebuggerUrl"], timeout=90, suppress_origin=True)
    mid = 0

    def send(method, **params):
        nonlocal mid
        mid += 1
        ws.send(json.dumps({"id": mid, "method": method, "params": params}))
        while True:
            msg = json.loads(ws.recv())
            if msg.get("id") == mid:
                if "error" in msg:
                    raise RuntimeError(f"{method}: {msg['error']}")
                return msg.get("result", {})

    def js(expr):
        r = send("Runtime.evaluate", expression=expr, returnByValue=True,
                 awaitPromise=True, userGesture=True)
        return r["result"].get("value")

    def shot(name):
        r = send("Page.captureScreenshot", format="png")
        (OUT / name).write_bytes(base64.b64decode(r["data"]))

    send("Page.enable")
    send("Runtime.enable")
    if token:
        send("Network.setCookie", name=settings.COOKIE_NAME, value=token,
             domain="127.0.0.1", path="/", httpOnly=True)
    send("Emulation.setDeviceMetricsOverride", width=width, height=height,
         deviceScaleFactor=2 if mobile else 1, mobile=mobile)
    return proc, ws, send, js, shot


STATE = """(() => {
  const side = document.querySelector('.admin-side');
  const nav = document.querySelector('.admin-nav');
  if (!side || !nav) return null;
  const sr = side.getBoundingClientRect();
  const btns = [...nav.querySelectorAll('.admin-nav__btn')].map(b => {
    const r = b.getBoundingClientRect();
    return {
      id: b.dataset.tab,
      w: Math.round(r.width), h: Math.round(r.height),
      x: Math.round(r.x), y: Math.round(r.y),
      right: Math.round(r.right), bottom: Math.round(r.bottom),
      clipped: b.scrollWidth > b.clientWidth + 1,
    };
  });
  const active = nav.querySelector('.admin-nav__btn.is-active');
  const ar = active ? active.getBoundingClientRect() : null;
  return {
    sideW: Math.round(sr.width),
    sideLeft: Math.round(sr.left),
    sideRight: Math.round(sr.right),
    horizontal: btns.length > 1 && Math.abs(btns[0].y - btns[1].y) <= 2,
    scrollX: side.scrollWidth > side.clientWidth + 1,
    scrollY: side.scrollHeight > side.clientHeight + 1,
    inner: innerWidth,
    bodyScrollW: document.body.scrollWidth,
    overflow: document.body.scrollWidth - innerWidth,
    btns,
    clipped: btns.filter(b => b.clipped).map(b => b.id),
    active: active ? { id: active.dataset.tab, left: Math.round(ar.left), right: Math.round(ar.right) } : null,
    lang: localStorage.getItem('cloudnetp.lang'),
  };
})()"""


def cards_inside(st):
    return [b["id"] for b in st["btns"] if b["x"] < st["sideLeft"] - 1 or b["right"] > st["sideRight"] + 1]


try:
    proc, ws, send, js, shot = launch_cdp(9481, admin_token)
    # 切到英文再进后台
    send("Page.navigate", url=f"{BASE}/#/settings")
    for _ in range(50):
        if js("!!document.querySelector('.settings')"):
            break
        time.sleep(0.3)
    time.sleep(1.0)
    ok = js("""(() => {
      const sel = document.querySelector('[data-lang-select]') || document.querySelector('select[data-lang]');
      if (sel) { sel.value = 'en-US'; sel.dispatchEvent(new Event('change', {bubbles:true})); return 'select'; }
      const btn = [...document.querySelectorAll('button')].find(b => b.textContent.trim().includes('English'));
      if (btn) { btn.click(); return 'btn'; }
      localStorage.setItem('cloudnetp.lang', 'en-US'); location.reload(); return 'local';
    })()""")
    print("switch ->", ok)
    time.sleep(1.5)
    print("lang:", js("localStorage.getItem('cloudnetp.lang')"))

    # 桌面端：左侧竖排
    send("Page.navigate", url=f"{BASE}/#/admin")
    for _ in range(50):
        if js("!!document.querySelector('.admin-nav')"):
            break
        time.sleep(0.3)
    time.sleep(1.0)
    st = js(STATE)
    print("DESKTOP", json.dumps(st, ensure_ascii=False)[:500])
    check("英文已生效", st and st["lang"] == "en-US", st and st["lang"])
    check("桌面分类栏无页面级横向溢出", st["overflow"] <= 0, f"overflow={st['overflow']}")
    check("桌面为竖排", st["horizontal"] is False, str(st["horizontal"]))
    check("英文标签未被裁切", st["clipped"] == [], str(st["clipped"]))
    check("分类项都在侧栏内", cards_inside(st) == [], str(cards_inside(st)))
    check("有选中项", bool(st["active"]), str(st["active"]))
    shot("en_tabs_desktop.png")

    # 逐个分类点击：选中态跟随、侧栏宽度不抖
    follow = js("""(async () => {
      const side = document.querySelector('.admin-side');
      const btns = [...document.querySelectorAll('.admin-nav__btn')];
      const bad = [];
      const baseW = side.getBoundingClientRect().width;
      for (const b of btns) {
        b.click();
        await new Promise(r => setTimeout(r, 300));
        const active = document.querySelector('.admin-nav__btn.is-active');
        if (!active || active.dataset.tab !== b.dataset.tab) bad.push(b.dataset.tab);
        if (Math.abs(side.getBoundingClientRect().width - baseW) > 2) bad.push('width:' + b.dataset.tab);
      }
      return bad;
    })()""")
    check("选中态逐项跟随且侧栏不抖", follow == [], follow)

    # 平板 / 手机 / 窄屏：≤860 变成横向滚动条
    for w, h, name in ((1024, 800, "tablet"), (390, 844, "mobile"), (360, 780, "narrow")):
        send("Emulation.setDeviceMetricsOverride", width=w, height=h,
             deviceScaleFactor=2, mobile=w <= 600)
        send("Page.navigate", url=f"{BASE}/#/admin")
        time.sleep(1.6)
        st = js(STATE)
        print(name.upper(), json.dumps(st, ensure_ascii=False)[:400])
        check(f"{name} 无页面级溢出", st["overflow"] <= 0, f"overflow={st['overflow']}")
        check(f"{name} 标签未被裁切", st["clipped"] == [], str(st["clipped"]))
        if w <= 860:
            check(f"{name} 分类栏为横排", st["horizontal"] is True, str(st["horizontal"]))
            check(f"{name} 分类栏可横向滚动", st["scrollX"] is True, str(st["scrollX"]))
        else:
            check(f"{name} 分类栏为竖排", st["horizontal"] is False, str(st["horizontal"]))
        shot(f"en_tabs_{name}.png")

    # 切回中文确认桌面端没有回归
    send("Emulation.setDeviceMetricsOverride", width=1280, height=900, deviceScaleFactor=1, mobile=False)
    js("""(async () => {
      await fetch('/api/me/settings', { method: 'PATCH', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ language: 'zh-CN' }) });
      localStorage.setItem('cloudnetp.lang', 'zh-CN');
      location.reload();
      return true;
    })()""")
    time.sleep(1.5)
    send("Page.navigate", url=f"{BASE}/#/admin")
    for _ in range(50):
        if js("!!document.querySelector('.admin-nav')"):
            break
        time.sleep(0.3)
    time.sleep(1.0)
    st = js(STATE)
    check("已切回中文", st["lang"] == "zh-CN", st["lang"])
    check("中文分类栏无页面级溢出", st["overflow"] <= 0, f"overflow={st['overflow']}")
    check("中文标签未被裁切", st["clipped"] == [], str(st["clipped"]))
    check("中文分类栏为竖排", st["horizontal"] is False, str(st["horizontal"]))
    shot("zh_tabs_desktop.png")

    ws.close()
finally:
    try:
        proc.terminate()
    except Exception:
        pass

print(f"\n{passed} passed, {failed} failed")
sys.exit(1 if failed else 0)
