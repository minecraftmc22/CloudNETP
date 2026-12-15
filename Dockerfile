# syntax=docker/dockerfile:1

# CloudNETP 运行镜像：只带 Python 与运行期依赖，代码直接进镜像；
# 数据库与上传内容统一落在 /data（宿主机挂一个目录进来即可持久化）。
# 固定到 trixie（当前 stable）而不是浮动的 slim：Debian 版本可预期，
# 构建时再做一次安全升级，把 base image 发布后新出的 CVE 修复装进来。
FROM python:3.12-slim-trixie

# 构建期可换源：默认阿里云，海外构建可传 --build-arg PIP_INDEX_URL=https://pypi.org/simple
ARG PIP_INDEX_URL=https://mirrors.aliyun.com/pypi/simple/

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    DEBIAN_FRONTEND=noninteractive \
    TZ=Asia/Shanghai

# 1) 先把 base image 自带的 Debian 包升到安全仓库里的最新版（glibc / openssl /
#    perl / tar 等 CVE 由 Debian 安全更新修复；dist-upgrade 才能装上需要连带
#    依赖变更的包）。2) 只装运行期确实需要的 ca-certificates / tzdata。
#    policy-rc.d 让升级过程中不要尝试启动 systemd 服务。
RUN printf '#!/bin/sh\nexit 101\n' > /usr/sbin/policy-rc.d \
    && chmod +x /usr/sbin/policy-rc.d \
    && apt-get update \
    && apt-get -y dist-upgrade -o Dpkg::Options::="--force-confold" \
    && apt-get install -y --no-install-recommends ca-certificates tzdata \
    && rm -f /usr/sbin/policy-rc.d \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# 依赖单独一层：requirements.txt 没变时重建不会重新装包。
# pip / setuptools / wheel 先升到最新（base image 里的旧 setuptools 会被扫描出
# CVE-2025-47273 等）；装完运行期依赖后把 setuptools / wheel 卸掉——应用不 import
# pkg_resources，留着只会增加扫描面和镜像体积。
COPY requirements.txt ./
RUN python -m pip install --upgrade pip setuptools wheel --index-url "$PIP_INDEX_URL" \
    && python -m pip install -r requirements.txt --index-url "$PIP_INDEX_URL" \
    && python -m pip uninstall -y setuptools wheel

COPY . .

# 数据目录与软链接
# - SQLite 默认连接串是 sqlite:///./dev.db（相对工作目录），STORAGE_DIR 留空时是 ./storage，
#   在这里把两者指到 /data，.env 不用为容器改任何一行也能持久化；
# - /data 在镜像里先建好并 chown，命名卷首次创建时会继承这个属主。
RUN useradd --uid 10001 --user-group --create-home --home-dir /home/cloudnetp cloudnetp \
    && mkdir -p /data/storage \
    && rm -f /app/dev.db /app/dev.db-wal /app/dev.db-shm \
    && ln -sfn /data/dev.db /app/dev.db \
    && rm -rf /app/storage \
    && ln -sfn /data/storage /app/storage \
    && chown -R cloudnetp:cloudnetp /app /data /home/cloudnetp

USER cloudnetp

# 实际端口由 .env 的 PORT / ADMIN_PORT 决定（默认 8123 / 8124），这里只是声明
EXPOSE 8123 8124
VOLUME ["/data"]

# 不是 root 也别让容器空跑：接口能应答才算活
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import os,urllib.request; urllib.request.urlopen('http://127.0.0.1:%s/api/version' % os.environ.get('PORT', '8123'), timeout=4)"

CMD ["python", "run.py", "--split"]
