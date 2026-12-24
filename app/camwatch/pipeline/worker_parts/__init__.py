"""CameraWorker 的协作 mixin 集合。

各 mixin 通过共同基类 ``WorkerBase``（``pipeline/_worker_common.py``）继承共享状态的
类型声明，运行时共享同一个 ``CameraWorker`` 实例（self），直接通过 self.<方法> 相互
调用；构造、生命周期与状态查询留在 ``pipeline/sampler.py``。文件分工：

  - ``_stream.py``        流健康判定、帧源重建、预取小图、采样节拍；
  - ``_schedule.py``      规则主循环、IDLE/TRIGGERED 状态迁移、冷却持久化、区域裁剪；
  - ``_gate.py``          姿态/人脸/轨迹身份门控与跨帧投票，决定是否送 VLM；
  - ``_gate_policy.py``   默认三档人脸门控策略与纯函数（不读写 worker 状态）；
  - ``_vlm.py``           VLM 提交/轮询/判定、候选复核、传感器融合、schedule 落库；
  - ``_vlm_fallback.py``  VLM 确定性失败降级与恢复探测；
  - ``_evidence.py``      事件录像启停/绑定、证据选帧与落库。

共享 logger 固定为 ``camwatch.pipeline.sampler``，便于按名称统一挂载 handler。
"""
