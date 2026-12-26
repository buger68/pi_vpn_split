"""Flask test-client для /api/vpn/failover и /api/vpn/failover/check.

Контроллер подменяется фейком: проверяем контракт HTTP-слоя (коды, JSON,
проброс enabled/dry_run, 409 при kill-switch), без реального failover.
"""

import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TESTS = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
sys.path.insert(0, TESTS)

import web_ui  # noqa: E402
from test_failover import Clock, Env, make  # noqa: E402


class FakeFailover:
    def __init__(self, current="vpn0"):
        self.current = current
        self.enabled = True
        self.dry_run = False
        self.check_calls = 0
        self.check_result = {"action": "candidate_ok", "switched": False}

    def status(self):
        return {
            "enabled": self.enabled,
            "dry_run": self.dry_run,
            "primary": "vpn0",
            "secondary": "awg1",
            "current": self.current,
            "state": "primary" if self.current == "vpn0" else "secondary",
            "fail_count": 0,
            "ok_count": 0,
            "fail_threshold": 3,
            "ok_threshold": 3,
            "cooldown": 300,
            "cooldown_until": 0.0,
            "cooldown_remaining": 0,
            "in_cooldown": False,
            "interval": 30,
            "probe": {"ip": "1.1.1.1", "port": 443, "timeout": 5,
                      "tls": True, "mode": "bind"},
            "switching": False,
            "last_action": "none",
            "last_error": "",
            "last_probe": None,
            "last_switch": None,
        }

    def set_enabled(self, enabled):
        self.enabled = bool(enabled)

    def set_dry_run(self, dry_run):
        self.dry_run = bool(dry_run)

    def check_once(self):
        self.check_calls += 1
        return dict(self.check_result)


class FailoverApiBase(unittest.TestCase):
    def setUp(self):
        self._saved_failover = web_ui.failover
        self._saved_hard = web_ui.failover_hard_disabled
        self.fake = FakeFailover()
        web_ui.failover = self.fake
        web_ui.failover_hard_disabled = False
        self.client = web_ui.app.test_client()

    def tearDown(self):
        web_ui.failover = self._saved_failover
        web_ui.failover_hard_disabled = self._saved_hard


class TestFailoverStatusEndpoint(FailoverApiBase):
    def test_get_returns_200_and_status(self):
        r = self.client.get("/api/vpn/failover")
        self.assertEqual(r.status_code, 200)
        data = r.get_json()
        self.assertTrue(data["enabled"])
        self.assertFalse(data["dry_run"])
        self.assertEqual(data["current"], "vpn0")
        self.assertEqual(data["primary"], "vpn0")
        self.assertEqual(data["secondary"], "awg1")
        self.assertIn("probe", data)

    def test_get_without_controller_returns_500(self):
        web_ui.failover = None
        r = self.client.get("/api/vpn/failover")
        self.assertEqual(r.status_code, 500)
        self.assertIn("error", r.get_json())


class TestFailoverConfigEndpoint(FailoverApiBase):
    def test_post_enabled_and_dry_run(self):
        r = self.client.post("/api/vpn/failover",
                             json={"enabled": False, "dry_run": True})
        self.assertEqual(r.status_code, 200)
        data = r.get_json()
        self.assertEqual(data["status"], "ok")
        self.assertFalse(data["enabled"])
        self.assertTrue(data["dry_run"])
        self.assertFalse(self.fake.enabled)
        self.assertTrue(self.fake.dry_run)

    def test_post_dry_run_does_not_touch_enabled(self):
        r = self.client.post("/api/vpn/failover", json={"dry_run": True})
        self.assertEqual(r.status_code, 200)
        self.assertTrue(self.fake.enabled)
        self.assertTrue(self.fake.dry_run)

    def test_post_empty_body_is_ok_and_noop(self):
        r = self.client.post("/api/vpn/failover", json={})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["status"], "ok")
        self.assertTrue(self.fake.enabled)
        self.assertFalse(self.fake.dry_run)

    def test_post_rejected_with_409_when_hard_disabled(self):
        web_ui.failover_hard_disabled = True
        r = self.client.post("/api/vpn/failover", json={"enabled": True})
        self.assertEqual(r.status_code, 409)
        self.assertIn("FAILOVER_ENABLED=0", r.get_json()["error"])
        # kill-switch не должен включать контроллер
        self.assertTrue(self.fake.enabled)

    def test_post_without_controller_returns_500(self):
        web_ui.failover = None
        r = self.client.post("/api/vpn/failover", json={"enabled": True})
        self.assertEqual(r.status_code, 500)


class TestFailoverCheckEndpoint(FailoverApiBase):
    def test_post_check_runs_once_and_returns_result_and_state(self):
        r = self.client.post("/api/vpn/failover/check")
        self.assertEqual(r.status_code, 200)
        data = r.get_json()
        self.assertEqual(data["status"], "ok")
        self.assertTrue(data["result"]["switched"] is False)
        self.assertEqual(data["result"]["action"], "candidate_ok")
        self.assertEqual(data["state"]["current"], "vpn0")
        self.assertEqual(self.fake.check_calls, 1)

    def test_post_check_without_controller_returns_500(self):
        web_ui.failover = None
        r = self.client.post("/api/vpn/failover/check")
        self.assertEqual(r.status_code, 500)


class TestFailoverApiWithRealController(unittest.TestCase):
    """Интеграция HTTP-слоя с настоящим FailoverController (без сети/root)."""

    def setUp(self):
        self._saved_failover = web_ui.failover
        self._saved_hard = web_ui.failover_hard_disabled
        self.env = Env()
        self.fo = make(self.env, Clock())
        web_ui.failover = self.fo
        web_ui.failover_hard_disabled = False
        self.client = web_ui.app.test_client()

    def tearDown(self):
        web_ui.failover = self._saved_failover
        web_ui.failover_hard_disabled = self._saved_hard

    def test_get_real_status_is_json_serializable_and_complete(self):
        r = self.client.get("/api/vpn/failover")
        self.assertEqual(r.status_code, 200)
        data = r.get_json()
        self.assertEqual(data["primary"], "vpn0")
        self.assertEqual(data["secondary"], "vpn1")
        self.assertEqual(data["current"], "vpn0")
        self.assertEqual(data["state"], "primary")
        # prober здесь — функция-фейк без атрибутов ip/port, но форма ответа полная
        for key in ("ip", "port", "timeout", "tls", "mode"):
            self.assertIn(key, data["probe"])

    def test_post_real_toggle_changes_controller(self):
        r = self.client.post("/api/vpn/failover",
                             json={"enabled": False, "dry_run": True})
        self.assertEqual(r.status_code, 200)
        self.assertFalse(self.fo.enabled)
        self.assertTrue(self.fo.dry_run)
        self.assertFalse(r.get_json()["enabled"])
        self.assertTrue(r.get_json()["dry_run"])

    def test_post_check_real_runs_one_check(self):
        self.env.probe_result["vpn0"] = True
        r = self.client.post("/api/vpn/failover/check")
        self.assertEqual(r.status_code, 200)
        data = r.get_json()
        self.assertEqual(data["result"]["action"], "candidate_ok")
        self.assertEqual(data["state"]["fail_count"], 0)
        self.assertEqual(set(self.env.probe_calls), {"vpn0", "vpn1", "awg1", "awg2"})


if __name__ == "__main__":
    unittest.main()
