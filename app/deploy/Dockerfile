# camwatch 应用镜像（一键部署用）
#
# 构建上下文是 app/ 目录：
#   docker build -t camwatch -f deploy/Dockerfile .
# 或直接用 deploy/docker-compose.yml 的 build 段。
#
# 设计取舍：
#   - 不把权重烤进镜像：VLM 由 compose 里的 ollama 服务拉取；YOLO/姿态权重放挂载的
#     /app/data/models（首次推理时 ultralytics 自动下载到该目录，重建容器不丢）。
#   - 容器以 root 启动入口脚本，入口把 /app/data 交给 camwatch 用户后 gosu 降权运行。
#   - 仅装运行必需的系统库：ffmpeg（推流/事件录像后续会用到）、libgl1/libglib2.0-0（OpenCV）。
FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
        ffmpeg \
        bash \
        curl \
        ca-certificates \
        gosu \
        libgl1 \
        libglib2.0-0 \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY . /app

# 运行用户（入口脚本以 root 启动后会 gosu 到该用户；不设 USER 以便入口能 chown 挂载目录）
RUN useradd --create-home --uid 10001 camwatch \
    && mkdir -p /app/data \
    && chown -R camwatch:camwatch /app

# 容器内默认监听 0.0.0.0（宿主机映射由 compose 控制；默认只映射本机端口）
ENV CAMWATCH_HOST=0.0.0.0 \
    CAMWATCH_PORT=8080 \
    CAMWATCH_DB=/app/data/camwatch.db \
    CAMWATCH_EVIDENCE_DIR=/app/data/evidence

EXPOSE 8080

ENTRYPOINT ["/app/deploy/entrypoint.sh"]
