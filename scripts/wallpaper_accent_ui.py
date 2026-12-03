# -*- coding: utf-8 -*-
"""主题色跟随壁纸 + 预设取色回归。

API 部分：
  - 换预设壁纸联动换主题色 → accent_custom 保持 False（下次换壁纸还能跟着走）
  - 单独改主题色 → accent_custom True（自己的选择不被覆盖）
UI 部分（无头 Chrome）：
  - 选「白」壁纸 → 主题色自动变成白的搭配色，色块选中态同步
  - 自己挑过颜色后再换壁纸 → 主题色不动
  - 选「白」点「从背景取色」→ 落到白的搭配色（纯色取不出渐变的兜底）
  - 选「樱雾」点「从背景取色」→ 从壁纸渐变采出一组颜色

用法：./.venv/Scripts/python.exe scripts/wallpaper_accent_ui.py <port>
"""
import base64
import json
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

import websocket

sys.path.insert(0, r"D:/User Files/Study Files/Python/CloudNETP")
urllib.request.install_opener(urllib.request.build_opener(urllib.request.ProxyHandler({})))

from app.config import settings as app_settings
from app.db import SessionLocal
from app.models import User, UserSetting
from app.security import create_token

PORT = sys.argv[1] if len(sys.argv) > 1 else "8160"
BASE = f"http://127.0.0.1:{PORT}"
CHROME = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
OUT = Path(tempfile.gettempdir()) / "cloudnetp_shots"
OUT.mkdir(exist_ok=True)

PASS = 0
FAIL = []


def check(name, cond, detail=""):
    global PASS
    if cond:
        PASS += 1
        print(f"  ok  {name}")
    else:
        FAIL.append(name)
        print(f"FAIL  {name}  {detail}")


def api(method, path, token=None, body=None):
    req = urllib.request.Request(BASE + path, method=method)
    req.add_header("Content-Type", "application/json")
    req.add_header("Origin", BASE)
    if token:
        req.add_header("Cookie", f"{app_settings.COOKIE_NAME}={token}")
    data = json.dumps(body).encode() if body is not None else None
    with urllib.request.urlopen(req, data=data) as r:
        return json.loads(r.read() or b"{}")


with SessionLocal() as db:
    admin = db.query(User).filter(User.role == 1).order_by(User.id.asc()).first()
    admin_token = create_token(admin.id, admin.token_version)

# ---------- API：联动变色不算自己挑过 ----------
api("PATCH", "/api/me/settings", admin_token,
    {"wallpaper": "sakura", "accentColor": "#c084fc", "accentStyle": {"mode": "solid", "colors": ["#c084fc"]}})
with SessionLocal() as db:
    row = db.get(UserSetting, admin.id)
    row.wallpaper_custom = False
    row.accent_custom = False
    db.commit()

data = api("GET", "/api/me", admin_token)["user"]["settings"]
check("返回 accentCustom 字段", isinstance(data.get("accentCustom"), bool), data.get("accentCustom"))

api("PATCH", "/api/me/settings", admin_token,
    {"wallpaper": "night", "accentColor": "#a78bfa", "accentStyle": {"mode": "solid", "colors": ["#a78bfa"]}})
with SessionLocal() as db:
    row = db.get(UserSetting, admin.id)
    check("联动换色不算自定义", row.accent_custom is False, row.accent_custom)

api("PATCH", "/api/me/settings", admin_token, {"accentColor": "#34d399"})
with SessionLocal() as db:
    row = db.get(UserSetting, admin.id)
    check("单独改色算自定义", row.accent_custom is True, row.accent_custom)
data = api("GET", "/api/me", admin_token)["user"]["settings"]
check("accentCustom=True 回读", data["accentCustom"] is True, data["accentCustom"])

# 复位到「没自定义」状态给 UI 用
with SessionLocal() as db:
    row = db.get(UserSetting, admin.id)
    row.wallpaper = "sakura"
    row.accent_color = "#c084fc"
    row.accent_style = {}
    row.wallpaper_custom = False
    row.accent_custom = False
    db.commit()


