"""视频接入：OpenCV 拉流、单连接共享帧源与演示用合成流。

  - ``camwatch.streaming.source``：``VideoStream`` / ``StreamProbe`` 基于 OpenCV 接入
    rtsp/http/file/device，统一归一为 pull_url，强制 TCP + nobuffer 低延迟，
    并在解码劣化时重连；采样时机由调用方控制，巡检低频与事件高频可动态切换；
  - ``camwatch.streaming.shared``：``SharedFrameSource`` 由唯一取帧线程维护一条 RTSP
    连接，识别线程与缩略图预取都消费同一最新帧，避免对同一摄像头重复拉流；
  - ``camwatch.streaming.synthetic``：``SyntheticStream`` 演示用合成帧源，仅依赖 numpy，
    无摄像头/无 OpenCV 时也能跑通「取帧 → 检测 → 采样 → VLM → 落库」整条链路。

本模块只作为包标记与职责说明，不导出具体实现：导入 ``camwatch.streaming``
不应连带加载 OpenCV 等重依赖，调用方按需导入具体模块。
"""
