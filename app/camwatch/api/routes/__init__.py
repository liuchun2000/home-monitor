"""REST 路由（阶段1 按域拆包；对外保持与原 routes.py 相同的导出）。"""
from __future__ import annotations

from fastapi import APIRouter

from . import system, spaces, cameras, discovery, rules, incidents, faces, evaluation
from ._common import _merge  # noqa: F401  (test_per_camera_track.py 依赖)
from .system import _probe_vlm  # noqa: F401  (cli.py 依赖)

# 聚合子域 router。每个子 router 自带 prefix="/api"，故此处不再加 prefix。
router = APIRouter()
router.include_router(system.router)
router.include_router(spaces.router)
router.include_router(cameras.router)
router.include_router(discovery.router)
router.include_router(rules.router)
router.include_router(incidents.router)
router.include_router(faces.router)
router.include_router(evaluation.router)
