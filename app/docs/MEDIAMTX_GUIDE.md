# MediaMTX 中转推流完整配置指南

本文讲清楚三件事：

1. 摄像头**主动推流**给 MediaMTX，camwatch 再拉 MediaMTX；
2. MediaMTX **主动拉取**摄像头的 RTSP，camwatch 再拉 MediaMTX；
3. 怎样做账号权限、路径管理、Docker 部署和排错。

> 适用版本：MediaMTX v1.22.x 配置格式。升级时请对照新版本自带的 `mediamtx.yml`，不要混用旧教程里的配置键。

## 1. 先搞清楚谁主动连接

```text
模式 A：摄像头主动推流（本文重点）

摄像头/编码器
   │ 主动建立 RTSP 连接
   ▼
MediaMTX :8554/cam_front_door
   ▲
   │ camwatch 用 OpenCV 拉流
   │
camwatch :8080
```

```text
模式 B：MediaMTX 主动拉摄像头（反向代理）

摄像头内置 RTSP 服务器
   ▲
   │ MediaMTX 主动连接
   │
MediaMTX :8554/cam_front_door
   ▲
   │ camwatch 用 OpenCV 拉流
   │
camwatch :8080
```

**两者不要混用：**

- 摄像头后台有“RTSP 推流 / 主动注册 / 上报地址”选项：用模式 A。
- 摄像头只能提供一个 `rtsp://...` 观看地址：优先直接让 camwatch 拉；如果必须经过 MediaMTX 统一管理，用模式 B。
- 消费级摄像头大多数只支持模式 B。没有推流选项时，不要继续折腾推流配置。

MediaMTX 是**媒体路由器，不是必须的转码器**。它通常不改变视频编码。摄像头优先使用 H.264，避免 OpenCV/FFmpeg 的 H.265 兼容问题。

---

## 2. 安装与启动

### 2.1 下载

从官方发布页下载：<https://github.com/bluenviron/mediamtx/releases>

选择对应的压缩包：

- macOS Apple Silicon：`mediamtx_*_darwin_arm64.tar.gz`
- macOS Intel：`mediamtx_*_darwin_amd64.tar.gz`
- Linux x86_64：`mediamtx_*_linux_amd64.tar.gz`
- Linux ARM64：`mediamtx_*_linux_arm64.tar.gz`

解压后目录中应该有：

```text
mediamtx
mediamtx.yml
LICENSE
```

给 macOS/Linux 可执行文件加权限并查看版本：

```bash
chmod +x mediamtx
./mediamtx --version
```

### 2.2 使用项目自带配置

把 `app/mediamtx.yml` 复制到 MediaMTX 解压目录，替换它的示例配置：

```bash
# 在 app 目录执行，路径按实际位置修改
cp mediamtx.yml /你的路径/mediamtx/mediamtx.yml
cd /你的路径/mediamtx
./mediamtx mediamtx.yml
```

成功启动会看到类似日志：

```text
2026/12/10 12:00:00 INF [RTSP] listener is ready on ":8554", encryption: "no"
2026/12/10 12:00:00 INF [API] listener is ready on "127.0.0.1:9997"
```

新开终端检查端口：

```bash
nc -vz 127.0.0.1 8554
```

看到 `succeeded` 只说明端口可连接，**不代表摄像头已经推流成功**。

### 2.3 项目快速配置做了什么

`app/mediamtx.yml` 为了降低入门成本：

- 只开启 RTSP，关闭 RTMP/HLS/WebRTC/SRT；
- RTSP 强制走 TCP；
- 管理 API 只监听 `127.0.0.1:9997`，不直接暴露给局域网；
- 允许局域网设备匿名推流和拉流，仅适合可信家庭局域网；
- 默认不录像；
- 预置 6 个摄像头路径，同时用 `all_others` 接受其他路径。

如果摄像头和 MediaMTX 不在可信局域网，请直接使用第 6 节的认证配置。

---

## 3. 模式 A：摄像头主动推流

### 3.1 路径、IP、端口的关系

假设：

- MediaMTX 主机 IP：`192.168.1.10`
- MediaMTX RTSP 端口：`8554`
- 空间：客厅大门
- 路径：`cam_front_door`

摄像头后台填写：

```text
推流协议：RTSP
服务器地址：192.168.1.10
端口：8554
路径：cam_front_door
```

有些设备要求填写完整地址：

```text
rtsp://192.168.1.10:8554/cam_front_door
```

注意：

