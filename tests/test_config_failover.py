"""Тесты конфига auto-failover: FAILOVER_UPSTREAMS и дефолты."""

import importlib
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

KEYS = ("FAILOVER_UPSTREAMS", "FAILOVER_PRIMARY", "FAILOVER_SECONDARY",
        "FAILOVER_INTERVAL", "FAILOVER_FAIL_THRESHOLD", "FAILOVER_OK_THRESHOLD",
        "FAILOVER_COOLDOWN", "FAILOVER_PROBE_TIMEOUT")


def load_config_values(env=None):
    """Прочитать значения config.py с подменённым окружением и вернуть их копию."""
    env = env or {}
    saved = {k: os.environ.get(k) for k in KEYS}
    for key in KEYS:
        if key in env:
            if env[key] is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = env[key]
    try:
        import config
        cfg = importlib.reload(config)
        return {k: getattr(cfg, k) for k in KEYS}
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        import config
        importlib.reload(config)


class TestFailoverUpstreamsConfig(unittest.TestCase):
    def test_default_from_primary_secondary(self):
        cfg = load_config_values({k: None for k in KEYS})
        self.assertEqual(cfg["FAILOVER_UPSTREAMS"], ["vpn0", "awg1"])

    def test_explicit_list_and_defaults(self):
        cfg = load_config_values({
            "FAILOVER_UPSTREAMS": "vpn0, vpn1 ,awg1,awg2",
            "FAILOVER_INTERVAL": None,
            "FAILOVER_FAIL_THRESHOLD": None,
            "FAILOVER_OK_THRESHOLD": None,
            "FAILOVER_COOLDOWN": None,
            "FAILOVER_PROBE_TIMEOUT": None,
        })
        self.assertEqual(cfg["FAILOVER_UPSTREAMS"], ["vpn0", "vpn1", "awg1", "awg2"])
        self.assertEqual(cfg["FAILOVER_INTERVAL"], 10)
        self.assertEqual(cfg["FAILOVER_FAIL_THRESHOLD"], 2)
        self.assertEqual(cfg["FAILOVER_OK_THRESHOLD"], 3)
        self.assertEqual(cfg["FAILOVER_COOLDOWN"], 180)
        self.assertEqual(cfg["FAILOVER_PROBE_TIMEOUT"], 3)


if __name__ == "__main__":
    unittest.main()
