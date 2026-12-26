"""Unit-тесты auto-failover (без сети, без root): фейковые probe/switch/state/clock."""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from failover import COOLDOWN_KEY, FailoverController  # noqa: E402

CANDIDATES = ["vpn0", "vpn1", "awg1", "awg2"]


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
        # по умолчанию все кандидаты живы; тест выставляет False нужным
        self.probe_result = {name: True for name in CANDIDATES}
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
        return self.probe_result.get(iface, True)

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
        candidates=list(CANDIDATES),
        prober=env.prober,
        switch_fn=env.switch,
        get_current=env.get,
        start_iface=env.start,
        prepare_iface=env.prepare,
        state_get=env.state_get,
        state_set=env.state_set,
        interval=10,
        fail_threshold=2,
        ok_threshold=3,
        cooldown=180,
        startup_grace=0,
        enabled=True,
        dry_run=False,
        clock=clock,
        mono=clock,
        logger=QuietLogger(),
    )
    params.update(overrides)
    return FailoverController(**params)


class TestCandidateFailover(unittest.TestCase):
    def setUp(self):
        self.env = Env()
        self.clock = Clock()
        self.fo = make(self.env, self.clock)

    def test_below_threshold_does_not_switch(self):
        self.env.probe_result["vpn0"] = False
        res = self.fo.check_once()
        self.assertEqual(res["action"], "candidate_fail")
        self.assertFalse(res["switched"])
        self.assertEqual(self.env.switch_calls, [])
        self.assertEqual(self.fo.status()["fail_count"], 1)

    def test_threshold_switches_to_first_healthy_by_priority(self):
        self.env.probe_result["vpn0"] = False
        res = None
        for _ in range(2):
            res = self.fo.check_once()
        self.assertTrue(res["switched"])
        self.assertEqual(res["action"], "failover:vpn1")
        self.assertEqual(self.env.switch_calls, ["vpn1"])
        self.assertEqual(self.env.current, "vpn1")
        self.assertIn(COOLDOWN_KEY, self.env.state)

    def test_skips_dead_candidates_by_priority(self):
        self.env.probe_result["vpn0"] = False
        self.env.probe_result["vpn1"] = False
        res = None
        for _ in range(2):
            res = self.fo.check_once()
        self.assertEqual(res["action"], "failover:awg1")
        self.assertEqual(self.env.current, "awg1")

    def test_falls_to_awg2_when_vless_and_awg1_dead(self):
        self.env.probe_result.update({"vpn0": False, "vpn1": False, "awg1": False})
        res = None
        for _ in range(2):
            res = self.fo.check_once()
        self.assertEqual(res["action"], "failover:awg2")
        self.assertEqual(self.env.current, "awg2")

    def test_all_down_no_switch(self):
        self.env.probe_result = {name: False for name in CANDIDATES}
        res = None
        for _ in range(4):
            res = self.fo.check_once()
        self.assertEqual(res["action"], "all_down")
        self.assertEqual(self.env.switch_calls, [])
        self.assertEqual(self.env.current, "vpn0")

    def test_all_candidates_probed_each_tick(self):
        self.fo.check_once()
        self.assertEqual(set(self.env.probe_calls), set(CANDIDATES))

    def test_probe_exception_is_failure(self):
        self.env.probe_raises.add("vpn0")
        for _ in range(2):
            res = self.fo.check_once()
        self.assertTrue(res["switched"])
        self.assertEqual(self.env.switch_calls, ["vpn1"])

    def test_switch_error_does_not_set_cooldown(self):
        self.env.probe_result["vpn0"] = False
        self.env.switch_error = "boom"
        res = None
        for _ in range(2):
            res = self.fo.check_once()
        self.assertEqual(res["action"], "switch_error")
        self.assertFalse(res["switched"])
        self.assertNotIn(COOLDOWN_KEY, self.env.state)
        self.assertEqual(self.env.current, "vpn0")

    def test_dry_run_does_not_switch_or_prepare(self):
        self.env.probe_result["vpn0"] = False
        self.fo = make(self.env, self.clock, dry_run=True)
        res = None
        for _ in range(2):
            res = self.fo.check_once()
        self.assertEqual(res["action"], "dry_run")
        self.assertTrue(res.get("would_switch"))
        self.assertEqual(self.env.switch_calls, [])
        self.assertEqual(self.env.prepare_calls, [])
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

    def test_other_interface_ignored(self):
        self.env.current = "wg0"
        for _ in range(3):
            res = self.fo.check_once()
        self.assertEqual(res["action"], "other")
        self.assertEqual(self.env.switch_calls, [])
        self.assertEqual(self.fo.status()["fail_count"], 0)


