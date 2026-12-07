from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime
from typing import TYPE_CHECKING, Any

from server.models import CLEANING_TYPE_MOP, CLEANING_TYPE_MOP_AFTER_VACUUM, CLEANING_TYPE_VACUUM_AND_MOP
from server.off_periods.auto_stop import is_cleaner_cleaning
from server.smartthings.models import extract_cleaning_type
from server.time_utils import format_kst, now_kst

if TYPE_CHECKING:
    from server.models import WaterTracker
    from server.smartthings.client import SmartThingsClient
    from server.storage import Storage
    from server.water.service import WaterService

DEFAULT_DEVICE_ID = "03431570-5acf-f89e-7b39-275ce15d3258"
WATER_CLEANING_TYPES = {CLEANING_TYPE_MOP, CLEANING_TYPE_VACUUM_AND_MOP, CLEANING_TYPE_MOP_AFTER_VACUUM}
SESSION_CONTINUATION_STATES = {"washingmop", "mopwashingpaused", "paused", "chargingforremainingjob"}


def _status_value(status: Any, key: str) -> Any:
    return status.get(key) if isinstance(status, dict) else getattr(status, key, None)


def _main_status(status: Any) -> dict[str, Any]:
    raw = _status_value(status, "raw_status") or status
    components = raw.get("components") if isinstance(raw, dict) else None
    main = components.get("main") if isinstance(components, dict) else None
    return main if isinstance(main, dict) else {}


def _device_states(status: Any, main: dict[str, Any]) -> set[str]:
    states = [_status_value(status, "operating_state"), _status_value(status, "movement")]
    for capability, attributes in (
        ("robotCleanerOperatingState", ("operatingState",)),
        ("robotCleanerMovement", ("movement", "robotCleanerMovement", "value")),
    ):
        for key in (capability, f"samsungce.{capability}"):
            component = main.get(key)
            if isinstance(component, dict):
                for attribute in attributes:
                    value = component.get(attribute)
                    states.append(value.get("value") if isinstance(value, dict) else value)
    return {state.lower() for state in states if isinstance(state, str)}


class WaterSessionTracker:
    """기기 상태에서 물청소가 확인된 세션을 한 번씩 집계한다 (REQ-020, LB-069)."""

    def __init__(
        self,
        storage: Storage,
        water_service: WaterService,
        client: SmartThingsClient | None = None,
        device_id: str = DEFAULT_DEVICE_ID,
        auto_stop_watcher: Any | None = None,
        now_func: Callable[[], datetime] = now_kst,
    ) -> None:
        self.storage = storage
        self.water_service = water_service
        self.client = client
        self.device_id = device_id
        self.auto_stop_watcher = auto_stop_watcher
        self.now_func = now_func
        self.logger: logging.Logger = logging.getLogger("server.water.session_tracker")
        self._is_in_session: bool = False
        self._session_counted: bool = False
        self._session_excluded: bool = False
        self._current_session_key: str | None = None

    @property
    def is_in_session(self) -> bool:
        return self._is_in_session

    @property
    def session_counted(self) -> bool:
        return self._session_counted

    @property
    def current_session_key(self) -> str | None:
        return self._current_session_key

    def reset(self) -> None:
        """세션 추적 내부 상태를 초기화한다."""
        self._is_in_session = False
        self._session_counted = False
        self._session_excluded = False
        self._current_session_key = None

    def is_autostop_target(self, now: datetime) -> bool:
        """현재 시각이 쉬는 기간 중 즉시 정지 대상(AutoStop) 청소인지 확인한다."""
        if self.auto_stop_watcher is not None and hasattr(self.auto_stop_watcher, "get_active_off_period"):
            op = self.auto_stop_watcher.get_active_off_period(now)
            if op is not None and hasattr(self.auto_stop_watcher, "is_allowed_reservation_cleaning"):
                if not self.auto_stop_watcher.is_allowed_reservation_cleaning(now):
                    return True
        return False

    def step(
        self,
        now: datetime | None = None,
        device_status: Any | None = None,
    ) -> tuple[WaterTracker, bool] | None:
        """기기 상태로 시작 경로에 관계없이 물청소 세션을 확인한다."""
        current_now = now if now is not None else self.now_func()
        status = device_status
        if status is None and self.client is not None and hasattr(self.client, "get_device_status"):
            try:
                status = self.client.get_device_status(self.device_id)
            except Exception as e:
                self.logger.warning("물청소 세션 기기 상태 조회 실패: device_id=%s, error=%s", self.device_id, e)
                return None

        if status is None:
            return None

        main = _main_status(status)
        states = _device_states(status, main)
        is_continuing = bool(states & SESSION_CONTINUATION_STATES)
        is_cleaning = "cleaning" in states and not is_continuing
        if not (is_cleaning or is_continuing or "processing" in states):
            if self._is_in_session or self._session_excluded:
                self.logger.info("청소 세션 종료 감지: key=%s", self._current_session_key)
                self.reset()
            return None

        if self._session_counted or self._session_excluded:
            return None

        # 세척 상태와 함께 보고된 processing도 자동 정지 워처의 대상일 수 있다.
        if (is_cleaning or is_cleaner_cleaning(status)) and self.is_autostop_target(current_now):
            self._session_excluded = True
            self.logger.info("쉬는 기간 자동 정지 세션 감지 - 물청소 카운트 제외")
            return None
        if not is_cleaning:
            return None

        if not self._is_in_session:
            self._is_in_session = True
            self._current_session_key = format_kst(current_now)

        cleaning_type = _status_value(status, "cleaning_type") or extract_cleaning_type(main)
        if not isinstance(cleaning_type, str) or cleaning_type not in WATER_CLEANING_TYPES:
            return None

        result = self.water_service.record_mop_clean(is_mop=True)
        self._session_counted = True
        self.logger.info("물청소 세션 확인 - 카운트 1회 증가 (key=%s)", self._current_session_key)
        return result
