"""camwatch：家庭监控应用（空间/摄像头管理 + 动态采样管道）。

二次开发入口（详见 ``docs/PLUGIN_DEVELOPMENT.md``）：

  - 替换/新增组件（detector / vlm / pose / face / face_gate / notifier /
    notify_policy / stream / tracker / clip_encoder）：entry_points 组
    ``camwatch.components``，由 ``CAMWATCH_<KIND>_IMPL`` 选用；摄像头可在
    ``Camera.component_overrides`` 中按路覆盖；契约见 ``camwatch.plugins``，
    装配与校验见 ``camwatch.registry``，热重载见 ``camwatch.reload``；
  - 订阅事件：entry_points 组 ``camwatch.events``，入口名 ``<event>.<name>``，
    见 ``camwatch.events``；
  - 挂载第三方 REST 路由与前端面板：entry_points 组 ``camwatch.routes``，
    见 ``camwatch.api.plugin_routes``；
  - 宠物个体 re-ID：entry_points 组 ``camwatch.pet_reid``，见 ``camwatch.pets``；
  - 多品牌摄像头云台控制：entry_points 组 ``camwatch.camera_control``，
    并发加载各品牌/型号驱动，按摄像头分别匹配，见 ``camwatch.camera_control``；
  - 插件私有配置：``CAMWATCH_PLUGIN_<NAME>_<KEY>``，经 ``camwatch.plugins.plugin_config`` 读取；
  - 修改预置规则、提示词与 VLM 输出契约：``camwatch.rule_specs``（唯一事实来源）；
  - 接入其它存储后端：实现 ``camwatch.storage.protocols`` 的域协议，经
    ``storage.factory.build_storage`` 或 ``build_state(settings, db=...)`` 注入。

内置能力的装配顺序与降级边界见 ``camwatch.api.bootstrap``，主处理链路见 ``camwatch.pipeline``。
"""

import warnings

# insightface 0.7.3 的 estimate_affine_matrix_3d23d() 调用 numpy.linalg.lstsq
# 时未显式传 rcond，在 numpy>=1.14 下每次人脸对齐都会刷 FutureWarning。
# 该调用做的是 5~6 点的 3x4 仿射估计，rcond=-1 与 None 结果一致，属无害噪音。
# 按消息+模块精确过滤，不影响项目自身其它 FutureWarning。
warnings.filterwarnings(
    "ignore",
    message=r"`rcond` parameter will change to the default",
    category=FutureWarning,
    module=r"insightface\.utils\.transform",
)

__version__ = "0.2.0"
