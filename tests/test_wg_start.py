"""Тесты start() WireGuardManager: quick-ошибка + проверка применения конфига."""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from wg_manager import WireGuardManager  # noqa: E402


class WgStartTests(unittest.TestCase):
    def _mgr(self, show_rcs, quick_rc=1, userspace_rc=0):
        mgr = WireGuardManager(interface="awg1", tool="awg")
        mgr.config_path = "/nonexistent/awg1.conf"
        mgr.has_config = lambda: True
        mgr.quick_bin = "awg-quick"
        mgr.show_bin = "awg"
        mgr.userspace_bin = "amneziawg-go"
        seq = list(show_rcs)
        calls = []

        def fake_run(cmd, timeout=20, check=True):
            calls.append(cmd)
            if cmd[0] == "ip" and cmd[1] == "link" and cmd[2] == "show":
                return "", "", 1
            if cmd[0] == "awg-quick":
                return "", "quick err", quick_rc
            if cmd[0] == "amneziawg-go":
                return "", "", userspace_rc
            if cmd[0] == "awg" and cmd[1] == "show":
                rc = seq.pop(0) if seq else 1
                return "", "", rc
            return "", "", 0

        mgr._run = fake_run
        return mgr, calls

    def test_quick_success(self):
        mgr, calls = self._mgr(show_rcs=[], quick_rc=0)
        ok, msg = mgr.start()
        self.assertTrue(ok)
        self.assertIn("quick", msg)
        self.assertNotIn(["amneziawg-go", "awg1"], calls)

    def test_quick_error_but_config_applied_is_success(self):
        mgr, calls = self._mgr(show_rcs=[0])
        ok, msg = mgr.start()
        self.assertTrue(ok)
        self.assertIn("конфиг применён", msg)
        self.assertNotIn(["amneziawg-go", "awg1"], calls)

    def test_partial_up_falls_back_to_userspace(self):
        mgr, calls = self._mgr(show_rcs=[1, 0])
        ok, msg = mgr.start()
        self.assertTrue(ok)
        self.assertIn("userspace", msg)
        self.assertIn(["amneziawg-go", "awg1"], calls)
        self.assertIn(["awg", "setconf", "awg1", "/nonexistent/awg1.conf"], calls)

    def test_userspace_error_reports_failure(self):
        mgr, _ = self._mgr(show_rcs=[1], userspace_rc=1)
        ok, msg = mgr.start()
        self.assertFalse(ok)
        self.assertIn("Ошибка запуска", msg)

    def test_userspace_without_applied_config_reports_failure(self):
        mgr, _ = self._mgr(show_rcs=[1, 1])
        ok, msg = mgr.start()
        self.assertFalse(ok)
        self.assertIn("userspace", msg)


if __name__ == "__main__":
    unittest.main()