class TestUpgrade(unittest.TestCase):
    def setUp(self):
        self.env = Env(current="awg1")
        self.clock = Clock()
        self.fo = make(self.env, self.clock)

    def test_returns_to_higher_priority_after_ok_threshold(self):
        res = None
        for _ in range(3):
            res = self.fo.check_once()
        self.assertTrue(res["switched"])
        self.assertEqual(res["action"], "upgrade:vpn0")
        self.assertEqual(self.env.switch_calls, ["vpn0"])
        self.assertEqual(self.env.current, "vpn0")

    def test_no_return_while_primary_dead(self):
        self.env.probe_result["vpn0"] = False
        self.env.probe_result["vpn1"] = False
        res = None
        for _ in range(5):
            res = self.fo.check_once()
        self.assertEqual(res["action"], "candidate_ok")
        self.assertEqual(self.env.switch_calls, [])
        self.assertEqual(self.env.current, "awg1")

    def test_falls_to_vpn1_when_vpn0_dead(self):
        self.env.probe_result["vpn0"] = False
        res = None
        for _ in range(3):
            res = self.fo.check_once()
        self.assertEqual(res["action"], "upgrade:vpn1")
        self.assertEqual(self.env.current, "vpn1")

    def test_cooldown_blocks_upgrade(self):
        self.env.state[COOLDOWN_KEY] = self.clock.t + 300
        res = None
        for _ in range(4):
            res = self.fo.check_once()
        self.assertEqual(res["action"], "cooldown")
        self.assertEqual(self.env.switch_calls, [])
        self.assertEqual(self.env.current, "awg1")
        self.clock.advance(301)
        res = self.fo.check_once()
        self.assertTrue(res["switched"])
        self.assertEqual(res["action"], "upgrade:vpn0")
        self.assertEqual(self.env.current, "vpn0")

    def test_dead_current_switches_despite_cooldown(self):
        """Регрессия 24.12.2026: мёртвый current + активный cooldown → уходим на живой."""
        self.env.state[COOLDOWN_KEY] = self.clock.t + 300
        self.env.probe_result["awg1"] = False
        res = None
        for _ in range(2):
            res = self.fo.check_once()
        self.assertEqual(res["action"], "failover:vpn0")
        self.assertTrue(res["switched"])
        self.assertEqual(self.env.current, "vpn0")

    def test_dead_secondary_returns_to_primary_despite_cooldown(self):
        """Регрессия: мёртвый secondary + здоровый primary + cooldown → возврат на primary."""
        self.env.current = "vpn1"
        self.env.state[COOLDOWN_KEY] = self.clock.t + 300
        self.env.probe_result["vpn1"] = False
        res = None
        for _ in range(2):
            res = self.fo.check_once()
        self.assertEqual(res["action"], "failover:vpn0")
        self.assertTrue(res["switched"])
        self.assertEqual(self.env.current, "vpn0")


