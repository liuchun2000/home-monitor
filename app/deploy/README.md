# camwatch 一键部署（Docker Compose）

> 完整功能现状、部署选项与运维说明见 [`../docs/OVERVIEW_AND_DEPLOY.md`](../docs/OVERVIEW_AND_DEPLOY.md)（现行口径）。本文只保留 Compose 速查；二次开发的包安装与组件扩展接缝见 [`../README.md`](../README.md) 与 [`../docs/OVERVIEW_AND_DEPLOY.md` §6.1](../docs/OVERVIEW_AND_DEPLOY.md#61-安装)。

三步把 camwatch 跑起来：应用 + 媒体网关 + Ollama VLM（+ 可选 MQTT）。

## 三步

```bash
cd app
cp deploy/.env.deploy.example .env        # 1) 复制配置，按需改端口/令牌/模型
docker compose -f deploy/docker-compose.yml --env-file .env up -d --build   # 2) 启动
# 3) 浏览器打开：http://127.0.0.1:8080     （局域网访问见下文安全边界）
```

首次启动会构建镜像并拉取 `qwen2.5vl:7b`（`ollama-init` 一次性容器），体积较大、耗时较长；之后重启无需重复。查看进度与日志：

```bash
docker compose -f deploy/docker-compose.yml --env-file .env logs -f camwatch ollama-init
```

## 服务与端口

| 服务 | 作用 | 宿主机端口 |
|---|---|---|
| `camwatch` | 应用 + 管理界面（含事件片段录像，镜像内已装 ffmpeg） | `${CAMWATCH_PORT:-8080}` → 8080 |
| `mediamtx` | RTSP 媒体网关 + HLS 实时预览（`mediamtx.yml` 已开 `hls: yes`） | 8554（RTSP）、8888（HLS） |
| `ollama` | VLM 推理服务 | 11434（可选调试） |
| `emqx` | 可选 MQTT broker（`--profile mqtt`） | 1883、18083 |
| `ollama-init` | 一次性拉取 VLM 模型 | 无 |

容器入口会以 root 准备 `/app/data` 子目录并 `chown` 给 `camwatch`（uid 10001）后降权运行；启动前等待 Ollama（`CAMWATCH_WAIT_OLLAMA=1`）并执行 `--check`（`CAMWATCH_ENTRYPOINT_CHECK=1`，失败不阻塞启动）。健康检查请求 `http://127.0.0.1:8080/api/health`（该端点免登录放行）；需要脚本访问时可设置 `CAMWATCH_API_TOKEN` 并使用 Bearer 头。

## 数据持久化

宿主机 `app/data/` 挂载到容器内 `/app/data`，重建容器不丢：

- `camwatch.db` — 配置/事件/标注/漏报/看板/冷却（SQLite schema v3）
- `evidence/` — 事件证据图
- `clips/` — 事件触发前后录像片段（默认保留 7 天 / 10GB，最旧优先清理；删除事件/摄像头同步清理）
- `known_faces/` — 家人人脸库
- `models/` — YOLO/姿态权重（首次推理自动下载到此目录；离线环境提前放入 `yolov8n.pt`、`yolov8n-pose.pt`）
- `recordings/` — MediaMTX 录像目录（默认 `record: no`，需要连续录像时自行开启并设保留时长）
- `ollama/` — Ollama 模型文件

## 功能开关（`.env` / `.env.deploy.example`）

- 事件片段录像：默认 `CAMWATCH_CLIPS_ENABLED=1`（镜像已装 ffmpeg；不可用时自动停用，不影响主链路）
- 实时预览：默认 `CAMWATCH_PREVIEW_MODE=auto`（优先 HLS，失败回退 `/api/cameras/{id}/snapshot` 快照轮询）；可设 `hls` 或 `snapshot`
- 陌生人家人库比对：需在镜像内额外安装 `insightface==0.7.3` + `onnxruntime==1.20.1`；未安装时自动退回纯 VLM，并在 `/api/health` 标明 `face_ready=false`
- 跨帧身份跟踪：默认关，`CAMWATCH_TRACK_ENABLED=0`，可按摄像头三态覆盖
- 通知策略：摄像头级 `notify_policy` 或全局 `CAMWATCH_NOTIFY_DEDUP_S` / `CAMWATCH_NOTIFY_SUMMARY`（默认不去重）

## 启用 MQTT 通知（可选）

编辑 `.env`：

```
CAMWATCH_MQTT_ENABLED=1
CAMWATCH_MQTT_HOST=emqx
CAMWATCH_MQTT_PORT=1883
```

然后带上 `mqtt` profile 启动：

```bash
docker compose -f deploy/docker-compose.yml --env-file .env --profile mqtt up -d
```

事件发布到 `<CAMWATCH_MQTT_TOPIC_PREFIX>/<camera_id>/<incident_type>`（默认前缀 `camwatch/incident`），payload 为完整 Incident JSON 并带 `timezone`。

## 安全边界（务必阅读）

- 当前版本内置**单管理员登录鉴权**（默认 `admin/admin`，首次登录强制改密；HttpOnly 会话 Cookie + CSRF 令牌；可选服务级 Bearer 令牌），但**无多角色权限/HTTPS**；**不要把 8080 直接暴露到公网**，建议只在内网或 VPN 后使用。
- 首次打开管理页（未登录会自动跳转到 `/login` 独立登录页）用 `admin/admin` 登录并立即修改密码；脚本/健康检查可设置 `CAMWATCH_API_TOKEN` 后用 `Authorization: Bearer <token>` 调用。
- 注意 MediaMTX 的 HLS(8888) / RTSP(8554) 默认匿名可读，仅限可信局域网，必要时按 `docs/MEDIAMTX_GUIDE.md` 收紧认证。
- RTSP 凭据可能明文保存在 `.env` / 数据库 `pull_url` 中，注意文件权限与备份保护。
- `emqx` 默认账号 `admin/public` 仅用于本地调试，启用后请修改密码或关闭 18083 端口。
- GPU：安装 nvidia-container-toolkit 后取消 `docker-compose.yml` 中 `ollama.deploy.resources` 注释；camwatch 镜像默认未配置 GPU 资源预留。

## 常见问题

- **首次启动很慢**：`ollama-init` 正在拉模型，属正常；可在日志确认进度。
- **VLM 不可用**：确认 `ollama` 容器已运行且模型已拉完；`/api/health` 的 `vlm_reachable`/`vlm_error` 会提示。
- **宿主机数据目录权限**：入口脚本会以 root 先 chown `/app/data` 再降权到 `camwatch`（uid 10001）；若使用 rootless Docker 仍报权限错误，调整宿主机 `app/data` 属主为 10001 或临时以 root 运行。
- **端口冲突**：改 `.env` 的 `CAMWATCH_PORT`（以及需要的 8554/8888/11434 映射）。
- **没有实时画面**：确认 `mediamtx` 的 8888 端口可达或保持 `CAMWATCH_PREVIEW_MODE=auto`/`snapshot`；HLS 不可用时应自动回退快照轮询。
