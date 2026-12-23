"""skimage `estimate` 弃用警告补丁（导入即生效）。"""

from __future__ import annotations

from .models import logger


def _patch_skimage_similarity_estimate() -> None:
    """从源头消除 insightface 触发的 skimage `estimate` 弃用警告。

    根因：insightface 的 face_align.estimate_norm() 调用
    ``skimage.transform.SimilarityTransform().estimate(src, dst)``，而 skimage
    0.26 起把实例方法 ``estimate`` 标记为弃用，改用类方法 ``from_estimate``。
    每次首次人脸比对都会往 stderr 打一条 FutureWarning，看起来像启动报错。

    这里不抑制警告、也不改第三方库文件（升级会被覆盖），而是把被弃用的
    ``estimate`` 实现替换为转调 ``from_estimate``——两者算出的 3x3 变换矩阵
    完全等价（实测差异 0.0），且新 API 不会触发弃用警告。所有调用方
    （包括 insightface 内部）自动受益。若未来 skimage 移除该方法则跳过补丁。
    """
    try:
        from skimage.transform import SimilarityTransform

        est_method = getattr(SimilarityTransform, "estimate", None)
        from_est = getattr(SimilarityTransform, "from_estimate", None)
        if est_method is None or from_est is None:
            return
        # 已打过补丁（幂等，避免 reload 重复包裹）
        if getattr(est_method, "_camwatch_patched", False):
            return

        def _estimate(self, src, dst, *args, **kwargs):
            est = SimilarityTransform.from_estimate(src, dst, *args, **kwargs)
            # from_estimate 返回 FailedEstimation 时布尔值为 False；成功时把
            # 参数写回原实例，保持旧 estimate 的副作用语义（self.params 被更新）。
            if est:
                self.params = est.params
            return bool(est)

        _estimate._camwatch_patched = True  # type: ignore[attr-defined]
        # 用 setattr 绕过 method-assign 检查：skimage 有类型标注，但 CI 未安装时退化为 Any，
        # 直接赋值会让 type: ignore 在两种环境下一边失效（unused-ignore）一边必需。
        setattr(SimilarityTransform, "estimate", _estimate)
    except Exception as exc:  # noqa: BLE001 - 补丁失败不应阻止人脸功能
        logger.debug("skimage SimilarityTransform.estimate 补丁跳过: %s", exc)


_patch_skimage_similarity_estimate()
