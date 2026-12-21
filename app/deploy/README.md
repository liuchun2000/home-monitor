# camwatch 一键部署（Docker Compose）

三步把 camwatch 跑起来：应用 + 媒体网关 + VLM（+ 可选 MQTT）。

## 三步

```bash
cd app
cp deploy/.env.deploy.example .env        # 1) 复制配置，按需改端口/令牌
docker compose -f deploy/docker-compose.yml --env-file .env up -d --build   # 2) 启动
# 3) 浏览器打开：http://127.0.0.1:8080     （局域网访问见下文安全边界）
```

首次启动会构建镜像并拉取 `qwen2.5vl:7b`（`ollama-init` 一次性容器），体积较大、耗时较长；
之后重启无需重复。查看进度与日志：

```bash
docker compose -f deploy/docker-compose.yml logs -f camwatch ollama-init
```

## 服务与端口

| 服务 | 作用 | 宿主机端口 |
|---|---|---|
| `camwatch` | 应用 + 管理界面 | `${CAMWATCH_PORT:-8080}` → 8080 |
| `mediamtx` | RTSP 媒体网关 | 8554（RTSP）、8888（HLS，G 组启用后） |
| `ollama` | VLM 推理服务 | 11434（可选调试） |
| `emqx` | 可选 MQTT broker（`--profile mqtt`） | 1883、18083 |
| `ollama-init` | 一次性拉取 VLM 模型 | 无 |

## 数据持久化

宿主机 `app/data/` 挂载到容器内 `/app/data`，重建容器不丢：

- `camwatch.db` — 配置/事件/标注
- `evidence/` — 事件证据图
- `clips/` — 事件触发录像片段（按保留天数/总量自动清理；删除事件/摄像头同步清理）
- `known_faces/` — 家人人脸库
- `models/` — YOLO/姿态权重（首次推理自动下载到此目录）
- `recordings/` — 网关录像目录（预留）
- `ollama/` — VLM 模型文件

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

## 安全边界（务必阅读）

- 当前版本**没有多用户/角色/HTTPS/CSRF**（本次范围未做安全合规大类），
  **不要把 8080 直接暴露到公网**；建议只在内网或 VPN 后使用。
- 局域网访问：设置 `CAMWATCH_API_TOKEN` 并在请求里带 `Authorization: Bearer <token>`；
  Compose 健康检查会读取容器环境里的 `CAMWATCH_API_TOKEN` 自动携带 Bearer 头。
- `emqx` 默认账号 `admin/public` 仅用于本地调试，启用后请修改或关闭 18083 端口。

## 常见问题

- **首次启动很慢**：`ollama-init` 正在拉模型，属正常；可在日志确认进度。
- **VLM 不可用**：确认 `ollama` 容器已运行且模型已拉完；页面健康检查会提示。
- **宿主机数据目录权限**：入口脚本会以 root 先 chown `/app/data` 再降权到 `camwatch`（uid 10001）；
  若使用 rootless Docker 仍报权限错误，调整宿主机 `app/data` 属主为 10001 或临时以 root 运行。
- **端口冲突**：改 `.env` 的 `CAMWATCH_PORT`（以及需要的 8554/11434 映射）。
