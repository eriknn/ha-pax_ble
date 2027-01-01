"""Unit tests for long_stop (no Home Assistant runtime required)."""

import importlib.util
import pathlib
import unittest

_COMPONENT = pathlib.Path(__file__).parents[1] / "custom_components/pax_ble"
_MODULE_PATH = _COMPONENT / "long_stop.py"
_SPEC = importlib.util.spec_from_file_location("long_stop", _MODULE_PATH)
long_stop = importlib.util.module_from_spec(_SPEC)
assert _SPEC.loader is not None
_SPEC.loader.exec_module(long_stop)

LONG_STOP_KEYS = long_stop.LONG_STOP_KEYS
LONG_STOP_OFF = long_stop.LONG_STOP_OFF
saved_settings = long_stop.saved_settings
is_long_stopped = long_stop.is_long_stopped
long_stop_ended = long_stop.long_stop_ended
interrupted_result = long_stop.interrupted_result
keep_running_settings = long_stop.keep_running_settings

RUNNING = {
    "trickledays_weekdays": 1,
    "trickledays_weekends": 1,
    "sensitivity_humidity": 2,
    "sensitivity_light": 1,
    "automatic_cycles": 0,
}


class SavedSettingsTests(unittest.TestCase):
    def test_takes_only_long_stop_keys(self):
        state = dict(RUNNING, rpm=1200, fanspeed_trickle=900)
        self.assertEqual(saved_settings(state), RUNNING)

    def test_missing_key_is_none(self):
        state = dict(RUNNING)
        del state["automatic_cycles"]
        self.assertIsNone(saved_settings(state))

    def test_none_value_is_none(self):
        # Config not read yet: values are None in the coordinator state.
        self.assertIsNone(saved_settings(dict(RUNNING, sensitivity_light=None)))

    def test_restored_strings_become_ints(self):
        restored = {key: str(value) for key, value in RUNNING.items()}
        self.assertEqual(saved_settings(restored), RUNNING)

    def test_bools_become_ints(self):
        state = dict(RUNNING, trickledays_weekdays=True, trickledays_weekends=False)
        saved = saved_settings(state)
        self.assertEqual(saved["trickledays_weekdays"], 1)
        self.assertEqual(saved["trickledays_weekends"], 0)

    def test_garbage_is_none(self):
        self.assertIsNone(saved_settings(None))
        self.assertIsNone(saved_settings("{}"))
        self.assertIsNone(saved_settings(dict(RUNNING, automatic_cycles="Off")))
        self.assertIsNone(saved_settings(dict(RUNNING, automatic_cycles=-1)))

    def test_value_that_cannot_be_written_back_is_none(self):
        self.assertIsNone(saved_settings(dict(RUNNING, automatic_cycles=4)))
        self.assertIsNone(saved_settings(dict(RUNNING, sensitivity_light=4)))

    def test_limit_keeps_the_other_settings(self):
        values = dict(RUNNING, sensitivity_light=4)
        self.assertEqual(
            saved_settings(values, limit=True), dict(RUNNING, sensitivity_light=3)
        )
        self.assertIsNone(saved_settings({}, limit=True))
        self.assertIsNone(saved_settings(dict(RUNNING, automatic_cycles=-1), limit=True))


class IsLongStoppedTests(unittest.TestCase):
    def test_all_off(self):
        self.assertTrue(is_long_stopped(dict(LONG_STOP_OFF)))

    def test_one_on(self):
        for key in LONG_STOP_KEYS:
            with self.subTest(key=key):
                self.assertFalse(is_long_stopped(dict(LONG_STOP_OFF, **{key: 1})))

    def test_unknown_is_not_stopped(self):
        self.assertFalse(is_long_stopped({}))


class LongStopEndedTests(unittest.TestCase):
    def test_not_stopped_never_ends(self):
        self.assertFalse(long_stop_ended(0, RUNNING))

    def test_all_still_off(self):
        self.assertFalse(long_stop_ended(1, dict(LONG_STOP_OFF)))

    def test_setting_turned_back_on(self):
        for key in LONG_STOP_KEYS:
            with self.subTest(key=key):
                self.assertTrue(long_stop_ended(1, dict(LONG_STOP_OFF, **{key: 1})))

    def test_unread_values_do_not_end_it(self):
        # Before the first config read after a restart the values are None.
        self.assertFalse(long_stop_ended(1, {key: None for key in LONG_STOP_KEYS}))

class KeepRunningSettingsTests(unittest.TestCase):
    def test_off_keeps_the_saved_value(self):
        self.assertEqual(keep_running_settings(RUNNING, LONG_STOP_OFF), RUNNING)
        self.assertEqual(keep_running_settings(RUNNING, {}), RUNNING)

    def test_changed_value_replaces_the_saved_one(self):
        state = dict(LONG_STOP_OFF, sensitivity_humidity=3)
        self.assertEqual(
            keep_running_settings(RUNNING, state),
            dict(RUNNING, sensitivity_humidity=3),
        )


    def test_too_high_value_can_still_be_written_back(self):
        saved = keep_running_settings(RUNNING, dict(RUNNING, automatic_cycles=4))
        self.assertEqual(saved, dict(RUNNING, automatic_cycles=3))


class InterruptedResultTests(unittest.TestCase):
    def test_all_written(self):
        self.assertEqual(interrupted_result(RUNNING, LONG_STOP_OFF), "stopped")

    def test_nothing_written_or_all_restored(self):
        self.assertEqual(interrupted_result(RUNNING, dict(RUNNING, rpm=0)), "resumed")

    def test_some_written(self):
        for key in ("trickledays_weekdays", "sensitivity_light"):
            self.assertIsNone(interrupted_result(RUNNING, dict(RUNNING, **{key: 0})))

    def test_everything_was_off_before(self):
        self.assertEqual(interrupted_result(LONG_STOP_OFF, LONG_STOP_OFF), "stopped")


if __name__ == "__main__":
    unittest.main()
