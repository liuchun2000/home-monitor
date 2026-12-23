"""人脸比对：陌生人判定的确定性初筛。

为什么不让 VLM 判"是不是陌生人"：
  VLM 只能就着当前几帧说"这个人看起来不像家庭成员"。它没有记忆、
  换个角度就换结论，也没法回答"这是不是上周来过的阿姨"。
  能跨天稳定的只有人脸向量比对：
    家人先入库 → 每次检出 person 就比对人脸 → 最高相似度低于阈值才算陌生人。

实现选 insightface(buffalo_l) + onnxruntime：
  检测 + 5 点对齐 + 512 维 embedding，归一化后余弦相似度即可，
  不需要训练、不需要联网，家人照片放目录里就行。

家人库布局（CAMWATCH_FACE_DIR，默认 data/known_faces）：
  data/known_faces/爸爸/*.jpg
  data/known_faces/妈妈/*.jpg
  data/known_faces/奶奶/*.jpg
  一个姓名 = 一个子目录；同一人多张照片会取平均，比单张稳。

阈值（CAMWATCH_FACE_THRESHOLD，默认 0.45）：
  buffalo_l 的 cosine 相似度经验值——同人同场景 0.6~0.9，同人不同角度 0.4~0.7，
  不同人通常 <0.3。0.45 是"宁可放过也不误报"的保守取法，
  如果家人经常被认成陌生人，调低；如果陌生人被认成家人，调高。

可比对门槛（原来硬编码，现均可配）：
  CAMWATCH_FACE_MIN_PX（48）        脸短边下限；监控远景脸常达不到，是被跳过的主因
  CAMWATCH_FACE_DET_THRESHOLD（0.5） 检测置信度下限
  CAMWATCH_ROI_MIN_SIDE（256）/ MAX_SCALE（4.0）  第一层人框 ROI 的放大目标

二次增强放大（CAMWATCH_ROI_FACE_BOOST，默认 1 开启）：
  远景小脸即便做过人框 ROI 仍可能 < min_face_px。开启后对检出的小脸再紧裁、
  放大到 BOOST_MIN_SIDE（192）后重新检测，让脸达到可比对比的像素。
  BOOST_TRIGGER_PX（96）：短边小于此值才触发二次放大，避免对清晰大脸无意义重采样。
  关掉开关即回退到"单次 ROI + 硬门槛过滤"的旧行为。

相似度地板（CAMWATCH_FACE_MIN_SIMILARITY，默认 0.10）：
  防止"极低相似度被当成铁证陌生人"。insightface 对非人脸纹理（杂物/花纹/背景）
  也会硬挤出一张脸和 embedding，这种向量与家人库几乎正交（实测 0.01~0.04），
  但门控原本只看"是否低于阈值"，越低越判陌生人 —— 于是画面无人的误检被当成
  最强证据直接告警。真实陌生人的余弦相似度也可能低于 0.10，不能一概丢弃。
  地板只用于"原帧尺寸不足 min_face_px、靠 ROI 放大才达到比对尺寸"的脸，拦截
  小纹理误检；原帧尺寸与检测置信度已达标的脸仍保留并参与身份判定。
  设 0 可关闭地板（旧行为）。

拆分后的模块（保持旧导入路径 `camwatch.vision.face.*` 不变）：
  - models.py          FaceAssessment / FaceRecognizer / logger
  - gallery.py         姓名校验、扩展名白名单、家人库目录统计、参考照 top-K
  - skimage_compat.py  skimage estimate 弃用警告补丁（导入即生效）
  - recognizer.py      InsightFaceRecognizer
  - stub.py            StubFaceRecognizer
"""

from __future__ import annotations

from .gallery import _IMG_EXT, _top_reference_photos, list_known_people, valid_face_name
from .models import FaceAssessment, FaceRecognizer, logger
from .recognizer import InsightFaceRecognizer
from .skimage_compat import _patch_skimage_similarity_estimate  # noqa: F401 - 导入即打补丁
from .stub import StubFaceRecognizer

__all__ = [
    "FaceAssessment",
    "FaceRecognizer",
    "InsightFaceRecognizer",
    "StubFaceRecognizer",
    "valid_face_name",
    "list_known_people",
    "logger",
]
