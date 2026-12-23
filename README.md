# home-monitor（camwatch）

自托管家庭监控应用：动态采样管道 + VLM 事件判定。

- 快速开始与功能速览：[app/README.md](app/README.md)
- 现行总览、功能状态与部署口径：[app/docs/OVERVIEW_AND_DEPLOY.md](app/docs/OVERVIEW_AND_DEPLOY.md)
- 官方插件示例与开发指南：[examples/camwatch-plugin-demo](examples/camwatch-plugin-demo/README.md) / [app/docs/PLUGIN_DEVELOPMENT.md](app/docs/PLUGIN_DEVELOPMENT.md)

> 需 Python 3.11/3.12（勿用 3.13），所有命令在 `app/` 下执行。

## 许可证

本项目整体采用 [AGPL-3.0-only](LICENSE)（与 `ultralytics` 上游许可一致），第三方归属与许可声明见 [NOTICE](NOTICE)。

- 以网络服务形式对外提供 camwatch 时，需按 AGPL-3.0 第 13 节向交互用户提供对应源码。
- **AGPL 不等于模型可商用**：`insightface` 的 `buffalo_l` 预训练模型仅限非商业学术研究；商用需自行获取模型授权或关闭人脸比对功能。YOLO 权重不入库、运行时由 Ultralytics 下载，受其 AGPL-3.0 或 Enterprise License 条款约束。
