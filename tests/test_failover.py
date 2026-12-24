"""Unit-тесты auto-failover (без сети, без root): фейковые probe/switch/state/clock."""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from failover import COOLDOWN_KEY, FailoverController  # noqa: E402


class Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t

    def advance(self, seconds):
        self.t += seconds


class QuietLogger:
    def debug(self, *a, **k):
        pass

    def info(self, *a, **k):
        pass

    def warning(self, *a, **k):
        pass

    def error(self, *a, **k):
        pass


class Env:
    """Фейковое окружение: пробы, switch, start/prepare, state."""

    def __init__(self, current="vpn0"):
        self.current = current
        self.probe_result = {"vpn0": True, "awg1": True}
        self.probe_calls = []
        self.probe_raises = set()
        self.switch_calls = []
        self.switch_error = None
        self.start_calls = []
        self.prepare_calls = []
        self.state = {}

    def prober(self, iface):
        self.probe_calls.append(iface)
        if iface in self.probe_raises:
            raise RuntimeError("probe boom")
        return self.probe_result.get(iface, False)

    def switch(self, iface):
        self.switch_calls.append(iface)
        if self.switch_error:
            return {"error": self.switch_error}
        self.current = iface
        return {"changed": True, "old": "x", "new": iface}

    def start(self, iface):
        self.start_calls.append(iface)
        return True, "ok"

    def prepare(self, iface):
        self.prepare_calls.append(iface)

    def get(self):
        return self.current

    def state_get(self):
        return self.state

    def state_set(self, **kw):
        self.state.update(kw)


def make(env, clock, **overrides):
    params = dict(
        primary="vpn0",
        secondary="awg1",
        prober=env.prober,
        switch_fn=env.switch,
        get_current=env.get,
        start_iface=env.start,
        prepare_iface=env.prepare,
        state_get=env.state_get,
        state_set=env.state_set,
        interval=30,
        fail_threshold=3,
        ok_threshold=3,
        cooldown=300,
        startup_grace=0,
        enabled=True,
        dry_run=False,
        clock=clock,
        mono=clock,
        logger=QuietLogger(),
    )
    params.update(overrides)
    return FailoverController(**params)


class TestPrimaryFailover(unittest.TestCase):
    def setUp(self):
        self.env = Env()
        self.clock = Clock()
        self.fo = make(self.env, self.clock)

    def test_below_threshold_does_not_switch(self):
        self.env.probe_result["vpn0"] = False
        for _ in range(2):
            res = self.fo.check_once()
            self.assertFalse(res["switched"])
        self.assertEqual(res["action"], "primary_fail")
        self.assertEqual(self.env.switch_calls, [])
        self.assertEqual(self.fo.status()["fail_count"], 2)

    def test_threshold_switches_to_secondary(self):
        self.env.probe_result["vpn0"] = False
        for _ in range(3):
            res = self.fo.check_once()
        self.assertTrue(res["switched"])
        self.assertEqual(self.env.switch_calls, ["awg1"])
        self.assertEqual(self.env.current, "awg1")
        # резерв поднимается и готовится до переключения
        self.assertEqual(self.env.start_calls, ["awg1"])
        self.assertEqual(self.env.prepare_calls, ["awg1"])
        self.assertIn(COOLDOWN_KEY, self.env.state)

    def test_secondary_down_does_not_switch(self):
        self.env.probe_result["vpn0"] = False
        self.env.probe_result["awg1"] = False
        res = None
        for _ in range(4):
            res = self.fo.check_once()
        self.assertEqual(res["action"], "both_down")
        self.assertEqual(self.env.switch_calls, [])
        self.assertEqual(self.env.current, "vpn0")

    def test_probe_exception_is_failure(self):
        self.env.probe_raises.add("vpn0")
        for _ in range(3):
            res = self.fo.check_once()
        self.assertTrue(res["switched"])
        self.assertEqual(self.env.switch_calls, ["awg1"])

    def test_switch_error_does_not_set_cooldown(self):
        self.env.probe_result["vpn0"] = False
        self.env.switch_error = "boom"
        res = None
        for _ in range(3):
            res = self.fo.check_once()
        self.assertEqual(res["action"], "switch_error")
        self.assertFalse(res["switched"])
        self.assertNotIn(COOLDOWN_KEY, self.env.state)
        self.assertEqual(self.env.current, "vpn0")

    def test_dry_run_does_not_switch(self):
        self.env.probe_result["vpn0"] = False
        self.fo = make(self.env, self.clock, dry_run=True)
        res = None
        for _ in range(3):
            res = self.fo.check_once()
        self.assertEqual(res["action"], "dry_run")
        self.assertEqual(self.env.switch_calls, [])
        self.assertEqual(self.env.current, "vpn0")
        self.assertNotIn(COOLDOWN_KEY, self.env.state)

    def test_disabled_does_nothing(self):
        self.fo = make(self.env, self.clock, enabled=False)
        self.env.probe_result["vpn0"] = False
        for _ in range(5):
            res = self.fo.check_once()
        self.assertEqual(res["action"], "disabled")
        self.assertEqual(self.env.switch_calls, [])
        self.assertEqual(self.env.probe_calls, [])

    def test_startup_grace_skips_checks(self):
        self.fo = make(self.env, self.clock, startup_grace=60)
        self.env.probe_result["vpn0"] = False
        res = self.fo.check_once()
        self.assertEqual(res["action"], "grace")
        self.assertEqual(self.env.probe_calls, [])
        self.clock.advance(61)
        self.fo.check_once()
        self.assertTrue(self.env.probe_calls)