class TestStartRecovery(unittest.TestCase):
    def test_start_and_reprobe_used_when_no_healthy_candidate(self):
        env = Env()
        env.probe_result = {name: False for name in CANDIDATES}

        def start(iface):
            env.start_calls.append(iface)
            if iface == "awg1":
                env.probe_result["awg1"] = True
                return True, "ok"
            return False, "нет конфига"

        fo = make(env, Clock(), start_iface=start)
        res = None
        for _ in range(2):
            res = fo.check_once()
        self.assertEqual(res["action"], "failover:awg1")
        self.assertIn("vpn1", env.start_calls)
        self.assertIn("awg1", env.start_calls)
        self.assertEqual(env.current, "awg1")
        self.assertEqual(env.prepare_calls, ["awg1"])

    def test_dead_awg_current_retried_via_start(self):
        env = Env(current="awg1")
        env.probe_result = {name: False for name in CANDIDATES}

        def start(iface):
            env.start_calls.append(iface)
            if iface == "awg1":
                env.probe_result["awg1"] = True
                return True, "ok"
            return False, "нет конфига"

        fo = make(env, Clock(), start_iface=start)
        res = None
        for _ in range(2):
            res = fo.check_once()
        self.assertEqual(res["action"], "candidate_ok")  # переключения нет, остаёмся на awg1
        self.assertIn("awg1", env.start_calls)
        self.assertEqual(env.switch_calls, [])

    def test_start_exception_does_not_crash(self):
        env = Env()
        env.probe_result = {name: False for name in CANDIDATES}

        def start(iface):
            env.start_calls.append(iface)
            raise RuntimeError("start boom")

        fo = make(env, Clock(), start_iface=start)
        for _ in range(2):
            res = fo.check_once()
        self.assertEqual(res["action"], "all_down")
        self.assertEqual(env.switch_calls, [])

    def test_start_iface_none_gives_all_down(self):
        env = Env()
        env.probe_result = {name: False for name in CANDIDATES}
        fo = make(env, Clock(), start_iface=None)
        for _ in range(2):
            res = fo.check_once()
        self.assertEqual(res["action"], "all_down")

    def test_dry_run_all_down_does_not_call_start_iface(self):
        env = Env()
        env.probe_result = {name: False for name in CANDIDATES}
        fo = make(env, Clock(), dry_run=True)
        res = None
        for _ in range(2):
            res = fo.check_once()
        self.assertEqual(res["action"], "dry_run")
        self.assertFalse(res.get("would_switch"))
        self.assertEqual(env.start_calls, [])
        self.assertEqual(env.switch_calls, [])

    def test_prepare_exception_does_not_crash(self):
        env = Env()
        env.probe_result["vpn0"] = False

        def prepare(iface):
            env.prepare_calls.append(iface)
            raise RuntimeError("prepare boom")

        fo = make(env, Clock(), prepare_iface=prepare)
        for _ in range(2):
            res = fo.check_once()
        self.assertTrue(res["switched"])
        self.assertEqual(env.current, "vpn1")


