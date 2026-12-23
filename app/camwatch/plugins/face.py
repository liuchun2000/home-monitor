"""人脸组件的可选管理能力契约：家人库查询 / 录入 / 改名 / 删除 / 重建索引。

管道热路径只要求 ``FaceRecognizer.recognize``（见 ``camwatch.plugins``）；
家人库管理页面（``/api/faces*`` 的写接口）还需要下面 5 个方法。
二者拆开是为了让「只做识别」的第三方实现可以只实现 ``FaceRecognizer``，
此时管理接口按能力探测返回 501，而不是在路由里逐个 ``hasattr`` 或抛
``AttributeError``。

契约定义已迁至 ``camwatch.contracts``；本模块 re-export 保持既有公开导入路径。
"""

from __future__ import annotations

from ..contracts import FACE_LIBRARY_METHODS, FaceLibrary, supports_face_library

__all__ = ["FaceLibrary", "FACE_LIBRARY_METHODS", "supports_face_library"]
