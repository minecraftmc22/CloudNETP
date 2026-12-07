# -*- coding: utf-8 -*-
"""主题风格（classic / material / emil）回归。

API 部分：
  - PATCH themeStyle 合法值落库 + themeStyleCustom 置位 + 回读
  - 非法值被 Literal 拒掉（422）
  - 站点默认 default_theme_style：没自己选过的人吃到站点默认；选过的人保持自己的
UI 部分（无头 Chrome）：
  - 设置页点 Material You / Emil → data-style 跟着换、token 生效（圆角/文本色/动效时长）
  - 缓存记下 themeStyle，激活态与滑块对齐
  - 管理后台「默认外观」卡：点风格页签写隐藏 input、保存落库

用法：./.venv/Scripts/python.exe scripts/theme_style_ui.py <port>
"""
import base64
import json
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

import websocket

sys.path.insert(0, r"D:/User Files/Study Files/Python/CloudNETP")
urllib.request.install_opener(urllib.request.build_opener(urllib.request.ProxyHandler({})))

from app.config import settings as app_settings
from app.db import SessionLocal
from app.models import User, UserSetting
from app.security import create_token

PORT = sys.argv[1] if len(sys.argv) > 1 else "8161"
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
    row = db.get(UserSetting, admin.id)
    ORIG = {
        "theme_mode": row.theme_mode,
        "theme_style": row.theme_style,
        "theme_style_custom": row.theme_style_custom,
    }

# ---------- API：用户设置 ----------
api("PATCH", "/api/me/settings", admin_token, {"themeStyle": "material"})
with SessionLocal() as db:
    row = db.get(UserSetting, admin.id)
    check("material 落库", row.theme_style == "material", row.theme_style)
    check("选过风格算自定义", row.theme_style_custom is True, row.theme_style_custom)
data = api("GET", "/api/me", admin_token)["user"]["settings"]
check("回读 themeStyle", data.get("themeStyle") == "material", data.get("themeStyle"))
check("回读 themeStyleCustom", data.get("themeStyleCustom") is True, data.get("themeStyleCustom"))

try:
    api("PATCH", "/api/me/settings", admin_token, {"themeStyle": "bogus"})
    check("非法风格被拒绝", False, "没有 422")
except urllib.error.HTTPError as e:
    check("非法风格被拒绝", e.code == 422, e.code)

# ---------- API：站点默认 ----------
api("PATCH", "/api/me/settings", admin_token, {"themeStyle": "emil"})
res = api("PATCH", "/api/admin/settings", admin_token, {"defaultThemeStyle": "emil"})
check("后台设置回读 defaultThemeStyle", res["settings"].get("defaultThemeStyle") == "emil",
      res["settings"].get("defaultThemeStyle"))
data = api("GET", "/api/me", admin_token)["user"]["settings"]
check("自己选过的优先于站点默认", data["themeStyle"] == "emil", data["themeStyle"])

# 没自己选过的人：吃站点默认
with SessionLocal() as db:
    row = db.get(UserSetting, admin.id)
    row.theme_style = "classic"
    row.theme_style_custom = False
    db.commit()
data = api("GET", "/api/me", admin_token)["user"]["settings"]
check("没选过的人吃到站点默认", data["themeStyle"] == "emil", data["themeStyle"])

# /api/meta 暴露默认主题风格
meta = api("GET", "/api/meta")
check("meta 暴露 defaultThemeStyle", meta.get("defaultThemeStyle") == "emil", meta.get("defaultThemeStyle"))


