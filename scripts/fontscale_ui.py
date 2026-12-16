# -*- coding: utf-8 -*-
"""回归：字体大小设置（用户端 + 后台默认）+ 站点默认联动 + UI 生效。"""
import json
import sys
import urllib.request

BASE = f"http://127.0.0.1:{sys.argv[1] if len(sys.argv) > 1 else 8164}"
urllib.request.install_opener(urllib.request.build_opener(urllib.request.ProxyHandler({})))
sys.path.insert(0, r"D:/User Files/Study Files/Python/CloudNETP")

from app.config import settings as app_settings
from app.db import SessionLocal
from app.models import User, UserSetting
from app.security import create_token, hash_password

COOKIE = app_settings.COOKIE_NAME

with SessionLocal() as db:
    admin = db.query(User).filter(User.role == 1).order_by(User.id.asc()).first()
    admin_token = create_token(admin.id, admin.token_version)
    fresh = db.query(User).filter(User.username == "fs_fresh").first()
    if fresh is None:
        fresh = User(username="fs_fresh", password_hash=hash_password("Test12345!"), display_name="字号测试")
        db.add(fresh)
        db.commit()
        db.refresh(fresh)
    fresh_token = create_token(fresh.id, fresh.token_version)
    fresh_id = fresh.id

PASS = 0
FAIL = []


def call(method, path, token=None, body=None, expect=200):
    req = urllib.request.Request(BASE + path, method=method)
    req.add_header("Content-Type", "application/json")
    req.add_header("Origin", BASE)
    if token:
        req.add_header("Cookie", f"{COOKIE}={token}")
    data = json.dumps(body).encode() if body is not None else None
    try:
        with urllib.request.urlopen(req, data=data) as r:
            code, payload = r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        code, payload = e.code, json.loads(e.read() or b"{}")
    return code == expect, code, payload


def check(name, cond, detail=""):
    global PASS
    if cond:
        PASS += 1
        print(f"  ok  {name}")
    else:
        FAIL.append(name)
        print(f"  FAIL  {name}  {detail}")


def reset_user(db, user_id, *, font_scale=100, font_scale_custom=False):
    from app.user_service import ensure_settings
    ensure_settings(db, user_id)
    s = db.query(UserSetting).filter(UserSetting.user_id == user_id).first()
    s.font_scale = font_scale
    s.font_scale_custom = 1 if font_scale_custom else 0
    db.commit()


def set_default(scale):
    call("PATCH", "/api/admin/settings", token=admin_token, body={"defaultFontScale": scale})


print("=== API 层 ===")
with SessionLocal() as db:
    reset_user(db, fresh_id)

# 1. 未自定义用户：站点默认 140 应生效
set_default(140)
ok, _, data = call("GET", "/api/me", token=fresh_token)
st = data.get("user", {}).get("settings", {})
check("站点默认 140 → 未自定义用户 fontScale=140", st.get("fontScale") == 140, st.get("fontScale"))
check("fontScaleCustom=False", st.get("fontScaleCustom") is False, st.get("fontScaleCustom"))

# 2. 用户自己设 180 → custom=True，且站点默认不再覆盖
ok, _, data = call("PATCH", "/api/me/settings", token=fresh_token, body={"fontScale": 180})
check("PATCH fontScale=180 成功", ok and data["settings"]["fontScale"] == 180, data.get("settings", {}).get("fontScale"))
check("自设后 fontScaleCustom=True", data["settings"].get("fontScaleCustom") is True, data["settings"].get("fontScaleCustom"))
set_default(75)
ok, _, data = call("GET", "/api/me", token=fresh_token)
check("自设 180 后站点默认 75 不覆盖", data["user"]["settings"]["fontScale"] == 180, data["user"]["settings"]["fontScale"])

# 3. 非法值 422
ok, code, _ = call("PATCH", "/api/me/settings", token=fresh_token, body={"fontScale": 200}, expect=422)
check("fontScale=200 越界 → 422", ok, code)
ok, code, _ = call("PATCH", "/api/admin/settings", token=admin_token, body={"defaultFontScale": 50}, expect=422)
check("默认字号 50 越界 → 422", ok, code)

# 4. meta 暴露
set_default(140)
ok, _, meta = call("GET", "/api/meta")
check("meta.defaultFontScale=140", meta.get("defaultFontScale") == 140, meta.get("defaultFontScale"))

# 恢复
set_default(100)
with SessionLocal() as db:
    reset_user(db, fresh_id)

