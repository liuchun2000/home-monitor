"""人脸组件的可选管理能力契约：家人库查询 / 录入 / 改名 / 删除 / 重建索引。

管道热路径只要求 ``FaceRecognizer.recognize``（见 ``camwatch.plugins``）；
家人库管理页面（``/api/faces*`` 的写接口）还需要下面 5 个方法。
二者拆开是为了让「只做识别」的第三方实现可以只实现 ``FaceRecognizer``，
此时管理接口按能力探测返回 501，而不是在路由里逐个 ``hasattr`` 或抛
``AttributeError``。

本模块从 ``camwatch.contracts`` 导出这些符号，对外由 ``camwatch.plugins`` 统一发布，
确保能力探测（``supports_face_library`` / ``FACE_LIBRARY_METHODS``）与协议定义
使用同一份声明。
"""

from __future__ import annotations

from ..contracts import FACE_LIBRARY_METHODS, FaceLibrary, supports_face_library

__all__ = ["FaceLibrary", "FACE_LIBRARY_METHODS", "supports_face_library"]