1. **摄像头填的是 MediaMTX 的 IP，不是 camwatch 的 IP。**
2. 如果 MediaMTX 与 camwatch 同机，两者 IP 相同，否则分别填写。
3. 路径不要写前导 `/`，最终 URL 里只有一个 `/`。
4. 不要填摄像头自己的 RTSP 观看地址作为推流目标。
5. 媒体数据走 8554；不要把摄像头推流地址填成管理 API 的 9997。

### 3.2 摄像头端还需要设置什么

摄像头后台一般还需要填写：

- **编码**：H.264；
- **码率**：子码流建议 512 kbps～1 Mbps，主码流 2～4 Mbps；
- **分辨率**：子码流 640×480 或 1280×720；
- **帧率**：10～15 fps 足够事件检测，不必盲目用 25/30 fps；
- **关键帧间隔 GOP**：1～2 秒，例如 15 fps 时设 15～30；
- **音频**：camwatch 当前只处理视频，可关掉省带宽；
- **推流启动方式**：设置为设备启动后自动推流。

摄像头品牌字段名称不同，以设备手册为准。目标地址可以带账号密码时，格式为：

```text
rtsp://publisher:密码@192.168.1.10:8554/cam_front_door
```

密码中的 `@`、`#`、`/`、`:` 等字符需要 URL 编码，例如 `@` 写成 `%40`。设备不支持在 URL 中带凭据时，使用第 6 节配置的固定凭据，或按来源 IP 授权。

### 3.3 验证确实有流进入 MediaMTX

先查路径列表：

```bash
curl -s http://127.0.0.1:9997/v3/paths/list
```

看到 `cam_front_door` 只说明路径已配置。再看是否有发布者：

```bash
curl -s http://127.0.0.1:9997/v3/rtspconns/list
```

返回结果中应该有该摄像头的连接。也可以检查路径状态：

```bash
curl -s http://127.0.0.1:9997/v3/paths/get/cam_front_door
```

重点看 `ready: true` 以及是否存在发布者。不同版本的字段细节可能略有差异。

再拉一路验证：

```bash
ffprobe -v error -rtsp_transport tcp \
  -i rtsp://127.0.0.1:8554/cam_front_door \
  -show_entries stream=codec_name,width,height,r_frame_rate \
  -of default=nw=1
```

预期类似：

```text
codec_name=h264
width=1280
height=720
r_frame_rate=15/1
```

如果 MediaMTX 和 camwatch 在同一台机器，camwatch 就用 `127.0.0.1` 拉流；如果在不同机器，要使用 MediaMTX 的局域网 IP，并检查防火墙。

---

## 4. 没有摄像头时，用 ffmpeg 推一路测试视频

先准备一个 H.264 MP4 文件：

```bash
ffmpeg -re -stream_loop -1 \
  -i test.mp4 \
  -c copy \
  -f rtsp \
  -rtsp_transport tcp \
  rtsp://127.0.0.1:8554/cam_front_door
```

`-re` 表示按视频真实播放速度读文件，`-stream_loop -1` 表示循环播放，`-c copy` 表示不转码。

保持这个终端运行，再用 ffprobe 或 VLC 验证。可以另开终端执行：

```bash
ffprobe -v error -rtsp_transport tcp \
  -i rtsp://127.0.0.1:8554/cam_front_door \
  -show_streams
```

或者用 VLC 打开：

```text
rtsp://127.0.0.1:8554/cam_front_door
```

如果没有现成 MP4，可生成一段带运动目标的测试视频：

```bash
ffmpeg -re -f lavfi -i "testsrc2=size=1280x720:rate=15" \
  -t 60 -c:v libx264 -preset ultrafast -pix_fmt yuv420p \
  -g 30 -f rtsp -rtsp_transport tcp \
  rtsp://127.0.0.1:8554/cam_front_door
```

这个测试源不是摄像头画面，但能验证推流、拉流和取帧链路。

### 测试推流时容易误判的地方

- `ffprobe` 卡住：可能是没有发布者，或路径不一致。
- MediaMTX 日志出现 `401 Unauthorized`：认证配置不匹配。
- 能拉流但画面很旧：应用侧要使用“取最新帧”；camwatch 的 `VideoStream` 已经做了丢积压帧处理。
- 换路径后旧路径仍显示 ready：可能有另一台设备仍在推流，先用 `overridePublisher` 限制或排查重复发布。

---

## 5. 模式 B：MediaMTX 主动拉摄像头 RTSP

如果摄像头只提供观看地址，例如：

```text
rtsp://admin:password@192.168.1.20:554/Streaming/Channels/102
```