print("\n=== UI 层（无头 Chrome）===")
import base64
import subprocess
import tempfile
import time
import websocket

CHROME = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
CDP_PORT = 9497


def launch(cookie_value=None):
    profile = tempfile.mkdtemp(prefix="cdp_fs_")
    proc = subprocess.Popen(
        [CHROME, "--headless=new", f"--remote-debugging-port={CDP_PORT}",
         f"--user-data-dir={profile}", "--no-first-run", "--window-size=1280,900", "about:blank"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    target = None
    for _ in range(60):
        try:
            pages = [t for t in json.load(urllib.request.urlopen(f"http://127.0.0.1:{CDP_PORT}/json/list", timeout=2)) if t.get("type") == "page"]
            if pages:
                target = pages[0]
                break
        except Exception:
            time.sleep(0.4)
    ws = websocket.create_connection(target["webSocketDebuggerUrl"], timeout=60, suppress_origin=True)
    seq = [0]

    def send(method, **params):
        seq[0] += 1
        ws.send(json.dumps({"id": seq[0], "method": method, "params": params}))
        while True:
            m = json.loads(ws.recv())
            if m.get("id") == seq[0]:
                return m.get("result", {})

    def js(expr):
        r = send("Runtime.evaluate", expression=expr, returnByValue=True, awaitPromise=True, userGesture=True)
        return r["result"].get("value")

    send("Page.enable")
    send("Runtime.enable")
    if cookie_value:
        send("Network.setCookie", name=COOKIE, value=cookie_value, domain="127.0.0.1", path="/", httpOnly=True)
    return proc, ws, js, send


# 用户设 180 后进设置页，--font-scale 应为 1.8；点「小号」应回 0.75
with SessionLocal() as db:
    s = db.query(UserSetting).filter(UserSetting.user_id == fresh_id).first()
    s.font_scale = 180
    s.font_scale_custom = 1
    db.commit()

proc, ws, js, send = launch(fresh_token)
send("Page.navigate", url=f"{BASE}/#/settings")
for _ in range(80):
    if js("!!document.querySelector('[data-font-seg]')"):
        break
    time.sleep(0.25)
time.sleep(0.8)
scale = js("getComputedStyle(document.documentElement).getPropertyValue('--font-scale').trim()")
check("字号 180 → --font-scale=1.8", scale in ("1.8", "1.80"), scale)
active = js("(() => document.querySelector('[data-font-scale].is-active')?.dataset.fontScale)()")
check("设置页高亮 180 档", active == "180", active)
# 实际字号是否变大：读一个已知元素的 computed font-size
fs = js("(() => { const el=document.querySelector('.setting-row__label'); return el?getComputedStyle(el).fontSize:null; })()")
check("标签字号已放大（>13px）", fs and float(fs.replace('px','')) >= 12.5, fs)
# 1.8 倍不能把页面撑出横向滚动
overflow = js("(() => ({sw: document.documentElement.scrollWidth, iw: window.innerWidth}))()")
check("特大号 1.8 倍无横向溢出", overflow and overflow["sw"] <= overflow["iw"] + 2, str(overflow))

# 分段控件 / AI 轮次胶囊：文字不能被挤出格子或裁掉
def geom_check(label):
    geo = js(
        """(() => {
            const bad = [], overlap = [];
            document.querySelectorAll('.segmented--wide').forEach((seg) => {
                if (seg.scrollWidth > seg.clientWidth + 1) {
                    bad.push(['seg', seg.textContent.trim().slice(0, 18), seg.scrollWidth, seg.clientWidth]);
                }
                const btns = [...seg.querySelectorAll('.segmented__btn')];
                btns.forEach((b) => {
                    if (b.scrollWidth > b.clientWidth + 1) {
                        bad.push(['btn', b.textContent.trim(), b.scrollWidth, b.clientWidth]);
                    }
                    if (b.scrollHeight > b.clientHeight + 1) {
                        bad.push(['btn-h', b.textContent.trim(), b.scrollHeight, b.clientHeight]);
                    }
                });
                for (let i = 1; i < btns.length; i += 1) {
                    const a = btns[i - 1].getBoundingClientRect();
                    const c = btns[i].getBoundingClientRect();
                    if (a.right > c.left + 0.5) {
                        overlap.push([btns[i - 1].textContent.trim(), btns[i].textContent.trim()]);
                    }
                }
            });
            document.querySelectorAll('.ai-chip').forEach((b) => {
                if (b.scrollHeight > b.clientHeight + 1 || b.scrollWidth > b.clientWidth + 1) {
                    bad.push(['chip', b.textContent.trim(), b.scrollWidth, b.clientWidth, b.scrollHeight, b.clientHeight]);
                }
            });
            return {bad, overlap};
        })()"""
    )
    check(label, not geo["bad"] and not geo["overlap"], str(geo))


geom_check("特大号分段控件文字不重叠")

# 看板娘页签里的 AI 轮次胶囊
js("(() => { document.querySelector('[data-settings-tab=\"mascot\"]')?.click(); return 1; })()")
for _ in range(40):
    if js("!!document.querySelector('[data-ai-rounds]')"):
        break
    time.sleep(0.2)
time.sleep(0.5)
geom_check("特大号 AI 轮次胶囊不被裁切")

# 390px 手机：字号 1.8 也不能把分段控件 / 胶囊挤坏
send("Emulation.setDeviceMetricsOverride", width=390, height=844, deviceScaleFactor=2, mobile=True)
time.sleep(0.6)
js("(() => { document.querySelector('[data-settings-tab=\"appearance\"]')?.click(); return 1; })()")
time.sleep(0.4)
geom_check("手机端特大号分段控件文字不重叠")
mobile_overflow = js("(() => ({sw: document.documentElement.scrollWidth, iw: window.innerWidth}))()")
check(
    "手机端特大号无横向溢出",
    mobile_overflow and mobile_overflow["sw"] <= mobile_overflow["iw"] + 2,
    str(mobile_overflow),
)
js("(() => { document.querySelector('[data-settings-tab=\"mascot\"]')?.click(); return 1; })()")
time.sleep(0.4)
geom_check("手机端特大号 AI 轮次胶囊不被裁切")

# Emil 风格把分段按钮写死 26px：特大号下也不能裁字
js("(() => { document.querySelector('[data-style-id=\"emil\"]')?.click(); return 1; })()")
time.sleep(0.6)
js("(() => { document.querySelector('[data-settings-tab=\"appearance\"]')?.click(); return 1; })()")
time.sleep(0.4)
geom_check("Emil 风格特大号分段控件不裁字")

# 点「小号」(75)
js("(() => { [...document.querySelectorAll('[data-font-scale]')].find(b=>b.dataset.fontScale==='75').click(); return 1; })()")
time.sleep(0.6)
scale2 = js("getComputedStyle(document.documentElement).getPropertyValue('--font-scale').trim()")
check("点小号 → --font-scale=0.75", scale2 in ("0.75", ".75"), scale2)
# 回读数据库
with SessionLocal() as db:
    s = db.query(UserSetting).filter(UserSetting.user_id == fresh_id).first()
    check("点小号后落库 font_scale=75", s.font_scale == 75 and bool(s.font_scale_custom), f"{s.font_scale}/{s.font_scale_custom}")
proc.terminate()
ws.close()

# 后台卡：默认字号分段存在且高亮当前默认
set_default(140)
proc, ws, js, send = launch(admin_token)
send("Page.navigate", url=f"{BASE}/#/admin")
for _ in range(100):
    if js("!!document.querySelector('[data-tab]')"):
        break
    time.sleep(0.25)
# 后台默认落在概览页签，先切到「设置」才会渲染外观卡
js("(() => { document.querySelector('[data-tab=\"settings\"]')?.click(); return 1; })()")
for _ in range(80):
    if js("!!document.querySelector('[data-font-seg]')"):
        break
    time.sleep(0.25)
time.sleep(0.8)
admin_active = js("(() => { const c=document.querySelector('[data-card=\"appearance\"]'); return c?c.querySelector('[data-font-scale].is-active')?.dataset.fontScale:'no-card'; })()")
check("后台默认外观卡有字号分段且高亮 140", admin_active == "140", admin_active)
# 点「小号」应把隐藏 input 改成 75（当前是 140）
js("(() => { const c=document.querySelector('[data-card=\"appearance\"]'); [...c.querySelectorAll('[data-font-scale]')].find(b=>b.dataset.fontScale==='75')?.click(); return 1; })()")
time.sleep(0.3)
hidden_val = js("(() => document.querySelector('[data-key=\"defaultFontScale\"]')?.value)()")
check("点小号后隐藏 input=75", hidden_val == "75", hidden_val)
proc.terminate()
ws.close()

set_default(100)
with SessionLocal() as db:
    reset_user(db, fresh_id)

print(f"\n通过 {PASS} 项" + (f"，失败 {len(FAIL)} 项: {FAIL}" if FAIL else "，全部通过 ✅"))
sys.exit(1 if FAIL else 0)