def launch_cdp(debug_port, width=1280, height=900):
    profile = Path(tempfile.mkdtemp(prefix="cdp_af_"))
    proc = subprocess.Popen(
        [CHROME, "--headless=new", f"--remote-debugging-port={debug_port}",
         f"--user-data-dir={profile}", "--no-first-run", "--hide-scrollbars",
         f"--window-size={width},{height}", "about:blank"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    target = None
    for _ in range(60):
        try:
            pages = [t for t in json.load(urllib.request.urlopen(
                f"http://127.0.0.1:{debug_port}/json/list", timeout=2)) if t.get("type") == "page"]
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
        print(f"  截图 {name}")

    send("Page.enable")
    send("Runtime.enable")
    send("Network.setCookie", name=app_settings.COOKIE_NAME, value=admin_token,
         domain="127.0.0.1", path="/", httpOnly=True)
    send("Emulation.setDeviceMetricsOverride", width=width, height=height,
         deviceScaleFactor=1, mobile=False)
    return proc, ws, send, js, shot


proc = None
try:
    proc, ws, send, js, shot = launch_cdp(9476)
    send("Page.navigate", url=f"{BASE}/#/settings")
    for _ in range(60):
        if js("!!localStorage.getItem('cn:appearance')"):
            break
        time.sleep(0.3)
    time.sleep(1.0)

    STATE = r"""(() => {
      const s = JSON.parse(localStorage.getItem('cn:appearance') || '{}');
      const active = document.querySelector('.wallpaper-opt.is-active');
      const sw = document.querySelector('.swatch.is-active');
      return {
        wp: document.documentElement.dataset.wallpaper,
        accent: getComputedStyle(document.documentElement).getPropertyValue('--accent-user').trim(),
        activeTile: active ? active.dataset.wallpaper : null,
        activeSwatch: sw ? (sw.dataset.color || '(pick)') : null,
        pickDisabled: document.querySelector('[data-act="pick-bg"]')?.disabled,
      };
    })()"""

    # 1. 选「白」→ 主题色跟着换成白的搭配色
    js("""(() => {
      const t = [...document.querySelectorAll('.wallpaper-opt')].find(b => b.dataset.wallpaper === 'white');
      t.scrollIntoView({block:'center'}); t.click(); return true;
    })()""")
    time.sleep(1.2)
    st = js(STATE)
    check("选白壁纸后激活", st["activeTile"] == "white", st)
    check("主题色跟随=白搭配色", st["accent"].lower() == "#5aa9e6", st["accent"])
    check("搭配色落在取色器上", st["activeSwatch"] == "(pick)", st["activeSwatch"])
    check("取色按钮可用（无上传图）", st["pickDisabled"] is False, st["pickDisabled"])
    shot("af_white.png")

    # 2. 趁还没「亲手挑过色」，换回樱雾 → 主题色继续跟随
    js("""(() => {
      const t = [...document.querySelectorAll('.wallpaper-opt')].find(b => b.dataset.wallpaper === 'sakura');
      t.scrollIntoView({block:'center'}); t.click(); return true;
    })()""")
    time.sleep(1.0)
    st = js(STATE)
    check("换回樱雾主题色跟随", st["accent"].lower() == "#c084fc", st["accent"])

    # 3. 再选「白」，点从背景取色 → 纯色兜底到搭配色（这次算主动取色）
    js("""(() => {
      const t = [...document.querySelectorAll('.wallpaper-opt')].find(b => b.dataset.wallpaper === 'white');
      t.scrollIntoView({block:'center'}); t.click(); return true;
    })()""")
    time.sleep(1.0)
    js("""(() => { document.querySelector('[data-act="pick-bg"]').scrollIntoView({block:'center'});
      document.querySelector('[data-act="pick-bg"]').click(); return true; })()""")
    time.sleep(1.0)
    st = js(STATE)
    check("白壁纸取色→搭配色", st["accent"].lower() == "#5aa9e6", st["accent"])

    # 4. 主动取过色之后，换樱雾不再覆盖（尊重用户的选择）
    js("""(() => {
      const t = [...document.querySelectorAll('.wallpaper-opt')].find(b => b.dataset.wallpaper === 'sakura');
      t.scrollIntoView({block:'center'}); t.click(); return true;
    })()""")
    time.sleep(1.0)
    st = js(STATE)
    check("取色后换壁纸不再覆盖", st["accent"].lower() == "#5aa9e6", st["accent"])

    # 5. 樱雾下从背景取色 → 从壁纸渐变采样
    js("""(() => { document.querySelector('[data-act="pick-bg"]').click(); return true; })()""")
    time.sleep(1.0)
    st = js(STATE)
    got = st["accent"].lower()
    check("樱雾取色出可用颜色", got.startswith("#") and len(got) == 7, got)
    shot("af_sakura_pick.png")

    # 4. 自己挑过颜色后，换壁纸不再覆盖
    js("""(() => {
      const sw = [...document.querySelectorAll('.swatch')].find(b => b.dataset.color === '#34d399');
      sw.scrollIntoView({block:'center'}); sw.click(); return true;
    })()""")
    time.sleep(1.0)
    js("""(() => {
      const t = [...document.querySelectorAll('.wallpaper-opt')].find(b => b.dataset.wallpaper === 'cream');
      t.scrollIntoView({block:'center'}); t.click(); return true;
    })()""")
    time.sleep(1.0)
    st = js(STATE)
    check("自定义色不被壁纸覆盖", st["accent"].lower() == "#34d399", st["accent"])
    check("换壁纸仍生效(奶油)", st["activeTile"] == "cream", st["activeTile"])
    shot("af_custom_keep.png")

    ws.close()
finally:
    if proc:
        proc.terminate()
    try:
        api("PATCH", "/api/me/settings", admin_token,
            {"wallpaper": "sakura", "accentColor": "#c084fc", "accentStyle": {"mode": "solid", "colors": ["#c084fc"]}})
    except Exception:
        pass
    with SessionLocal() as db:
        row = db.get(UserSetting, admin.id)
        if row:
            row.wallpaper = "sakura"
            row.accent_color = "#c084fc"
            row.accent_style = {}
            row.wallpaper_custom = False
            row.accent_custom = False
            db.commit()

print(f"\n通过 {PASS} 项" + (f"，失败 {len(FAIL)} 项: {FAIL}" if FAIL else "，全部通过 ✅"))
sys.exit(1 if FAIL else 0)