可以让 MediaMTX 去连接它。此时 MediaMTX 中配置的是：

```yaml
paths:
  cam_front_door:
    source: rtsp://admin:password@192.168.1.20:554/Streaming/Channels/102
    sourceOnDemand: yes
    rtspTransport: tcp
```

含义：

- `source`：MediaMTX 主动连接这个地址；
- `sourceOnDemand: yes`：camwatch 来读取 MediaMTX 时才连接摄像头，没人看时释放摄像头连接；
- `rtspTransport: tcp`：连接摄像头时使用 TCP。

camwatch 的拉流地址不变：

```text
rtsp://127.0.0.1:8554/cam_front_door
```

**推荐先直接拉，再决定是否代理。** 多一层 MediaMTX 就多一层依赖和排错成本。camwatch 本身就是持续读取者，因此启用 `sourceOnDemand` 后，MediaMTX 通常会保持对摄像头的连接；应用停止时，连接会在 `sourceOnDemandCloseAfter` 到期后关闭。

需要 MediaMTX 立即重连摄像头时：

```yaml
sourceOnDemandStartTimeout: 10s
sourceOnDemandCloseAfter: 10s
```

摄像头重新上线后，camwatch 的 OpenCV 重连会重新读取 MediaMTX 路径，从而触发按需拉流。

如果摄像头只支持 UDP，或某些特殊摄像头需要 UDP，才把 `rtspTransport` 改为 `udp`。TCP 通常更稳定。

---

## 6. 生产配置：账号密码和路径权限

### 6.1 为什么不建议直接用默认匿名配置

匿名配置下，同一局域网内知道 `8554` 端口的设备都可以推流，可能造成：

- 覆盖正常摄像头画面；
- 占用带宽和 MediaMTX 连接数；
- 拉取家庭视频。

家庭可信局域网可以临时使用匿名配置，但更建议给每个摄像头单独建发布账号和读取账号。

### 6.2 完整认证配置

把下面内容替换 `app/mediamtx.yml` 中的认证部分，并保留 RTSP/API 等监听配置：

```yaml
authMethod: internal

authInternalUsers:
  # camwatch 只读取，不推流。可按路径限制，也可以限制来源 IP。
  - user: camwatch
    pass: "replace-with-a-strong-read-password"
    ips: []
    permissions:
      - action: read

  # 大门摄像头发布账号：只能发布指定路径。
  - user: frontdoor
    pass: "replace-with-a-strong-frontdoor-password"
    ips: []
    permissions:
      - action: publish
        path: cam_front_door

  # 楼梯摄像头发布账号。
  - user: stairs
    pass: "replace-with-a-strong-stairs-password"
    ips: []
    permissions:
      - action: publish
        path: cam_stairs

  # 本机 API 免认证，仅用于 curl 排错。
  - user: any
    pass:
    ips: ["127.0.0.1", "::1"]
    permissions:
      - action: api
```

`path` 是路径名，不带前导 `/`，不要写成 `/cam_front_door`。需要访问多个路径时可以重复写：

```yaml
permissions:
  - action: read
    path: cam_front_door
  - action: read
    path: cam_stairs
```

也可用正则：

```yaml
permissions:
  - action: read
    path: "~^cam_"
```

需要只允许摄像头从固定 IP 发布时：

```yaml
ips: ["192.168.1.20"]
```

注意 `ips` 是 MediaMTX 看到的**来源 IP**。摄像头和 MediaMTX 在同一局域网时通常是摄像头 IP；跨路由器/NAT 后可能是网关 IP，不能想当然填写。

### 6.3 摄像头侧地址

认证配置生效后，摄像头推流地址改为：

```text
rtsp://frontdoor:replace-with-a-strong-frontdoor-password@192.168.1.10:8554/cam_front_door
```

密码建议只使用字母、数字和少量安全符号。必须使用特殊字符时，按 URL 规则编码。

设备后台把用户名、密码、服务器、端口、路径分开填写时，不要重复写 `rtsp://`，按设备说明填写。

### 6.4 camwatch 侧地址

**方式一：在 `.env` 中配置带凭据的基地址**

```ini
CAMWATCH_MEDIA_RTSP_BASE=rtsp://camwatch:replace-with-a-strong-read-password@192.168.1.10:8554
```

管理页填：

```text
source_type = mediamtx
ingest_path = cam_front_door
pull_url = 留空
```

程序会拼成：

```text
rtsp://camwatch:replace-with-a-strong-read-password@192.168.1.10:8554/cam_front_door
```

**方式二：摄像头管理页直接填完整 `pull_url`**

