# steam-heat-radar —— 采集 + 出榜一体镜像
#
# 只装 Python 运行时；data/ 不打包进镜像，数据库与调度配置全部走 bind mount，
# 容器重建 / 升级不丢历史样本，宿主机直接拷贝 data/steam_radar.db 即可备份。
FROM python:3.11-slim

# 调度按北京时间判断「到点没有」，容器默认 UTC 会让定时整体偏 8 小时。
# tzdata 是为了让 datetime 的本地时间也准确，避免只改环境变量却读不到区表。
ENV TZ=Asia/Shanghai \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple \
    PIP_TRUSTED_HOST=pypi.tuna.tsinghua.edu.cn

RUN apt-get update \
    && apt-get install -y --no-install-recommends tzdata ca-certificates \
    && ln -snf /usr/share/zoneinfo/$TZ /etc/localtime \
    && echo $TZ > /etc/timezone \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY *.py ./
COPY static/ ./static/

RUN mkdir -p /app/data

EXPOSE 8766

# 容器内必须监听 0.0.0.0：默认 127.0.0.1 时宿主机端口映射不进来
CMD ["uvicorn", "server:app", "--host", "0.0.0.0", "--port", "8766"]