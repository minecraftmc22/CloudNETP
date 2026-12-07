# -*- coding: utf-8 -*-
"""站点默认外观 UI 回归：管理后台卡片渲染 / 交互 / 保存，登录页与新用户生效。

用法：python scripts/appearance_admin_ui.py <port>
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
from app.models import User
from app.security import create_token

PORT = sys.argv[1] if len(sys.argv) > 1 else "8159"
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


with SessionLocal() as db:
    admin = db.query(User).filter(User.role == 1).order_by(User.id.asc()).first()
    admin_token = create_token(admin.id, admin.token_version)
    test = db.query(User).filter(User.username == "wp_aptest").first()
    # 重置成「从未自定义外观」的干净状态（API 回归可能动过这个号）
    from app.models import UserSetting
    row = db.get(UserSetting, test.id)
    if row is None:
        row = UserSetting(user_id=test.id)
        db.add(row)
    row.wallpaper = "sakura"
    row.accent_color = "#c084fc"
    row.accent_style = {}
    row.wallpaper_custom = False
    row.accent_custom = False
    db.commit()
    test_token = create_token(test.id, test.token_version)


def api(method, path, token=None, body=None):
    req = urllib.request.Request(BASE + path, method=method)
    req.add_header("Content-Type", "application/json")
    req.add_header("Origin", BASE)
    if token:
        req.add_header("Cookie", f"{app_settings.COOKIE_NAME}={token}")
    data = json.dumps(body).encode() if body is not None else None
    with urllib.request.urlopen(req, data=data) as r:
        return json.loads(r.read() or b"{}")


# 先恢复出厂默认，保证脚本可重复跑
api("PATCH", "/api/admin/settings", admin_token,
    {"defaultWallpaper": "sakura", "defaultAccentColor": "#c084fc"})


def launch_cdp(debug_port, token, width=1280, height=900):
    """起一个无头 Chrome 并注入会话 cookie，返回 (proc, ws, send, js, shot)。"""
    profile = Path(tempfile.mkdtemp(prefix="cdp_ap_"))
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
    send("Network.setCookie", name=app_settings.COOKIE_NAME, value=token,
         domain="127.0.0.1", path="/", httpOnly=True)
    send("Emulation.setDeviceMetricsOverride", width=width, height=height,
         deviceScaleFactor=1, mobile=False)
    return proc, ws, send, js, shot


CARD_INFO = r"""(() => {
  const card = document.querySelector('[data-card="appearance"]');
  if (!card) return null;
  const tiles = [...card.querySelectorAll('.wallpaper-opt')].map(b => ({
    id: b.dataset.wallpaper, active: b.classList.contains('is-active'),
    w: Math.round(b.getBoundingClientRect().width),
  }));
  const swatches = [...card.querySelectorAll('.swatch')].map(b => ({
    color: b.dataset.color || '(pick)', active: b.classList.contains('is-active'),
  }));
  return {
    tiles, swatches,
    wp: card.querySelector('[data-key="defaultWallpaper"]')?.value,
    ac: card.querySelector('[data-key="defaultAccentColor"]')?.value,
    visible: card.getBoundingClientRect().height > 40,
    overflow: (() => {
      const shell = document.querySelector('.admin-body') || document.body;
      return shell.scrollWidth - shell.clientWidth;
    })(),
  };
})()"""

proc = None
try:
    # ---------- 1. 管理后台：卡片渲染 ----------
    proc, ws, send, js, shot = launch_cdp(9488, admin_token)
    send("Page.navigate", url=f"{BASE}/#/admin/settings")
    for _ in range(50):
        if js("!!document.querySelector('[data-card=\"appearance\"]')"):
            break
        time.sleep(0.3)
    time.sleep(1.0)
    info = js(CARD_INFO)
    check("默认外观卡片存在", bool(info), info)
    check("六档壁纸缩略图", len(info["tiles"]) == 6, info["tiles"])
    check("初始激活壁纸=樱雾", info["wp"] == "sakura" and
          next(t for t in info["tiles"] if t["id"] == "sakura")["active"], info["wp"])
    check("主题色色块+取色器", len(info["swatches"]) == 7, info["swatches"])
    check("无横向溢出", info["overflow"] <= 0, info["overflow"])
    shot("ap_card_light.png")

    # ---------- 2. 交互：选夜樱 + 天青并保存 ----------
    js("""(() => {
      const card = document.querySelector('[data-card="appearance"]');
      card.querySelector('.wallpaper-opt[data-wallpaper="night"]').click();
      card.querySelector('.swatch[data-color="#60a5fa"]').click();
      return true;
    })()""")
    time.sleep(0.3)
    info = js(CARD_INFO)
    check("点击后激活夜樱", info["wp"] == "night", info["wp"])
    check("点击后激活天青", info["ac"] == "#60a5fa", info["ac"])
    js("""(() => {
      document.querySelector('[data-card="appearance"] [data-save]').click();
      return true;
    })()""")
    time.sleep(1.2)
    saved = api("GET", "/api/admin/settings", admin_token)["settings"]
    check("保存后 defaultWallpaper=night", saved["defaultWallpaper"] == "night", saved["defaultWallpaper"])
    check("保存后 defaultAccentColor=天青", saved["defaultAccentColor"] == "#60a5fa", saved["defaultAccentColor"])
    shot("ap_card_dark.png")

    ws.close()
    proc.terminate()
    proc = None

    # ---------- 3. 未自定义用户登录后生效 ----------
    proc, ws, send, js, shot = launch_cdp(9489, test_token)
    send("Page.navigate", url=f"{BASE}/#/files")
    # index.html 硬编码 data-wallpaper=sakura，得等 applyAppearance 真正落盘（写缓存）再读
    for _ in range(60):
        if js("!!localStorage.getItem('cn:appearance')"):
            break
        time.sleep(0.3)
    time.sleep(0.8)
    wp = js("document.documentElement.dataset.wallpaper")
    accent = js("getComputedStyle(document.documentElement).getPropertyValue('--accent-user').trim()")
    check("测试用户壁纸=夜樱", wp == "night", wp)
    check("测试用户主题色=天青", accent.lower() == "#60a5fa", accent)
    shot("ap_user_night.png")
    ws.close()
    proc.terminate()
    proc = None

    # ---------- 4. 登录页生效（未登录） ----------
    proc, ws, send, js, shot = launch_cdp(9490, "")
    send("Page.navigate", url=f"{BASE}/")
    for _ in range(60):
        if js("!!localStorage.getItem('cn:appearance')"):
            break
        time.sleep(0.3)
    time.sleep(0.8)
    wp = js("document.documentElement.dataset.wallpaper")
    accent = js("getComputedStyle(document.documentElement).getPropertyValue('--accent-user').trim()")
    check("登录页壁纸=夜樱", wp == "night", wp)
    check("登录页主题色=天青", accent.lower() == "#60a5fa", accent)
    shot("ap_login_night.png")
    ws.close()
finally:
    if proc:
        proc.terminate()
    # 恢复出厂默认值，脚本可重复跑
    try:
        api("PATCH", "/api/admin/settings", admin_token,
            {"defaultWallpaper": "sakura", "defaultAccentColor": "#c084fc"})
    except Exception:
        pass

print(f"\n通过 {PASS} 项" + (f"，失败 {len(FAIL)} 项: {FAIL}" if FAIL else "，全部通过 ✅"))
sys.exit(1 if FAIL else 0)
