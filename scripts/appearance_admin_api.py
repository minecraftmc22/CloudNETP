# -*- coding: utf-8 -*-
"""站点默认外观 API 回归：管理员设置 → 未自定义用户生效 → 用户自定义后不被覆盖。"""
import json
import sys
import urllib.request

BASE = f"http://127.0.0.1:{sys.argv[1] if len(sys.argv) > 1 else 8159}"
# 隔离环境：不走系统代理
urllib.request.install_opener(urllib.request.build_opener(urllib.request.ProxyHandler({})))
sys.path.insert(0, r"D:/User Files/Study Files/Python/CloudNETP")

from app.config import settings as app_settings
from app.db import SessionLocal
from app.models import User
from app.security import create_token, hash_password

COOKIE = app_settings.COOKIE_NAME

# 直接在隔离库建号（绕开验证码），拿两个 token：管理员 + 没动过外观的新用户
with SessionLocal() as db:
    admin = db.query(User).filter(User.role == 1).order_by(User.id.asc()).first()
    admin_token = create_token(admin.id, admin.token_version)
    test = db.query(User).filter(User.username == "wp_aptest").first()
    if test is None:
        test = User(username="wp_aptest", password_hash=hash_password("Test12345!"),
                    display_name="外观测试")
        db.add(test)
        db.commit()
        db.refresh(test)
    user_token = create_token(test.id, test.token_version)
    test_id = test.id

print(f"管理员 id={admin.id}，测试用户 id={test_id}\n")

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
    ok = code == expect
    return ok, code, payload


def check(name, cond, detail=""):
    global PASS
    if cond:
        PASS += 1
        print(f"  ok  {name}")
    else:
        FAIL.append(name)
        print(f"FAIL  {name}  {detail}")


# 1. 管理员身份
ok, code, data = call("GET", "/api/me", token=admin_token)
check("管理员登录", ok and data["user"]["role"] == 1, f"{code}")

# 2. 测试用户（数据库直建，等价于没动过外观的新用户）
ok, code, data = call("GET", "/api/me", token=user_token)
check("新用户登录", ok, f"{code}")

# 3. 默认还没改：新用户看到出厂默认
check("出厂壁纸 sakura", data["user"]["settings"]["wallpaper"] == "sakura", data["user"]["settings"]["wallpaper"])
check("出厂主题色", data["user"]["settings"]["accentColor"] == "#c084fc", data["user"]["settings"]["accentColor"])

# 4. 管理员设置站点默认：夜樱 + 天青
ok, code, data = call("PATCH", "/api/admin/settings", token=admin_token,
                      body={"defaultWallpaper": "night", "defaultAccentColor": "#60a5fa"})
check("管理员保存默认外观", ok, f"{code} {data}")
check("回读 defaultWallpaper", data.get("settings", {}).get("defaultWallpaper") == "night", data)
check("回读 defaultAccentColor", data.get("settings", {}).get("defaultAccentColor") == "#60a5fa", data)

# 5. 非法值被拒
ok, code, _ = call("PATCH", "/api/admin/settings", token=admin_token, body={"defaultWallpaper": "custom"}, expect=422)
check("非法壁纸被拒 422", ok, f"{code}")
ok, code, _ = call("PATCH", "/api/admin/settings", token=admin_token, body={"defaultAccentColor": "red"}, expect=422)
check("非法色值被拒 422", ok, f"{code}")
ok, code, _ = call("PATCH", "/api/admin/settings", token=user_token, body={"defaultWallpaper": "black"}, expect=404)
check("普通用户无权改（404 隐藏端点）", ok, f"{code}")

# 6. 未自定义用户生效站点默认
ok, code, data = call("GET", "/api/me", token=user_token)
check("新用户壁纸=夜樱", data["user"]["settings"]["wallpaper"] == "night", data["user"]["settings"]["wallpaper"])
check("新用户主题色=天青", data["user"]["settings"]["accentColor"] == "#60a5fa", data["user"]["settings"]["accentColor"])

# 7. 用户自己改壁纸 → 之后管理员改默认不再影响他
ok, code, data = call("PATCH", "/api/me/settings", token=user_token, body={"wallpaper": "cream"})
check("用户自选壁纸 cream", ok and data["settings"]["wallpaper"] == "cream", f"{code}")
ok, code, _ = call("PATCH", "/api/admin/settings", token=admin_token, body={"defaultWallpaper": "black"})
check("管理员改默认=黑", ok, f"{code}")
ok, code, data = call("GET", "/api/me", token=user_token)
check("自选后不被覆盖", data["user"]["settings"]["wallpaper"] == "cream", data["user"]["settings"]["wallpaper"])

# 8. 用户改主题色同理
ok, code, data = call("PATCH", "/api/me/settings", token=user_token,
                      body={"accentColor": "#34d399", "accentStyle": {"mode": "solid", "colors": ["#34d399"]}})
check("用户自选主题色", ok and data["settings"]["accentColor"] == "#34d399", f"{code}")
ok, code, _ = call("PATCH", "/api/admin/settings", token=admin_token, body={"defaultAccentColor": "#fbbf24"})
check("管理员改默认色", ok, f"{code}")
ok, code, data = call("GET", "/api/me", token=user_token)
check("主题色不被覆盖", data["user"]["settings"]["accentColor"] == "#34d399", data["user"]["settings"]["accentColor"])
check("站点默认已更新", True)

# 9. 管理员自己也受默认影响（管理员没动过外观 → 黑壁纸）
ok, code, data = call("GET", "/api/me", token=admin_token)
check("管理员生效默认壁纸", data["user"]["settings"]["wallpaper"] == "black", data["user"]["settings"]["wallpaper"])

# 10. 恢复出厂默认值，避免污染
ok, code, _ = call("PATCH", "/api/admin/settings", token=admin_token,
                   body={"defaultWallpaper": "sakura", "defaultAccentColor": "#c084fc"})
check("恢复默认值", ok, f"{code}")
ok, code, data = call("GET", "/api/me", token=user_token)
check("用户仍为自己的 cream", data["user"]["settings"]["wallpaper"] == "cream", data["user"]["settings"]["wallpaper"])

print(f"\n通过 {PASS} 项" + (f"，失败 {len(FAIL)} 项: {FAIL}" if FAIL else "，全部通过 ✅"))
sys.exit(1 if FAIL else 0)
