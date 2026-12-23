"""存储层分域协议（Repository 接口）。

宿主内部按业务域依赖这些协议形状（结构类型，鸭子类型即可满足）；当前唯一实现为
``camwatch.storage.sqlite.Database``（组合各域 mixin）。拆分 db.py 的目的是把
「业务域接口」与「SQLite 方言实现」解耦：路由/管道层只面向域协议，后续若需接入
其它数据库后端，可按域实现这些协议而不必改动调用方。

约定：
  - 协议方法签名与 ``Database`` 对应方法一致（参数名、默认值、返回值）；
  - ``Storage`` 是全部域协议的合集，``isinstance(db, Storage)`` 可用于冒烟校验实现完整性，
    装配期由 ``storage.factory.validate_storage`` 做完整成员 + 签名校验；
  - 当前内置后端只有 SQLite（``CAMWATCH_STORAGE_BACKEND=sqlite``）；宿主支持
    ``build_state(settings, db=...)`` / ``create_app(settings, db=...)`` 直接注入
    ``Storage`` 实现，第三方数据库后端不在当前支持范围内。
"""

from __future__ import annotations

from typing import Any, Iterator, Protocol, runtime_checkable

from ..auth import SessionRecord, UserRecord
from ..models import AnnotationEvent, Camera, EventRule, Incident, MissReport, Space

__all__ = [
    "SpaceRepository", "CameraRepository", "DashboardRepository", "RuleRepository",
    "IncidentRepository", "EvaluationRepository", "UserRepository", "SessionRepository",
    "CooldownRepository", "Storage",
]


@runtime_checkable
class SpaceRepository(Protocol):
    def list_spaces(self) -> list[Space]: ...
    def get_space(self, space_id: str) -> Space | None: ...
    def save_space(self, space: Space) -> Space: ...
    def delete_space(self, space_id: str) -> bool: ...


@runtime_checkable
class CameraRepository(Protocol):
    def list_cameras(self) -> list[Camera]: ...
    def get_camera(self, camera_id: str) -> Camera | None: ...
    def save_camera(self, camera: Camera) -> Camera: ...
    def delete_camera(self, camera_id: str) -> bool: ...
    def delete_camera_incidents(self, camera_id: str) -> list[Incident]: ...
    def set_camera_status(self, camera_id: str, status: str) -> None: ...


@runtime_checkable
class DashboardRepository(Protocol):
    def list_dashboard(self) -> list[str]: ...
    def set_dashboard(self, camera_ids: list[str]) -> list[str]: ...


@runtime_checkable
class RuleRepository(Protocol):
    def list_rules(self) -> list[EventRule]: ...
    def get_rule(self, rule_id: str) -> EventRule | None: ...
    def save_rule(self, rule: EventRule) -> EventRule: ...
    def delete_rule(self, rule_id: str) -> bool: ...