```text
source_type = mediamtx
ingest_path = 留空
pull_url = rtsp://camwatch:replace-with-a-strong-read-password@192.168.1.10:8554/cam_front_door
```

代码逻辑是：`source_type=mediamtx` 且 `pull_url` 为空时，才用 `ingest_path` 自动拼接。**填了完整 `pull_url` 就以它为准。**

不要把密码直接写进源码或提交到 Git。`.env` 和数据库都可能包含敏感信息，应限制文件权限并定期备份。

---

## 7. 六个摄像头怎样映射到空间和路径

推荐使用稳定、无中文、无空格的英文路径：

| 空间 | MediaMTX 路径 | camwatch 的 `ingest_path` |
|---|---|---|
| 客厅大门 | `cam_front_door` | `cam_front_door` |
| 楼梯 | `cam_stairs` | `cam_stairs` |
| 走廊 | `cam_corridor` | `cam_corridor` |
| 卧室1 | `cam_bedroom_1` | `cam_bedroom_1` |
| 卧室2 | `cam_bedroom_2` | `cam_bedroom_2` |
| 卫生间 | `cam_bathroom` | `cam_bathroom` |

MediaMTX 配置：

```yaml
paths:
  cam_front_door:
    source: publisher
  cam_stairs:
    source: publisher
  cam_corridor:
    source: publisher
  cam_bedroom_1:
    source: publisher
  cam_bedroom_2:
    source: publisher
  cam_bathroom:
    source: publisher
  all_others:
    source: publisher
```

如果只有三个摄像头，只保留需要的路径即可。`all_others` 可以接受临时路径，生产环境为了减少误推流，也可以删除它，只保留明确列出的路径。

需要防止两个客户端推同一个路径时，可加：

```yaml
paths:
  cam_front_door:
    source: publisher
    overridePublisher: true
```

`overridePublisher: true` 会让新发布者顶掉旧发布者，适合测试时替换推流源，但生产环境也可能被恶意账号挤掉，应同时做好认证。

---

## 8. Docker 部署

macOS 上 Docker Desktop 的 `host` 网络行为与 Linux 不同，不能假设容器里的 `127.0.0.1` 就是宿主机。下面的命令以 Linux 为例。

### 8.1 启动 MediaMTX

```bash
docker run -d \
  --name mediamtx \
  --restart unless-stopped \
  --network host \
  -v /你的路径/mediamtx.yml:/mediamtx.yml:ro \
  bluenviron/mediamtx:1.22.1
```

Linux + host 网络下：

- MediaMTX 的 `:8554` 直接监听宿主机 8554；
- 配置里的 `127.0.0.1:9997` 也是宿主机回环地址；
- camwatch 在宿主机上可以用 `rtsp://127.0.0.1:8554/cam_front_door`。

如果不用 host 网络：

```bash
docker run -d \
  --name mediamtx \
  --restart unless-stopped \
  -p 8554:8554 \
  -p 127.0.0.1:9997:9997 \
  -v /你的路径/mediamtx.yml:/mediamtx.yml:ro \
  bluenviron/mediamtx:1.22.1
```

此时：

- 摄像头推流到 `宿主机IP:8554`；
- 宿主机上的 camwatch 仍可拉 `rtsp://127.0.0.1:8554/cam_front_door`；
- 容器里的其他程序要访问 MediaMTX，应使用容器网络地址或服务名，不能使用自己的 `127.0.0.1`。

容器网络模式的 RTSP 端口映射通常可用，但如果涉及 WebRTC/UDP 额外端口，还要额外映射 RTP/RTCP 端口；本项目只用 RTSP TCP，不需要这些。

### 8.2 更新版本

```bash
docker pull bluenviron/mediamtx:1.22.1
docker restart mediamtx
```

更稳妥的做法是升级镜像 tag 后重建容器，并先备份旧配置。切换 MediaMTX 版本前，对比官方配置参考。

---

## 9. camwatch 管理页最终填写示例

假设 MediaMTX 在 `192.168.1.10`，camwatch 在 `192.168.1.11`，已启用读取账号 `camwatch`。

`.env`：

```ini
CAMWATCH_MEDIA_RTSP_BASE=rtsp://camwatch:你的读取密码@192.168.1.10:8554
```

管理页新增摄像头：

| 字段 | 填写 |
|---|---|
| 名称 | 大门摄像头 |
| 所属空间 | 客厅大门 |
| 来源类型 | `mediamtx` |
| 推流路径 `ingest_path` | `cam_front_door` |
| 拉流地址 `pull_url` | 留空 |
| 启用规则 | 按需勾选 |

