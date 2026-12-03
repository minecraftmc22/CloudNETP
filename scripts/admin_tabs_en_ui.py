# -*- coding: utf-8 -*-
"""英文界面下管理后台页签错位复现 + 修复验证。
用法：python scripts/admin_tabs_en_ui.py <port>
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
  const wrap = document.querySelector('.admin-tabs');
  const seg = wrap && wrap.querySelector('.segmented');
  if (!seg) return null;
  const segR = seg.getBoundingClientRect();
  const btns = [...seg.querySelectorAll('.segmented__btn')].map(b => {
    const r = b.getBoundingClientRect();
    return { id: b.dataset.tab, w: Math.round(r.width), x: Math.round(r.x), right: Math.round(r.right) };
  });
  const thumb = seg.querySelector('.segmented__thumb');
  const tr = thumb.getBoundingClientRect();
  const active = seg.querySelector('.segmented__btn.is-active');
  const ar = active.getBoundingClientRect();
  return {
    segW: Math.round(segR.width),
    segRight: Math.round(segR.right),
    wrapRight: Math.round(wrap.getBoundingClientRect().right),
    scrollable: wrap.scrollWidth > wrap.clientWidth + 1,
    isMore: wrap.classList.contains('is-more'),
    inner: innerWidth,
    bodyScrollW: document.body.scrollWidth,
    overflow: document.body.scrollWidth - innerWidth,
    btns,
    thumbOver: Math.round(tr.right - ar.right),
    thumbLeft: Math.round(tr.left - ar.left),
    lang: localStorage.getItem('cloudnetp.lang'),
  };
})()"""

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

    # 桌面端后台页签
    send("Page.navigate", url=f"{BASE}/#/admin")
    for _ in range(50):
        if js("!!document.querySelector('.admin-tabs .segmented')"):
            break
        time.sleep(0.3)
    time.sleep(1.0)
    st = js(STATE)
    print("DESKTOP", json.dumps(st, ensure_ascii=False)[:500])
    check("英文已生效", st and st["lang"] == "en-US", st and st["lang"])
    check("桌面页签无横向溢出", st["overflow"] <= 0, f"overflow={st['overflow']}")
    # 装不下时必须可横向滚动且右端有渐隐提示（is-more），不该静默裁掉
    check("桌面页签可容纳或可滚动渐隐",
          st["segRight"] <= st["wrapRight"] + 1 or (st["scrollable"] and st["isMore"]),
          f"segRight={st['segRight']} wrapRight={st['wrapRight']} scrollable={st['scrollable']} isMore={st['isMore']}")
    check("滑块与激活项对齐", abs(st["thumbOver"]) <= 2 and abs(st["thumbLeft"]) <= 2,
          f"left={st['thumbLeft']} right={st['thumbOver']}")
    shot("en_tabs_desktop.png")

    # 逐个页签点击，滑块跟随
    follow = js("""(async () => {
      const btns = [...document.querySelectorAll('.admin-tabs .segmented__btn')];
      const bad = [];
      for (const b of btns) {
        b.click();
        await new Promise(r => setTimeout(r, 450));
        const seg = document.querySelector('.admin-tabs .segmented');
        const t = seg.querySelector('.segmented__thumb').getBoundingClientRect();
        const a = seg.querySelector('.segmented__btn.is-active').getBoundingClientRect();
        if (Math.abs(t.left - a.left) > 2 || Math.abs(t.width - a.width) > 2) bad.push(b.dataset.tab);
      }
      return bad;
    })()""")
    check("滑块逐页签跟随", follow == [], follow)

    # 平板宽度（861~1180 之间等分规则之外）与手机宽度
    for w, h, name in ((1024, 800, "tablet"), (390, 844, "mobile"), (360, 780, "narrow")):
        send("Emulation.setDeviceMetricsOverride", width=w, height=h,
             deviceScaleFactor=2, mobile=w <= 600)
        send("Page.navigate", url=f"{BASE}/#/admin")
        time.sleep(1.6)
        st = js(STATE)
        print(name.upper(), json.dumps(st, ensure_ascii=False)[:400])
        check(f"{name} 页签无页面级溢出", st["overflow"] <= 0, f"overflow={st['overflow']}")
        bad = [b["id"] for b in st["btns"]]
        check(f"{name} 滑块对齐", abs(st["thumbOver"]) <= 2 and abs(st["thumbLeft"]) <= 2,
              f"left={st['thumbLeft']} right={st['thumbOver']}")
        shot(f"en_tabs_{name}.png")

    # 切回中文确认桌面端没有回归（中文 4 字标签应能整个放下）。
    # 语言优先级是 账号设置 > localStorage，前面点过 English 已存到账号上，
    # 这里直接把账号偏好清掉再reload，光改 localStorage 会被服务端盖回去。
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
        if js("!!document.querySelector('.admin-tabs .segmented')"):
            break
        time.sleep(0.3)
    time.sleep(1.0)
    st = js(STATE)
    check("已切回中文", st["lang"] == "zh-CN", st["lang"])
    check("中文桌签无横向溢出", st["overflow"] <= 0, f"overflow={st['overflow']}")
    check("中文桌签能整个放下", st["segRight"] <= st["wrapRight"] + 1,
          f"segRight={st['segRight']} wrapRight={st['wrapRight']}")
    check("中文滑块对齐", abs(st["thumbOver"]) <= 2 and abs(st["thumbLeft"]) <= 2)
    shot("zh_tabs_desktop.png")

    ws.close()
finally:
    try:
        proc.terminate()
    except Exception:
        pass

print(f"\n{passed} passed, {failed} failed")
sys.exit(1 if failed else 0)