@runtime_checkable
class IncidentRepository(Protocol):
    def add_incident(self, incident: Incident) -> Incident: ...
    def get_incident(self, incident_id: str) -> Incident | None: ...
    def update_incident_note(self, incident_id: str, note: str) -> Incident | None: ...
    def update_incident_annotation(
        self, incident_id: str, label: str, reason: str = "", actor: str = ""
    ) -> Incident | None: ...
    def batch_annotate_incidents(
        self, ids: list[str], label: str, reason: str = "", actor: str = ""
    ) -> list[Incident]: ...
    def list_incident_annotations(self, incident_id: str) -> list[AnnotationEvent]: ...
    def update_incident_notify_decision(
        self, incident_id: str, decision: dict[str, Any]
    ) -> Incident | None: ...
    def update_incident_evidence(
        self, incident_id: str, frame_path: str, evidence_frame: dict[str, Any]
    ) -> Incident | None: ...
    def update_incident_clip(
        self, incident_id: str, clip_path: str, clip_meta: dict[str, Any] | None = None
    ) -> Incident | None: ...
    def clear_incident_clip(
        self, incident_id: str, *, cleaned_reason: str = ""
    ) -> Incident | None: ...
    def update_incident_review(
        self, incident_id: str, review_status: str, *, verdict: dict[str, Any] | None = None
    ) -> Incident | None: ...
    def delete_incident(self, incident_id: str) -> Incident | None: ...
    def delete_incidents(self, ids: list[str]) -> list[Incident]: ...
    def clear_incidents(self) -> list[Incident]: ...
    def list_incidents(
        self, camera_id: str | None = None, limit: int = 200
    ) -> list[Incident]: ...
    def search_incidents(
        self,
        *,
        camera_id: str | None = None,
        space_id: str | None = None,
        incident_type: str | None = None,
        severity: str | None = None,
        annotation_label: str | None = None,
        review_status: str | None = None,
        from_ts: str | None = None,
        to_ts: str | None = None,
        page: int = 1,
        page_size: int = 50,
        sort: str = "ts_desc",
    ) -> tuple[list[Incident], int]: ...
    def iter_incidents(
        self,
        *,
        from_ts: str | None = None,
        to_ts: str | None = None,
        chunk_size: int = 500,
    ) -> Iterator[Incident]: ...
    def count_incidents(self, since_ts: str | None = None) -> int: ...


@runtime_checkable
class EvaluationRepository(Protocol):
    """漏报/负样本区间（MissReport）。"""

    def add_miss_report(self, report: MissReport) -> MissReport: ...
    def list_miss_reports(
        self,
        *,
        from_ts: str | None = None,
        to_ts: str | None = None,
        camera_id: str | None = None,
    ) -> list[MissReport]: ...
    def get_miss_report(self, report_id: str) -> MissReport | None: ...
    def delete_miss_report(self, report_id: str) -> bool: ...


@runtime_checkable
class UserRepository(Protocol):
    def count_users(self) -> int: ...
    def get_user_by_username(self, username: str) -> UserRecord | None: ...
    def get_user(self, user_id: int) -> UserRecord | None: ...
    def create_user(
        self, username: str, password_hash: str, *, must_change_password: bool = True
    ) -> int: ...
    def update_user_login_failure(
        self, user_id: int, failed_attempts: int, locked_until: float
    ) -> None: ...
    def mark_user_login_success(self, user_id: int) -> None: ...
    def update_user_password(self, user_id: int, password_hash: str) -> None: ...
    def reset_user_password(self, user_id: int, password_hash: str) -> None: ...


@runtime_checkable
class SessionRepository(Protocol):
    def create_session(
        self,
        *,
        user_id: int,
        token_hash: str,
        csrf_token: str,
        expires_at: float | None,
        created_at: float,
    ) -> None: ...
    def get_session_with_user(
        self, token_hash: str
    ) -> tuple[SessionRecord, UserRecord] | None: ...
    def delete_session(self, token_hash: str) -> None: ...
    def delete_user_sessions(self, user_id: int) -> None: ...
    def delete_expired_sessions(self, now: float) -> int: ...


@runtime_checkable
class CooldownRepository(Protocol):
    def get_cooldown(self, camera_id: str, rule_id: str) -> float: ...
    def get_cooldown_rule_ids(self, camera_id: str) -> list[str]: ...
    def get_cooldowns(self, camera_id: str) -> dict[str, float]: ...
    def set_cooldown(self, camera_id: str, rule_id: str, until_wall: float) -> None: ...
    def delete_cooldown(self, camera_id: str, rule_id: str) -> None: ...
    def delete_camera_cooldowns(self, camera_id: str) -> None: ...


@runtime_checkable
class Storage(
    SpaceRepository,
    CameraRepository,
    DashboardRepository,
    RuleRepository,
    IncidentRepository,
    EvaluationRepository,
    UserRepository,
    SessionRepository,
    CooldownRepository,
    Protocol,
):
    """全部域协议的合集：可替换存储实现的完整接口面。"""

    def close(self) -> None: ...