class TestSwitchBack(unittest.TestCase):
    def setUp(self):
        self.env = Env(current="awg1")
        self.clock = Clock()
        self.fo = make(self.env, self.clock)

    def test_returns_when_primary_healthy(self):
        res = None
        for _ in range(3):
            res = self.fo.check_once()
        self.assertTrue(res["switched"])
        self.assertEqual(self.env.switch_calls, ["vpn0"])
        self.assertEqual(self.env.current, "vpn0")

    def test_no_return_while_primary_dead(self):
        self.env.probe_result["vpn0"] = False
        actions = []
        for _ in range(5):
            actions.append(self.fo.check_once()["action"])
        self.assertIn("primary_still_down", actions)
        self.assertEqual(self.env.switch_calls, [])
        self.assertEqual(self.env.current, "awg1")

    def test_returns_when_secondary_dead_and_primary_healthy(self):
        """Мёртвый secondary не должен удерживать трафик: возвращаемся на primary."""
        self.env.probe_result["awg1"] = False
        results = [self.fo.check_once() for _ in range(3)]
        self.assertTrue(results[-1]["switched"])
        self.assertEqual(self.env.switch_calls, ["vpn0"])
        self.assertEqual(self.env.current, "vpn0")

    def test_stays_on_secondary_when_both_dead(self):
        self.env.probe_result["awg1"] = False
        self.env.probe_result["vpn0"] = False
        for _ in range(5):
            res = self.fo.check_once()
        self.assertEqual(res["action"], "secondary_down")
        self.assertEqual(self.env.switch_calls, [])
        self.assertEqual(self.env.current, "awg1")


class TestCooldown(unittest.TestCase):
    def setUp(self):
        self.env = Env()
        self.clock = Clock()
        self.fo = make(self.env, self.clock)

    def test_cooldown_blocks_and_is_persisted(self):
        self.env.probe_result["vpn0"] = False
        for _ in range(3):
            self.fo.check_once()
        self.assertEqual(self.env.current, "awg1")
        until = self.env.state[COOLDOWN_KEY]
        self.assertAlmostEqual(until, self.clock.t + 300)

        # primary восстановился, но cooldown ещё идёт
        self.env.probe_result["vpn0"] = True
        for _ in range(4):
            res = self.fo.check_once()
        self.assertEqual(res["action"], "cooldown")
        self.assertEqual(self.env.current, "awg1")
        self.assertEqual(self.env.switch_calls, ["awg1"])

        # cooldown истёк — возвращаемся
        self.clock.advance(301)
        res = self.fo.check_once()
        self.assertTrue(res["switched"])
        self.assertEqual(self.env.current, "vpn0")

    def test_manual_switch_sets_cooldown_and_resets(self):
        self.env.probe_result["vpn0"] = False
        self.fo.check_once()
        self.assertEqual(self.fo.status()["fail_count"], 1)
        self.fo.note_manual_switch("awg1")
        st = self.fo.status()
        self.assertEqual(st["fail_count"], 0)
        self.assertEqual(st["ok_count"], 0)
        self.assertIn(COOLDOWN_KEY, self.env.state)
        self.assertTrue(st["in_cooldown"])

    def test_manual_switch_ignored_during_auto_switch(self):
        self.env.state.clear()
        self.fo._switching = True
        try:
            self.fo.note_manual_switch("awg1")
        finally:
            self.fo._switching = False
        self.assertNotIn(COOLDOWN_KEY, self.env.state)

    def test_dead_primary_switches_despite_cooldown(self):
        """Регрессия 24.12.2026: мёртвый primary + активный cooldown → уходим на secondary."""
        self.env.state[COOLDOWN_KEY] = self.clock.t + 300  # cooldown в будущем
        self.env.probe_result["vpn0"] = False
        res = None
        for _ in range(3):
            res = self.fo.check_once()
        self.assertEqual(res["action"], "switch:awg1")
        self.assertTrue(res["switched"])
        self.assertEqual(self.env.current, "awg1")
        self.assertEqual(self.env.switch_calls, ["awg1"])

    def test_dead_secondary_returns_to_primary_despite_cooldown(self):
        """Регрессия: мёртвый secondary + здоровый primary + cooldown → возврат на primary."""
        self.env.current = "awg1"
        self.env.state[COOLDOWN_KEY] = self.clock.t + 300  # cooldown в будущем
        self.env.probe_result["awg1"] = False
        res = None
        for _ in range(3):
            res = self.fo.check_once()
        self.assertEqual(res["action"], "switch:vpn0")
        self.assertTrue(res["switched"])
        self.assertEqual(self.env.current, "vpn0")
        self.assertEqual(self.env.switch_calls, ["vpn0"])


class TestStatus(unittest.TestCase):
    def test_status_shape(self):
        env = Env()
        fo = make(env, Clock())
        st = fo.status()
        for key in ("enabled", "dry_run", "primary", "secondary", "current", "state",
                    "fail_count", "ok_count", "fail_threshold", "ok_threshold",
                    "cooldown", "cooldown_remaining", "in_cooldown", "interval",
                    "probe", "switching", "last_action", "last_probe", "last_switch"):
            self.assertIn(key, st)
        self.assertEqual(st["state"], "primary")
        self.assertEqual(st["primary"], "vpn0")
        self.assertEqual(st["secondary"], "awg1")
        for key in ("ip", "port", "timeout", "tls", "mode"):
            self.assertIn(key, st["probe"])

    def test_set_enabled_and_dry_run(self):
        env = Env()
        fo = make(env, Clock(), enabled=False)
        self.assertFalse(fo.status()["enabled"])
        fo.set_enabled(True)
        self.assertTrue(fo.status()["enabled"])
        fo.set_dry_run(True)
        self.assertTrue(fo.status()["dry_run"])


if __name__ == "__main__":
    unittest.main()