保存后点“测试流”，应返回分辨率。然后到运行状态页看采样帧数是否增长。

---

## 10. 排错：按这条链路逐段查

### 10.1 摄像头到 MediaMTX 不通

依次检查：

1. 摄像头是否真的支持主动 RTSP 推流；
2. 摄像头填的是不是 MediaMTX 的 IP 和 8554 端口；
3. 路径是否与 `paths` 中的键一致；
4. MediaMTX 主机防火墙是否放行 8554；
5. 摄像头和 MediaMTX 是否在同一网段，路由是否可达；
6. 认证用户名是否有 `publish` 权限，路径是否写对；
7. MediaMTX 日志是否有收到连接、认证失败或断开重连信息。

从 camwatch 主机测试摄像头连通性：

```bash
nc -vz 192.168.1.20 554
```

### 10.2 MediaMTX 有发布者，但 ffprobe 拉不到

检查读取账号是否有 `read` 权限。先在本机验证：

```bash
ffprobe -v error -rtsp_transport tcp \
  -rtsp_transport tcp \
  -i "rtsp://camwatch:密码@127.0.0.1:8554/cam_front_door" \
  -show_streams
```

如果本机成功、camwatch 所在机器失败：

- 检查 MediaMTX IP 是否可达；
- 检查 8554 防火墙；
- 检查 camwatch 的 `.env` 基地址是不是还指向 `127.0.0.1`；
- 检查密码是否被 shell 或配置文件错误转义。

### 10.3 ffprobe 能拉，但 camwatch “测试流”失败

- 在管理页填写完整 URL 测试，排除自动拼接问题；
- 检查 `.env` 的 `CAMWATCH_MEDIA_RTSP_BASE` 是否包含 `/v1` 之类无关后缀；
- 检查 OpenCV 是否能解码该编码，优先换 H.264；
- 检查是否同时打开太多路高分辨率视频。

### 10.4 画面能显示，但 YOLO 不命中

这已经不是 MediaMTX 问题，检查：

- 规则关联物是否为 `person`、`cat`、`dog`；
- YOLO 模型类别名与规则是否一致；
- `object_min_confidence` 是否过高；
- 画面是否过暗、目标是否过小；
- 是否拉了低分辨率子码流导致目标太小。

### 10.5 API 能启动，但 curl 返回 401

项目快速配置只允许 `127.0.0.1` 和 `::1` 免认证访问 API。从另一台机器访问时被拒绝是预期行为。排查 API 应通过 SSH 登录宿主机后执行 curl，不要把 9997 暴露到公网。

---

## 11. 录像和磁盘清理（可选）

camwatch 当前保存的是事件证据截图，不负责 7×24 录像。需要连续录像时在 MediaMTX 开启：

```yaml
record: yes
recordPath: ./recordings/%path/%Y-%m-%d_%H-%M-%S
recordFormat: fmp4
recordSegmentDuration: 1h
recordDeleteAfter: 7d
```

`recordDeleteAfter: 7d` 会自动清理超过 7 天的录像。请先小规模测试磁盘占用：

```text
每小时录像大小 ≈ 总码率 × 3600 秒
例如 4 路 × 2 Mbps ≈ 3.6 GB/小时 ≈ 86 GB/天
```

因此必须设置保留时长。容器部署时还要把录像目录挂载到宿主机：

```bash
-v /你的路径/recordings:/recordings
```

并让 `recordPath` 指向容器内对应目录，例如：

```yaml
recordPath: /recordings/%path/%Y-%m-%d_%H-%M-%S
```

---

## 12. 最小验收清单

- [ ] MediaMTX 启动，8554 可连接；
- [ ] 摄像头推流后，MediaMTX 日志显示发布者连接；
- [ ] `ffprobe` 能从 MediaMTX 拉出 H.264 视频；
- [ ] camwatch 管理页“测试流”返回连接正常；
- [ ] 运行状态采样帧数持续增长；
- [ ] 拔掉摄像头后 MediaMTX 显示无发布者；
- [ ] 摄像头恢复后 camwatch 能自动重新读取；
- [ ] 已按需启用认证、防火墙和录像保留时长。

参考官方文档：

- RTSP 摄像头与服务器：<https://mediamtx.org/docs/publish/rtsp-cameras-and-servers>
- 完整配置参考：<https://mediamtx.org/docs/references/configuration-file>
- 官方 GitHub Releases：<https://github.com/bluenviron/mediamtx/releases>