def launch_cdp(debug_port, width=1280, height=900):
    profile = Path(tempfile.mkdtemp(prefix="cdp_ts_"))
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
    proc, ws, send, js, shot = launch_cdp(9483)
    send("Page.navigate", url=f"{BASE}/#/settings")
    for _ in range(60):
        if js("!!document.querySelector('[data-style-seg]')"):
            break
        time.sleep(0.3)
    time.sleep(1.0)

    STATE = r"""(() => {
      const cs = getComputedStyle(document.documentElement);
      const seg = document.querySelector('[data-style-seg]');
      const active = seg && seg.querySelector('[data-style-id].is-active');
      const thumb = seg && seg.querySelector('[data-style-thumb]');
      const a = active && active.getBoundingClientRect();
      const t = thumb && thumb.getBoundingClientRect();
      return {
        style: document.documentElement.dataset.style,
        radiusL: cs.getPropertyValue('--radius-l').trim(),
        radiusXL: cs.getPropertyValue('--radius-xl').trim(),
        text1: cs.getPropertyValue('--text-1').trim(),
        durBase: cs.getPropertyValue('--dur-base').trim(),
        active: active ? active.dataset.styleId : null,
        thumbOff: a && t ? Math.round(Math.abs(t.left - a.left)) : null,
        cache: (() => { try { return JSON.parse(localStorage.getItem('cn:appearance') || '{}').themeStyle; } catch { return null; } })(),
      };
    })()"""

    # 站点默认 emil：进页面就是 emil
    st = js(STATE)
    check("data-style 跟随站点默认", st["style"] == "emil", st)
    check("激活页签=emil", st["active"] == "emil", st["active"])
    check("缓存记下 emil", st["cache"] == "emil", st["cache"])

    # 点 Material You：data-style 换 + token 生效
    js("""(() => {
      const b = [...document.querySelectorAll('[data-style-id]')].find(x => x.dataset.styleId === 'material');
      b.scrollIntoView({block:'center'}); b.click(); return true;
    })()""")
    time.sleep(1.2)
    st = js(STATE)
    check("点 Material You → data-style", st["style"] == "material", st["style"])
    check("M3 大圆角生效", st["radiusL"] == "20px" and st["radiusXL"] == "26px",
          f"{st['radiusL']}/{st['radiusXL']}")
    check("激活页签跟随", st["active"] == "material", st["active"])
    check("滑块对齐", st["thumbOff"] is not None and st["thumbOff"] <= 2, st["thumbOff"])
    check("缓存记下 material", st["cache"] == "material", st["cache"])
    shot("ts_material_light.png")

    # 点 Emil：token 换成发丝风
    js("""(() => {
      const b = [...document.querySelectorAll('[data-style-id]')].find(x => x.dataset.styleId === 'emil');
      b.scrollIntoView({block:'center'}); b.click(); return true;
    })()""")
    time.sleep(1.2)
    st = js(STATE)
    check("点 Emil → data-style", st["style"] == "emil", st["style"])
    check("Emil 紧凑圆角生效", st["radiusL"] == "8px" and st["radiusXL"] == "10px",
          f"{st['radiusL']}/{st['radiusXL']}")
    check("Emil 动效时长生效", st["durBase"] == "160ms", st["durBase"])
    shot("ts_emil_light.png")

    # 切暗色看 Emil 暗色 token + 截图
    api("PATCH", "/api/me/settings", admin_token, {"themeMode": 1})
    send("Page.reload")
    for _ in range(60):
        if js("!!document.querySelector('[data-style-seg]')"):
            break
        time.sleep(0.3)
    time.sleep(1.2)
    st = js(STATE)
    check("暗色下 Emil 面板底色", st["style"] == "emil" and st["text1"].lower() == "#ededef",
          f"style={st['style']} text1={st['text1']}")
    shot("ts_emil_dark.png")

    # 切回亮色（给后台页签测试一个稳定环境）
    api("PATCH", "/api/me/settings", admin_token, {"themeMode": 0})

    # ---------- 管理后台：默认外观卡 ----------
    send("Page.navigate", url=f"{BASE}/#/admin")
    for _ in range(50):
        if js("!!document.querySelector('.admin-tabs .segmented')"):
            break
        time.sleep(0.3)
    js("""(() => {
      const b = [...document.querySelectorAll('.admin-tabs .segmented__btn')]
        .find(x => x.dataset.tab === 'settings');
      if (b) b.click();
      return true;
    })()""")
    time.sleep(1.0)
    st = js(r"""(() => {
      const card = document.querySelector('[data-card="appearance"]');
      if (!card) return { card: false };
      const btns = [...card.querySelectorAll('[data-style-id]')];
      const hidden = card.querySelector('[data-key="defaultThemeStyle"]');
      return {
        card: true,
        count: btns.length,
        active: btns.find(b => b.classList.contains('is-active'))?.dataset.styleId || null,
        hidden: hidden ? hidden.value : null,
      };
    })()""")
    check("后台卡有三档风格", st.get("card") and st.get("count") == 3, st)
    # 此刻站点默认是 emil（前面 API 设过）：卡内激活页签与隐藏 input 都应是 emil
    check("后台卡回显站点默认", st.get("hidden") == "emil" and st.get("active") == "emil", st)
    js("""(() => {
      const card = document.querySelector('[data-card="appearance"]');
      const b = [...card.querySelectorAll('[data-style-id]')].find(x => x.dataset.styleId === 'material');
      b.click(); return true;
    })()""")
    time.sleep(0.3)
    st = js(r"""(() => {
      const card = document.querySelector('[data-card="appearance"]');
      return {
        hidden: card.querySelector('[data-key="defaultThemeStyle"]').value,
        active: card.querySelector('[data-style-id].is-active')?.dataset.styleId,
      };
    })()""")
    check("点页签写入隐藏 input", st["hidden"] == "material" and st["active"] == "material", st)
    js("""(() => {
      const card = document.querySelector('[data-card="appearance"]');
      card.querySelector('[data-save="appearance"]').click(); return true;
    })()""")
    time.sleep(1.2)
    res = api("GET", "/api/admin/settings", admin_token)
    check("保存接口回读 material", res["settings"].get("defaultThemeStyle") == "material",
          res["settings"].get("defaultThemeStyle"))
    with SessionLocal() as db:
        from app.models import SystemSetting
        v = db.get(SystemSetting, "default_theme_style")
        check("保存后落库 material", v is not None and v.v == "material", v and v.v)
    shot("ts_admin_card.png")

finally:
    if proc:
        proc.terminate()
    # 收尾：站点默认与个人设置复位成 classic / 原值
    try:
        api("PATCH", "/api/admin/settings", admin_token, {"defaultThemeStyle": "classic"})
    except Exception:
        pass
    try:
        api("PATCH", "/api/me/settings", admin_token, {"themeMode": ORIG["theme_mode"]})
    except Exception:
        pass
    with SessionLocal() as db:
        row = db.get(UserSetting, admin.id)
        if row:
            row.theme_style = ORIG["theme_style"]
            row.theme_style_custom = ORIG["theme_style_custom"]
            row.theme_mode = ORIG["theme_mode"]
            db.commit()

print(f"\n通过 {PASS} 项" + (f"，失败 {len(FAIL)} 项: {FAIL}" if FAIL else "，全部通过 ✅"))
sys.exit(1 if FAIL else 0)
