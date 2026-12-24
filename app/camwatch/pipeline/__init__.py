"""采样管道：帧缓冲、动态采样状态机、worker 总管。

一摄像头一个 ``CameraWorker``：共享一条流、一次 YOLO 推理、一个帧缓冲；
每个启用的事件规则各有独立的运行时状态与采样节拍。主链路如下：

  1. ``supervisor.Supervisor`` 按数据库配置创建/热重建/启停 worker，配置变化通过
     签名比对发现；摄像头级 ``component_overrides`` 与规则参数也在此生效。
  2. 帧源由 ``streaming.shared.SharedFrameSource``（单 RTSP 连接共享取帧）或
     ``streaming.source.VideoStream`` 提供；``ring.FrameRing`` 保留触发前连续帧，
     ``worker_parts/_stream.py`` 负责流健康判定、重建、预取小图与采样节拍。
  3. ``worker_parts/_schedule.py`` 驱动主循环：按规则 idle/active 间隔取帧与 YOLO
     检测/跟踪，处理分级触发（motion / object / schedule）、冷却与区域裁剪。
  4. ``worker_parts/_gate.py`` 与 ``_gate_policy.py`` 做姿态、人脸、轨迹身份初筛，
     决定该规则是否加密采样并送 VLM（门控可权威裁决，无需 VLM）。
  5. ``worker_parts/_vlm.py`` 把窗口帧提交给 ``vision.vlm_executor.GlobalVlmExecutor``
     （全局优先级队列 + 并发限流），按结果融合传感器上下文并判定命中；
     ``_vlm_fallback.py`` 处理确定性失败降级与恢复探测。
  6. ``worker_parts/_evidence.py`` 启动/绑定事件录像、后台选帧存图并落库 Incident；
     落库后由 ``events.EventBus`` 派发，经 ``NotifyPolicy`` 裁决后由 ``Notifier`` 发布。

巡检节拍、窗口时长、门控阈值与提示词均可在管理界面按规则调整，无需改代码；
算法、流源、跟踪器与编码器可通过 ``camwatch.plugins`` 契约替换（见 ``camwatch.registry``）。
"""
