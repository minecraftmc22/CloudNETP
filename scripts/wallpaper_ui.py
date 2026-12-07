# -*- coding: utf-8 -*-
"""壁纸回归：六档预设的预览缩略图 + 实际背景 + 主题锁定。

用法：python scripts/wallpaper_ui.py 8157
"""
from __future__ import annotations

import base64
import json
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

import websocket

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
urllib.request.install_opener(urllib.request.build_opener(urllib.request.ProxyHandler({})))

from app.config import settings  # noqa: E402
from app.db import SessionLocal  # noqa: E402
from app.models import User, UserSetting  # noqa: E402
from app.security import create_token  # noqa: E402

PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 8157
BASE = f"http://127.0.0.1:{PORT}"
CHROME = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
OUT = Path(tempfile.gettempdir()) / "cloudnetp_shots"
OUT.mkdir(exist_ok=True)

CHECKS: list[tuple[bool, str]] = []


def check(ok: bool, msg: str) -> None:
    CHECKS.append((bool(ok), msg))
    print(("  PASS " if ok else "  FAIL ") + msg)


# 期望：亮色/暗色主题下每档壁纸的实际底色特征，以及预览块是否一致
CASES = [
    # id, name, 先点的主题模式, 期望主题, 背景应含, 预览应含
    ("sakura", "樱雾", 1, "dark", "rgb(21, 15, 33)", "21, 15, 33"),
    ("night", "夜樱", 0, "dark", "rgb(11, 7, 22)", "11, 7, 22"),
    ("cream", "奶油", 1, "light", "rgb(255, 250, 242)", "255, 250, 242"),
    ("plain", "素色", 1, "dark", "rgb(21, 15, 33)", "21, 15, 33"),
    # 黑/白跟随主题模式渲染：点「黑」把模式带到暗色、点「白」带到亮色，
    # 所以无论先点哪个模式，选完的主题都是固定的
    ("black", "黑", 0, "dark", "rgb(5, 5, 8)", "5, 5, 8"),
    ("white", "白", 1, "light", "rgb(255, 255, 255)", "255, 255, 255"),
]


