from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

from server.models import STATUS_SUCCESS, OffPeriod, Reservation, WaterTracker
from server.scheduler import ReservationScheduler
from server.smartthings.auth import SmartThingsTokenManager, TokenInfo
from server.smartthings.client import DeviceStatus, SmartThingsClient
from server.storage import Storage
from server.time_utils import KST
from server.water.service import WaterService

NOW = datetime(2026, 12, 7, 12, tzinfo=KST)
MODE_CAPABILITY = "samsungce.robotCleanerCleaningType"


def payload(state: str, mode: dict[str, Any] | None = None, movement: str | None = None) -> dict[str, Any]:
    main: dict[str, Any] = {"samsungce.robotCleanerOperatingState": {"operatingState": {"value": state}}}
    if mode is not None:
        main[MODE_CAPABILITY] = mode
    if movement is not None:
        main["samsungce.robotCleanerMovement"] = {"robotCleanerMovement": {"value": movement}}
    return {"components": {"main": main}}


class TestWaterSessionLB069(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name)
        self.storage = Storage(path / "test.db")
        self.addCleanup(self.storage.close)
        self.water = WaterService(self.storage)
        token = TokenInfo(access_token="test-token", token_type="pat")
        self.client = SmartThingsClient(SmartThingsTokenManager(token, log_file=path / "smartthings.log"))
        self.response = self.enterContext(patch.object(self.client, "_request_with_auth_retry"))
        self.scheduler = ReservationScheduler(
            self.storage, client=self.client, water_service=self.water, device_id="test-device",
            log_file=path / "scheduler.log",
        )

    def step(self, raw: dict[str, Any], now: datetime = NOW) -> None:
        self.response.return_value = raw
        self.scheduler.step(now)

    def test_missing_null_empty_and_unknown_mode_until_end(self) -> None:
        self.storage.save_water_tracker(WaterTracker(id="default", mop_clean_count=4))
        modes: tuple[dict[str, Any] | None, ...] = (
            None, {}, {"cleaningType": None}, {"cleaningType": {}},
            {"cleaningType": {"value": None}}, {"cleaningType": {"value": ""}},
            {"cleaningType": {"value": "unsupported"}}, {"cleaningType": {"value": "vacuum"}},
        )
        for mode in modes:
            with self.subTest(mode=mode):
                self.step(payload("cleaning", mode))
                self.step(payload("homing", mode))
                self.assertEqual(self.water.get_tracker().mop_clean_count, 4)

    def test_actual_mode_confirmation_counts_once_across_washing(self) -> None:
        for count, mode in enumerate(("mop", "vacuumAndMopTogether", "mopAfterVacuum"), start=1):
            with self.subTest(mode=mode):
                confirmed = {"cleaningType": {"value": mode}}
                self.step(payload("idle", movement="cleaning"))
                self.assertTrue(self.scheduler.water_session_tracker.is_in_session)
                self.assertEqual(self.water.get_tracker().mop_clean_count, count - 1)
                self.step(payload("cleaning", confirmed, movement="washingMop"))
                self.assertEqual(self.water.get_tracker().mop_clean_count, count - 1)
                self.step(payload("idle", confirmed, movement="cleaning"))
                self.assertEqual(self.water.get_tracker().mop_clean_count, count)
                self.step(payload("washingMop", confirmed, movement="cleaning"))
                self.step(payload("processing", confirmed))
                self.step(payload("cleaning", confirmed))
                self.assertEqual(self.water.get_tracker().mop_clean_count, count)
                self.step(payload("charging"))

    def test_wash_and_processing_alone_do_not_open_session(self) -> None:
        confirmed = {"cleaningType": {"value": "mop"}}
        for state in ("washingMop", "mopWashingPaused", "paused", "chargingForRemainingJob", "processing"):
            with self.subTest(state=state):
                self.step(payload(state, confirmed))
                self.assertFalse(self.scheduler.water_session_tracker.is_in_session)
                self.assertEqual(self.water.get_tracker().mop_clean_count, 0)

    def test_paused_wash_and_job_resume_keep_the_same_session(self) -> None:
        confirmed = {"cleaningType": {"value": "mop"}}
        self.step(payload("cleaning", confirmed))
        for states in (("washingMop", "mopWashingPaused", "washingMop"), ("paused",), ("chargingForRemainingJob",)):
            with self.subTest(states=states):
                for state in states:
                    self.step(payload(state, confirmed))
                    self.assertTrue(self.scheduler.water_session_tracker.is_in_session)
                self.step(payload("cleaning", confirmed))
                self.assertEqual(self.water.get_tracker().mop_clean_count, 1)

        self.step(payload("charging"))
        self.step(payload("cleaning", confirmed))
        self.assertEqual(self.water.get_tracker().mop_clean_count, 2)

    def test_reservation_succeeds_before_mode_confirmation(self) -> None:
        self.storage.save_reservation(Reservation(
            id="res", reserved_at=NOW, executed_at=NOW, cleaning_type="mopAfterVacuum",
        ))
        self.step(payload("cleaning"))
        reservation = self.storage.get_reservation("res")
        assert reservation is not None
        self.assertEqual(reservation.status, STATUS_SUCCESS)
        self.assertEqual(self.water.get_tracker().mop_clean_count, 0)
        self.assertEqual(self.response.call_count, 1)

        confirmed = {"cleaningType": {"value": "mop"}}
        self.step(payload("cleaning", confirmed))
        self.step(payload("cleaning", confirmed))
        self.assertEqual(self.water.get_tracker().mop_clean_count, 1)

    def test_autostop_exclusion_lasts_through_same_cleaning_session(self) -> None:
        self.scheduler.dnd_sync_manager = MagicMock()
        self.storage.save_off_period(OffPeriod(
            id="off", start_at=NOW - timedelta(minutes=1), end_at=NOW + timedelta(minutes=1),
        ))
        confirmed = {"cleaningType": {"value": "mop"}}
        with patch.object(self.client, "return_to_home") as stop:
            self.step(payload("cleaning"))
            stop.assert_called_once_with("test-device")
        self.step(payload("cleaning", confirmed), NOW + timedelta(minutes=2))
        self.assertEqual(self.water.get_tracker().mop_clean_count, 0)

        self.step(payload("homing"), NOW + timedelta(minutes=3))
        self.step(payload("cleaning", confirmed), NOW + timedelta(minutes=4))
        self.assertEqual(self.water.get_tracker().mop_clean_count, 1)

    def test_autostop_during_processing_excludes_later_cleaning_state(self) -> None:
        self.scheduler.dnd_sync_manager = MagicMock()
        self.storage.save_off_period(OffPeriod(
            id="off", start_at=NOW - timedelta(minutes=1), end_at=NOW,
        ))
        confirmed = {"cleaningType": {"value": "mop"}}
        with patch.object(self.client, "return_to_home") as stop:
            self.step(payload("processing", confirmed))
            stop.assert_called_once_with("test-device")
        self.step(payload("cleaning", confirmed), NOW + timedelta(seconds=1))
        self.assertEqual(self.water.get_tracker().mop_clean_count, 0)

        self.step(payload("homing"), NOW + timedelta(seconds=2))
        self.step(payload("cleaning", confirmed), NOW + timedelta(seconds=3))
        self.assertEqual(self.water.get_tracker().mop_clean_count, 1)

    def test_autostop_during_processing_with_washing_excludes_later_cleaning(self) -> None:
        self.scheduler.dnd_sync_manager = MagicMock()
        self.storage.save_off_period(OffPeriod(
            id="off", start_at=NOW - timedelta(minutes=1), end_at=NOW,
        ))
        confirmed = {"cleaningType": {"value": "mop"}}
        with patch.object(self.client, "return_to_home") as stop:
            self.step(payload("washingMop", confirmed))
            stop.assert_not_called()
            self.step(payload("processing", confirmed, movement="washingMop"))
            stop.assert_called_once_with("test-device")
        self.assertFalse(self.scheduler.water_session_tracker.is_in_session)
        self.step(payload("cleaning", confirmed), NOW + timedelta(seconds=1))
        self.assertEqual(self.water.get_tracker().mop_clean_count, 0)

        self.step(payload("homing"), NOW + timedelta(seconds=2))
        self.step(payload("cleaning", confirmed), NOW + timedelta(seconds=3))
        self.assertEqual(self.water.get_tracker().mop_clean_count, 1)

    def test_missing_mode_on_status_model_does_not_confirm_cleaning(self) -> None:
        tracker = self.scheduler.water_session_tracker
        tracker.step(NOW, DeviceStatus(device_id="test-device", operating_state="cleaning"))
        self.assertEqual(self.water.get_tracker().mop_clean_count, 0)
