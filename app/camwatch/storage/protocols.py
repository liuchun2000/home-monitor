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
from ..models import (
    AnnotationEvent,
    Camera,
    EventRule,
    Incident,
    MissReport,
    PetEvent,
    PetProfile,
    PetState,
    SensorEvent,
    SensorState,
    Space,
    WatchZone,
    ZoneBinding,
    ZoneState,
)

__all__ = [
    "SpaceRepository", "CameraRepository", "DashboardRepository", "RuleRepository",
    "IncidentRepository", "EvaluationRepository", "UserRepository", "SessionRepository",
    "CooldownRepository", "PetRepository", "ZoneRepository", "SensorRepository", "Storage",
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
class PetRepository(Protocol):
    """可选仓储能力（M4 宠物丢失跨摄像头状态机）：宠物档案、存在状态与状态事件。

    刻意**不并入** ``Storage`` 必选协议：第三方存储实现不提供宠物状态机时，
    宿主照常启动，宠物服务降级为 ``available=False``（``/api/pets`` 返回 503，
    ``/api/health`` 的 ``pets.available=false``）。内置 SQLite 实现提供全部方法。
    """

    def list_pets(self, space_id: str | None = None) -> list[PetProfile]: ...
    def get_pet(self, pet_id: str) -> PetProfile | None: ...
    def save_pet(self, pet: PetProfile) -> PetProfile: ...
    def delete_pet(self, pet_id: str) -> bool: ...
    def list_pet_states(self, space_id: str | None = None) -> list[PetState]: ...
    def get_pet_state(self, pet_id: str) -> PetState | None: ...
    def save_pet_state(self, state: PetState) -> PetState: ...
    def delete_pet_state(self, pet_id: str) -> None: ...
    def add_pet_event(self, event: PetEvent) -> PetEvent: ...
    def list_pet_events(
        self,
        *,
        pet_id: str | None = None,
        space_id: str | None = None,
        limit: int = 100,
    ) -> list[PetEvent]: ...
    def delete_pet_events(self, pet_id: str) -> int: ...



@runtime_checkable
class ZoneRepository(Protocol):
    """可选仓储能力（M5 空间级区域 ROI 与规则状态持久化）：区域、绑定与 schedule 规则状态。

    刻意**不并入** ``Storage`` 必选协议：第三方存储实现不提供区域能力时，宿主照常启动，
    区域接口降级为 503（``/api/health`` 的 ``zones.available=false``），schedule 规则
    退回全幅与内存状态；内置 SQLite 实现提供全部方法。
    """

    def list_zones(self, space_id: str | None = None) -> list[WatchZone]: ...
    def get_zone(self, zone_id: str) -> WatchZone | None: ...
    def save_zone(self, zone: WatchZone) -> WatchZone: ...
    def delete_zone(self, zone_id: str) -> bool: ...
    def list_zone_bindings(
        self,
        *,
        zone_id: str | None = None,
        camera_id: str | None = None,
        rule_id: str | None = None,
    ) -> list[ZoneBinding]: ...
    def get_zone_binding(self, binding_id: str) -> ZoneBinding | None: ...
    def save_zone_binding(self, binding: ZoneBinding) -> ZoneBinding: ...
    def delete_zone_binding(self, binding_id: str) -> bool: ...
    def get_zone_state(self, camera_id: str, rule_id: str) -> ZoneState | None: ...
    def list_zone_states(self, *, camera_id: str | None = None) -> list[ZoneState]: ...
    def save_zone_state(self, state: ZoneState) -> ZoneState: ...
    def delete_zone_state(self, camera_id: str, rule_id: str) -> bool: ...
    def delete_zone_states_for_camera(self, camera_id: str) -> int: ...

@runtime_checkable
@runtime_checkable
class SensorRepository(Protocol):
    """传感器输入（M6）：读数事件历史与最新状态（可选仓储能力，不并入 Storage）。"""

    def add_sensor_event(self, event: SensorEvent) -> SensorEvent: ...
    def list_sensor_events(
        self,
        *,
        space_id: str | None = None,
        zone_id: str | None = None,
        sensor_id: str | None = None,
        kind: str | None = None,
        limit: int = 100,
    ) -> list[SensorEvent]: ...
    def list_sensor_states(
        self,
        *,
        space_id: str | None = None,
        zone_id: str | None = None,
        kind: str | None = None,
    ) -> list[SensorState]: ...
    def get_sensor_state(self, space_id: str, sensor_id: str) -> SensorState | None: ...
    def save_sensor_state(self, state: SensorState) -> SensorState: ...
    def delete_sensor_state(self, space_id: str, sensor_id: str) -> bool: ...
    def delete_sensors_for_space(self, space_id: str) -> int: ...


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