def main() -> None:
    with SessionLocal() as db:
        admin = db.query(User).filter(User.role == 1).order_by(User.id.asc()).first()
        token = create_token(admin.id, admin.token_version)
        row = db.get(UserSetting, admin.id)
        backup = (row.wallpaper, row.theme_mode) if row else ("sakura", 2)

    profile = Path(tempfile.mkdtemp(prefix="cdp_wpui_"))
    proc = subprocess.Popen(
        [CHROME, "--headless=new", "--remote-debugging-port=9486",
         f"--user-data-dir={profile}", "--no-first-run", "--hide-scrollbars",
         "--window-size=1280,900", "about:blank"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        target = None
        for _ in range(60):
            try:
                pages = [t for t in json.load(urllib.request.urlopen(
                    "http://127.0.0.1:9486/json/list", timeout=2)) if t.get("type") == "page"]
                if pages:
                    target = pages[0]
                    break
            except Exception:
                time.sleep(0.4)
        assert target, "无法连接 Chrome CDP"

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
            res = send("Runtime.evaluate", expression=expr, returnByValue=True, awaitPromise=True,
                       userGesture=True)
            return res["result"].get("value")

        def shot(name):
            res = send("Page.captureScreenshot", format="png")
            (OUT / name).write_bytes(base64.b64decode(res["data"]))
            print("截图", OUT / name)

        def wait_for(expr, timeout=30):
            end = time.time() + timeout
            while time.time() < end:
                if js(expr):
                    return True
                time.sleep(0.3)
            return False

        send("Page.enable")
        send("Runtime.enable")
        send("Network.setCookie", name=settings.COOKIE_NAME, value=token,
             domain="127.0.0.1", path="/", httpOnly=True)
        send("Page.addScriptToEvaluateOnNewDocument",
             source="window.__errs=[];addEventListener('error',e=>window.__errs.push(String(e.message)));")
        send("Emulation.setDeviceMetricsOverride", width=1280, height=900, deviceScaleFactor=1, mobile=False)
        send("Page.navigate", url=f"{BASE}/#/settings")
        assert wait_for("!!document.querySelector('.wallpaper-row')", 30), "壁纸行没渲染"
        time.sleep(1.0)

        # 六档都在
        ids = js("[...document.querySelectorAll('.wallpaper-opt')].map(b=>b.dataset.wallpaper)")
        check(ids == ["sakura", "night", "cream", "plain", "black", "white", "custom"],
              f"壁纸档位齐全（含黑/白）: {ids}")

        # 素色不再有那个像坏图的 X
        check(js("!document.querySelector('.wp-plain svg')") is True, "素色缩略图没有多余的 X 图标")

        for wp_id, name, mode, exp_theme, bg_hint, prev_hint in CASES:
            # 先切回樱雾解锁主题模式，再设模式，最后选目标壁纸
            js("document.querySelector('.wallpaper-opt[data-wallpaper=\"sakura\"]')?.click()")
            time.sleep(0.4)
            js(f"document.querySelector('[data-mode=\"{mode}\"]')?.click()")
            time.sleep(0.5)
            js(f"document.querySelector('.wallpaper-opt[data-wallpaper=\"{wp_id}\"]')?.click()")
            time.sleep(1.0)
            info = js("""(() => {
              const cs = getComputedStyle(document.querySelector('.backdrop'));
              const tile = document.querySelector('.wallpaper-opt[data-wallpaper="%s"]');
              const ts = getComputedStyle(tile);
              return {
                theme: document.documentElement.dataset.theme,
                wp: document.documentElement.dataset.wallpaper,
                bg: cs.backgroundImage + '|' + cs.backgroundColor,
                tile: ts.backgroundImage + '|' + ts.backgroundColor,
                locked: document.querySelector('[data-theme-seg]').classList.contains('is-locked'),
                disabled: [...document.querySelectorAll('[data-mode]')].every(b => b.disabled),
                desc: document.querySelector('[data-theme-mode-desc]').textContent.trim(),
              };
            })()""" % wp_id)
            check(info["theme"] == exp_theme, f"{name}: 界面主题应为 {exp_theme}，实际 {info['theme']}")
            check(bg_hint in info["bg"], f"{name}: 背景应含 {bg_hint}，实际 {info['bg'][:90]}")
            check(prev_hint in info["tile"], f"{name}: 缩略图应含 {prev_hint}，实际 {info['tile'][:90]}")
            if wp_id in ("night", "cream"):
                check(info["locked"] and info["disabled"], f"{name}: 主题模式应锁定禁用")
                # 断言不绑定语言：中文提示含「固定」，英文提示含 "stays"
                check("固定" in info["desc"] or "stays" in info["desc"], f"{name}: 说明文案应提示固定明暗 —— {info['desc']}")
            elif wp_id in ("black", "white"):
                # 黑/白跟随主题模式，按钮保持可选；说明文案提示联动
                check(not info["locked"] and not info["disabled"], f"{name}: 主题模式应可选")
                check("跟随" in info["desc"] or "follows" in info["desc"], f"{name}: 说明文案应提示黑白联动 —— {info['desc']}")
            else:
                check(not info["locked"] and not info["disabled"], f"{name}: 主题模式应可选")

        # 黑/白镜像：暗色→黑底、亮色→白底，模式切过来壁纸自动互换，格子高亮跟着生效档走
        TILE_ACTIVE = """(() => {
          const a = document.querySelector('.wallpaper-opt.is-active');
          return { theme: document.documentElement.dataset.theme,
                   wp: document.documentElement.dataset.wallpaper,
                   active: a ? a.dataset.wallpaper : null };
        })()"""
        js("document.querySelector('.wallpaper-opt[data-wallpaper=\"black\"]')?.click()")
        time.sleep(1.0)
        st = js(TILE_ACTIVE)
        check(st["theme"] == "dark" and st["wp"] == "black" and st["active"] == "black", f"选黑→暗色黑底 {st}")
        js("document.querySelector('[data-mode=\"0\"]')?.click()")
        time.sleep(1.0)
        st = js(TILE_ACTIVE)
        check(st["theme"] == "light" and st["wp"] == "white" and st["active"] == "white", f"切亮色→自动变白 {st}")
        js("document.querySelector('[data-mode=\"1\"]')?.click()")
        time.sleep(1.0)
        st = js(TILE_ACTIVE)
        check(st["theme"] == "dark" and st["wp"] == "black" and st["active"] == "black", f"切暗色→自动变黑 {st}")

        # 换回樱雾后主题按钮恢复，且跟着原来的模式走
        js("document.querySelector('.wallpaper-opt[data-wallpaper=\"sakura\"]')?.click()")
        js("document.querySelector('[data-mode=\"0\"]')?.click()")
        time.sleep(1.0)
        check(js("document.documentElement.dataset.theme") == "light", "换回樱雾后可切回亮色")
        check(js("!document.querySelector('[data-theme-seg]').classList.contains('is-locked')") is True,
              "换回樱雾后主题模式解锁")

        # 主界面实拍：黑 / 白
        for wp_id, name in (("black", "黑"), ("white", "白")):
            js(f"document.querySelector('.wallpaper-opt[data-wallpaper=\"{wp_id}\"]')?.click()")
            time.sleep(0.8)
            js("location.hash='#/files'")
            time.sleep(1.5)
            shot(f"wp_files_{wp_id}.png")
            js("location.hash='#/settings'")
            time.sleep(1.0)

        # 壁纸行整体截图（暗 / 亮各一张）
        for mode, mname in ((1, "dark"), (0, "light")):
            js("document.querySelector('.wallpaper-opt[data-wallpaper=\"sakura\"]')?.click()")
            time.sleep(0.4)
            js(f"document.querySelector('[data-mode=\"{mode}\"]')?.click()")
            time.sleep(0.8)
            js("""(() => {
              const r = document.querySelector('.wallpaper-row').getBoundingClientRect();
              window.scrollTo(0, Math.max(0, r.top + window.scrollY - 260));
              return true;
            })()""")
            time.sleep(0.5)
            shot(f"wp_row2_{mname}.png")
            print(mname, "行宽:", js("Math.round(document.querySelector('.wallpaper-row').getBoundingClientRect().width)"),
                  "溢出:", js("""(() => {
                    const row = document.querySelector('.wallpaper-row');
                    const card = row.closest('.settings');
                    return Math.round(row.getBoundingClientRect().right - card.getBoundingClientRect().right);
                  })()"""))

        # 手机
        send("Emulation.setDeviceMetricsOverride", width=390, height=844, deviceScaleFactor=2, mobile=False)
        send("Page.navigate", url=f"{BASE}/#/settings")
        wait_for("!!document.querySelector('.wallpaper-row')", 30)
        time.sleep(1.2)
        js("""(() => {
          const r = document.querySelector('.wallpaper-row').getBoundingClientRect();
          window.scrollTo(0, Math.max(0, r.top + window.scrollY - 200));
          return true;
        })()""")
        time.sleep(0.6)
        shot("wp_row2_mobile.png")
        m = js("""(() => {
          const row = document.querySelector('.wallpaper-row');
          const card = row.closest('.settings');
          return {overflow: Math.round(row.getBoundingClientRect().right - card.getBoundingClientRect().right),
                  bodyOverflow: document.body.scrollWidth - innerWidth,
                  tiles: [...row.querySelectorAll('.wallpaper-opt')].length};
        })()""")
        print("手机:", json.dumps(m, ensure_ascii=False))
        check(m["overflow"] <= 0, f"手机壁纸行不溢出（{m['overflow']}px）")
        check(m["bodyOverflow"] <= 0, f"手机页面无横向滚动（{m['bodyOverflow']}px）")

        errs = js("window.__errs")
        check(not errs, f"无 JS 报错 {errs}")
        ws.close()
    finally:
        proc.terminate()
        with SessionLocal() as db:
            row = db.get(UserSetting, admin.id)
            if row:
                row.wallpaper, row.theme_mode = backup
                db.commit()

    ok = sum(1 for c, _ in CHECKS if c)
    print(f"\n{ok}/{len(CHECKS)} 通过")
    for c, msg in CHECKS:
        if not c:
            print("  ! ", msg)
    sys.exit(0 if ok == len(CHECKS) else 1)


if __name__ == "__main__":
    main()
