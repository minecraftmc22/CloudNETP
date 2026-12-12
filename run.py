"""启动入口：python run.py

监听地址、端口、对外站点地址、SSL 证书全部由项目根目录的 .env 控制，例如：

    HOST=0.0.0.0            # 0.0.0.0 允许局域网/公网访问，127.0.0.1 只允许本机
    PORT=8123
    ADMIN_PORT=8124         # 管理后台独立端口；填 0 或与 PORT 相同 = 不分离
    SITE_URL=https://pan.example.com   # 分享链接/WebDAV 地址用这个域名
    SSL_CERTFILE=D:/certs/fullchain.pem
    SSL_KEYFILE=D:/certs/privkey.pem
    RELOAD=false            # 开发时 true 可热重载

默认会**同时**启动两个端口：主站（网盘 / 分享 / WebDAV）与管理后台。
两个实例共用同一个数据库与存储目录，区别只在暴露的路由：
前台不挂 /api/admin/*（前缀直接 404），后台端口首页强制进 #/admin。

直接 `python -m uvicorn app.main:app` 只能用默认值且只有单端口，想改配置请用本脚本。
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import uvicorn

from app.config import settings


def _check_ssl() -> list[str]:
    """证书路径写错时给出明确提示，而不是启动到一半崩掉。"""
    problems: list[str] = []
    for label, raw in (
        ("SSL_CERTFILE", settings.SSL_CERTFILE),
        ("SSL_KEYFILE", settings.SSL_KEYFILE),
    ):
        if raw and not Path(raw).is_file():
            problems.append(f"{label} 指向的文件不存在：{raw}")
    if bool(settings.SSL_CERTFILE) != bool(settings.SSL_KEYFILE):
        problems.append("SSL_CERTFILE / SSL_KEYFILE 必须同时配置")
    return problems


def _uvicorn_config(target: str, port: int) -> uvicorn.Config:
    return uvicorn.Config(
        target,
        host=settings.HOST,
        port=port,
        proxy_headers=settings.TRUST_PROXY,
        forwarded_allow_ips=settings.TRUSTED_PROXIES if settings.TRUST_PROXY else None,
        ssl_certfile=settings.SSL_CERTFILE or None,
        ssl_keyfile=settings.SSL_KEYFILE or None,
        ssl_keyfile_password=settings.SSL_KEYFILE_PASSWORD or None,
    )


def _serve_single(reload: bool) -> int:
    """不分端口：后台仍挂在主站上，走原来的单实例启动。"""
    uvicorn.run(
        "app.main:app",
        host=settings.HOST,
        port=settings.PORT,
        reload=reload,
        reload_dirs=["app", "static"] if reload else None,
        proxy_headers=settings.TRUST_PROXY,
        forwarded_allow_ips=settings.TRUSTED_PROXIES if settings.TRUST_PROXY else None,
        ssl_certfile=settings.SSL_CERTFILE or None,
        ssl_keyfile=settings.SSL_KEYFILE or None,
        ssl_keyfile_password=settings.SSL_KEYFILE_PASSWORD or None,
    )
    return 0


def _serve_dual_plain() -> int:
    """双端口、不热重载：主线程跑主站，后台端口跑在守护线程里。

    后台那个 Server 必须摘掉信号处理：Python 只允许主线程注册 signal handler，
    uvicorn 在子线程里装会直接抛 ValueError。Ctrl+C 由主站那个正常处理，
    进程退出时守护线程跟着结束。
    """
    back = uvicorn.Server(_uvicorn_config("app.main:admin_app", settings.ADMIN_PORT))
    back.install_signal_handlers = lambda: None  # type: ignore[method-assign]
    worker = threading.Thread(target=back.run, name=f"admin-port-{settings.ADMIN_PORT}", daemon=True)
    worker.start()

    front = uvicorn.Server(_uvicorn_config("app.main:app", settings.PORT))
    front.run()
    return 0


def _reload_argv(target: str, port: int) -> list[str]:
    argv = [
        sys.executable,
        "-m",
        "uvicorn",
        target,
        "--host",
        settings.HOST,
        "--port",
        str(port),
        "--reload",
        "--reload-dir",
        "app",
        "--reload-dir",
        "static",
    ]
    if settings.TRUST_PROXY:
        # 用等号形式：`--forwarded-allow-ips *` 里的星号在部分 shell 下会被
        # 展开成当前目录的文件名，uvicorn 会报「unexpected extra arguments」
        argv += ["--proxy-headers", f"--forwarded-allow-ips={settings.TRUSTED_PROXIES}"]
    if settings.SSL_CERTFILE:
        argv += ["--ssl-certfile", settings.SSL_CERTFILE]
    if settings.SSL_KEYFILE:
        argv += ["--ssl-keyfile", settings.SSL_KEYFILE]
    if settings.SSL_KEYFILE_PASSWORD:
        argv += ["--ssl-keyfile-password", settings.SSL_KEYFILE_PASSWORD]
    return argv


def _serve_dual_reload() -> int:
    """双端口 + 热重载：uvicorn 的 reload 只能看一个应用，所以拆成两个子进程。

    两个子进程各自带 WatchFiles 盯着 app/ 与 static/，改代码都会自动重启；
    主进程只负责看着它们，谁挂了就一起收摊，避免留下半个服务占着端口。
    """
    procs = [
        subprocess.Popen(_reload_argv("app.main:app", settings.PORT)),
        subprocess.Popen(_reload_argv("app.main:admin_app", settings.ADMIN_PORT)),
    ]
    try:
        while True:
            for proc in procs:
                code = proc.poll()
                if code is not None:
                    return code
            time.sleep(0.5)
    except KeyboardInterrupt:
        return 0
    finally:
        for proc in procs:
            if proc.poll() is None:
                proc.terminate()
        for proc in procs:
            try:
                proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                proc.kill()


def _apply_split_flag() -> None:
    """把「是否分离 + 后台端口」写进环境变量，供 reload 模式的两个子进程继承。

    端口值本身在 app.config 里算：显式 ADMIN_PORT 优先，其次启动参数 `--split`
    表示用 PORT+1，两者都没有就是单端口（后台留在主站）。
    带上 --split 的标准入口：start.bat / start.sh / Dockerfile。
    """
    if settings.admin_split:
        os.environ["ADMIN_PORT"] = str(settings.ADMIN_PORT)


def main(force_reload: bool = False) -> int:
    _apply_split_flag()
    problems = _check_ssl()
    if problems:
        for line in problems:
            print(f"[配置错误] {line}", file=sys.stderr)
        return 1

    print(f"CloudNETP {settings.VERSION}", flush=True)
    print(f"  主站      {settings.scheme}://{settings.HOST}:{settings.PORT}", flush=True)
    if settings.admin_split:
        print(f"  管理后台  {settings.scheme}://{settings.HOST}:{settings.ADMIN_PORT}", flush=True)
        print("            （前台不含 /api/admin/*，后台端口只允许管理员登录）", flush=True)
    else:
        print(
            f"  管理后台  与主站同端口（想分离就在 .env 里设 ADMIN_PORT={settings.PORT + 1}）",
            flush=True,
        )
    print(f"  对外地址  {settings.public_base}", flush=True)
    print(f"  WebDAV    {settings.public_base}/dav/", flush=True)
    print(f"  TLS       {'已启用（uvicorn 直出）' if settings.ssl_enabled else '未启用（可交给反向代理）'}", flush=True)
    if settings.SECRET_KEY_IS_EPHEMERAL:
        print("  警告      SECRET_KEY 未配置，重启后所有会话失效", flush=True)

    reload = force_reload or settings.RELOAD
    # 让子进程知道当前是 uvicorn 热重载模式：自动更新后靠 WatchFiles 重启，
    # 不要再额外拉起 restart_helper，否则会抢同一个端口。
    if reload:
        os.environ["CLOUDNETP_RELOAD"] = "1"

    if not settings.admin_split:
        # 单端口：沿用 uvicorn.run（reload 由它自己处理）
        return _serve_single(reload)
    if reload:
        return _serve_dual_reload()
    return _serve_dual_plain()


if __name__ == "__main__":
    raise SystemExit(main())
