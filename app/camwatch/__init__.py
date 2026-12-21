"""camwatch：家庭监控应用（空间/摄像头管理 + 动态采样管道）。"""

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