class TestCooldown(unittest.TestCase):
    def setUp(self):
        self.env = Env()
        self.clock = Clock()
        self.fo = make(self.env, self.clock)

    def test_cooldown_blocks_upgrade_and_is_persisted(self):
        self.env.probe_result["vpn0"] = False
        for _ in range(2):
            self.fo.check_once()
        self.assertEqual(self.env.current, "vpn1")
        until = self.env.state[COOLDOWN_KEY]
        self.assertAlmostEqual(until, self.clock.t + 180)

        # primary восстановился, но cooldown ещё идёт
        self.env.probe_result["vpn0"] = True
        for _ in range(4):
            res = self.fo.check_once()
        self.assertEqual(res["action"], "cooldown")
        self.assertEqual(self.env.current, "vpn1")
        self.assertEqual(self.env.switch_calls, ["vpn1"])

        # cooldown истёк — возвращаемся
        self.clock.advance(181)
        res = self.fo.check_once()
        self.assertTrue(res["switched"])
        self.assertEqual(self.env.current, "vpn0")

    def test_cooldown_persists_across_controller_restart(self):
        self.env.probe_result["vpn0"] = False
        for _ in range(2):
            self.fo.check_once()
        self.assertEqual(self.env.current, "vpn1")
        self.assertIn(COOLDOWN_KEY, self.env.state)

        fo2 = make(self.env, self.clock)
        self.env.probe_result["vpn0"] = True
        for _ in range(3):
            res = fo2.check_once()
        self.assertEqual(res["action"], "cooldown")
        self.assertEqual(self.env.current, "vpn1")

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

    def test_switch_fn_calling_note_manual_is_ignored(self):
        env = Env()
        clock = Clock()
        fo = make(env, clock)

        def switch_and_note(iface):
            env.switch_calls.append(iface)
            env.current = iface
            fo.note_manual_switch(iface)
            return {"changed": True, "old": "vpn0", "new": iface}

        fo.switch_fn = switch_and_note
        env.probe_result["vpn0"] = False
        for _ in range(2):
            res = fo.check_once()
        self.assertTrue(res["switched"])
        self.assertEqual(env.current, "vpn1")
        st = fo.status()
        self.assertEqual(st["last_switch"]["to"], "vpn1")
        self.assertFalse(st["last_switch"]["manual"])


class TestStatus(unittest.TestCase):
    def test_status_shape(self):
        env = Env()
        fo = make(env, Clock())
        st = fo.status()
        for key in ("enabled", "dry_run", "primary", "secondary", "candidates",
                    "current", "state", "fail_count", "ok_count", "fail_threshold",
                    "ok_threshold", "cooldown", "cooldown_remaining", "in_cooldown",
                    "interval", "probe", "switching", "last_action", "last_probe",
                    "last_switch"):
            self.assertIn(key, st)
        self.assertEqual(st["state"], "primary")
        self.assertEqual(st["primary"], "vpn0")
        self.assertEqual(st["secondary"], "vpn1")
        self.assertEqual([c["name"] for c in st["candidates"]], CANDIDATES)
        self.assertEqual([c["priority"] for c in st["candidates"]], [0, 1, 2, 3])
        for key in ("ip", "port", "timeout", "tls", "mode"):
            self.assertIn(key, st["probe"])

    def test_status_after_check_reports_candidate_health(self):
        env = Env()
        fo = make(env, Clock())
        env.probe_result["vpn0"] = False
        fo.check_once()
        st = fo.status()
        cands = {c["name"]: c for c in st["candidates"]}
        self.assertFalse(cands["vpn0"]["healthy"])
        self.assertEqual(cands["vpn0"]["fail_count"], 1)
        self.assertTrue(cands["vpn1"]["healthy"])
        self.assertEqual(cands["vpn1"]["ok_count"], 1)
        self.assertEqual(st["last_probe"]["interface"], "vpn0")
        self.assertFalse(st["last_probe"]["ok"])

    def test_state_other_for_fourth_candidate(self):
        env = Env(current="awg2")
        fo = make(env, Clock())
        self.assertEqual(fo.status()["state"], "other")

    def test_compat_primary_secondary_params(self):
        env = Env()
        fo = FailoverController(primary="vpn0", secondary="awg1",
                                prober=env.prober, switch_fn=env.switch,
                                get_current=env.get, state_get=env.state_get,
                                state_set=env.state_set, clock=Clock(), mono=Clock(),
                                interval=10, fail_threshold=2, ok_threshold=3,
                                cooldown=180, startup_grace=0, logger=QuietLogger())
        self.assertEqual(fo.candidates, ["vpn0", "awg1"])
        self.assertEqual(fo.primary, "vpn0")
        self.assertEqual(fo.secondary, "awg1")

    def test_status_survives_get_current_exception(self):
        env = Env()

        def broken():
            raise RuntimeError("no current")

        fo = make(env, Clock(), get_current=broken)
        st = fo.status()
        self.assertIsNone(st["current"])
        self.assertEqual(st["state"], "other")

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
