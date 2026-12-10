# -*- coding: utf-8 -*-
"""回归：管理后台默认壁纸黑/白时，是否连带把主题模式带到对应明暗。

覆盖两层：
  API  —— /api/me payload 的 themeMode 联动（仅未自定义用户）、自定义用户不受影响、/api/meta 暴露默认值
  UI   —— 无头浏览器实测：未登录（跟随 meta）+ 登录后（跟随 payload）两种路径下 data-theme / data-wallpaper 是否一致
"""
import json
import sys
import urllib.request

BASE = f"http://127.0.0.1:{sys.argv[1] if len(sys.argv) > 1 else 8163}"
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
    fresh = db.query(User).filter(User.username == "wp_fresh").first()
    if fresh is None:
        fresh = User(username="wp_fresh", password_hash=hash_password("Test12345!"), display_name="跟随测试")
        db.add(fresh)
        db.commit()
        db.refresh(fresh)
    fresh_token = create_token(fresh.id, fresh.token_version)
    # 自定义用户：自己选过壁纸 + 模式锁定，绝不能被站点默认带跑
    custom = db.query(User).filter(User.username == "wp_custom").first()
    if custom is None:
        custom = User(username="wp_custom", password_hash=hash_password("Test12345!"), display_name="自定义测试")
        db.add(custom)
        db.commit()
        db.refresh(custom)
    custom_token = create_token(custom.id, custom.token_version)
    custom_id = custom.id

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


def set_default(wallpaper):
    call("PATCH", "/api/admin/settings", token=admin_token, body={"defaultWallpaper": wallpaper})


def reset_user(db, user_id, *, wallpaper="sakura", theme_mode=2, wallpaper_custom=False, theme_style_custom=False):
    # 新建用户首次 GET /api/me 才会建 settings 行，这里先确保存在，避免首次运行改了个空对象
    from app.user_service import ensure_settings
    ensure_settings(db, user_id)
    s = db.query(UserSetting).filter(UserSetting.user_id == user_id).first()
    if s:
        s.wallpaper = wallpaper
        s.wallpaper_custom = 1 if wallpaper_custom else 0
        s.theme_mode = theme_mode
        s.theme_style_custom = 1 if theme_style_custom else 0
        db.commit()


print("=== API 层 ===")
# 让跟随用户回到出厂未自定义状态
with SessionLocal() as db:
    reset_user(db, fresh.id)
    # 自定义用户：自选 cream + 暗色锁定
    reset_user(db, custom_id, wallpaper="cream", theme_mode=1, wallpaper_custom=True)

# 1. 默认白 → 未自定义用户 themeMode=0
set_default("white")
ok, _, data = call("GET", "/api/me", token=fresh_token)
st = data.get("user", {}).get("settings", {})
check("默认白 → 未自定义用户 wallpaper=white", st.get("wallpaper") == "white", st)
check("默认白 → 未自定义用户 themeMode=0(亮)", st.get("themeMode") == 0, st)

# 2. 默认黑 → 未自定义用户 themeMode=1
set_default("black")
ok, _, data = call("GET", "/api/me", token=fresh_token)
st = data.get("user", {}).get("settings", {})
check("默认黑 → 未自定义用户 wallpaper=black", st.get("wallpaper") == "black", st)
check("默认黑 → 未自定义用户 themeMode=1(暗)", st.get("themeMode") == 1, st)

# 3. 自定义用户不被带跑
ok, _, data = call("GET", "/api/me", token=custom_token)
st = data.get("user", {}).get("settings", {})
check("自定义用户壁纸保持 cream", st.get("wallpaper") == "cream", st)
check("自定义用户 themeMode 保持 1", st.get("themeMode") == 1, st)

# 4. 本人改过 themeMode(亮) 但没选过壁纸：默认黑不应把他拉回暗
with SessionLocal() as db:
    reset_user(db, fresh.id, theme_mode=0)  # 本人手动选亮色
set_default("black")
ok, _, data = call("GET", "/api/me", token=fresh_token)
st = data.get("user", {}).get("settings", {})
check("本人锁定亮色不被默认黑拉回", st.get("themeMode") == 0, st)

# 5. meta 暴露默认壁纸
ok, _, meta = call("GET", "/api/meta")
check("meta.defaultWallpaper=black", meta.get("defaultWallpaper") == "black", meta.get("defaultWallpaper"))

# 恢复 + 把跟随用户复位
set_default("sakura")
with SessionLocal() as db:
    reset_user(db, fresh.id)
    reset_user(db, custom_id)


print("\n=== UI 层（无头 Chrome）===")
import base64
import subprocess
import tempfile
import time
import websocket

CHROME = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
CDP_PORT = 9496


def launch_cdp(cookie_value=None):
    profile = tempfile.mkdtemp(prefix="cdp_dwp_")
    proc = subprocess.Popen(
        [CHROME, "--headless=new", f"--remote-debugging-port={CDP_PORT}",
         f"--user-data-dir={profile}", "--no-first-run", "--window-size=1280,900", "about:blank"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    target = None
    for _ in range(60):
        try:
            pages = [t for t in json.load(
                urllib.request.urlopen(f"http://127.0.0.1:{CDP_PORT}/json/list", timeout=2)
            ) if t.get("type") == "page"]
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
            msg = json.loads(ws.recv())
            if msg.get("id") == seq[0]:
                return msg.get("result", {})

    def js(expr):
        r = send("Runtime.evaluate", expression=expr, returnByValue=True, awaitPromise=True, userGesture=True)
        return r["result"].get("value")

    send("Page.enable")
    send("Runtime.enable")
    if cookie_value:
        send("Network.setCookie", name=COOKIE, value=cookie_value, domain="127.0.0.1", path="/", httpOnly=True)
    return proc, ws, js, send


def appearance(js):
    return js("""(() => ({
      theme: document.documentElement.dataset.theme,
      wallpaper: document.documentElement.dataset.wallpaper,
    }))()""")


# 登录页：默认白 → 应为亮色白底
set_default("white")
proc, ws, js, send = launch_cdp()
send("Page.navigate", url=f"{BASE}/")
for _ in range(80):
    if js("!!document.querySelector('#auth-root') && !document.querySelector('#boot:not([hidden])')"):
        break
    time.sleep(0.25)
time.sleep(0.6)
st = appearance(js)
check("登录页默认白 → data-theme=light", st.get("theme") == "light", st)
check("登录页默认白 → data-wallpaper=white", st.get("wallpaper") == "white", st)
proc.terminate()
ws.close()

# 登录页：默认黑 → 应为暗色黑底
set_default("black")
proc, ws, js, send = launch_cdp()
send("Page.navigate", url=f"{BASE}/")
for _ in range(80):
    if js("!!document.querySelector('#auth-root') && !document.querySelector('#boot:not([hidden])')"):
        break
    time.sleep(0.25)
time.sleep(0.6)
st = appearance(js)
check("登录页默认黑 → data-theme=dark", st.get("theme") == "dark", st)
check("登录页默认黑 → data-wallpaper=black", st.get("wallpaper") == "black", st)
proc.terminate()
ws.close()

# 登录后：未自定义用户，默认白 → 亮色白底
set_default("white")
proc, ws, js, send = launch_cdp(fresh_token)
send("Page.navigate", url=f"{BASE}/#/files")
for _ in range(80):
    if js("!!document.querySelector('#view-root') && !document.querySelector('#boot:not([hidden])')"):
        break
    time.sleep(0.25)
time.sleep(0.8)
st = appearance(js)
check("登录后默认白 → data-theme=light", st.get("theme") == "light", st)
check("登录后默认白 → data-wallpaper=white", st.get("wallpaper") == "white", st)
proc.terminate()
ws.close()

set_default("sakura")
with SessionLocal() as db:
    reset_user(db, fresh.id)
    reset_user(db, custom_id)

print(f"\n通过 {PASS} 项" + (f"，失败 {len(FAIL)} 项: {FAIL}" if FAIL else "，全部通过 ✅"))
sys.exit(1 if FAIL else 0)
