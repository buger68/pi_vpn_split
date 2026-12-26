"""Структурные проверки docker-compose.yml / awg1.conf.example для auto-failover.

Валидность compose проверяется через `docker compose config`, если docker доступен;
иначе — парсинг YAML (если установлен PyYAML) + текстовые проверки ключевых строк.
"""

import os
import shutil
import subprocess
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
COMPOSE = os.path.join(ROOT, "docker-compose.yml")
AWG_EXAMPLE = os.path.join(ROOT, "awg1.conf.example")

EXPECTED_ENV = {
    "FAILOVER_ENABLED": "1",
    "FAILOVER_PRIMARY": "vpn0",
    "FAILOVER_SECONDARY": "awg1",
    "FAILOVER_UPSTREAMS": "vpn0,vpn1,awg1,awg2",
    "FAILOVER_INTERVAL": "10",
    "FAILOVER_FAIL_THRESHOLD": "2",
    "FAILOVER_OK_THRESHOLD": "3",
    "FAILOVER_COOLDOWN": "180",
    "FAILOVER_PROBE_IP": "1.1.1.1",
    "FAILOVER_PROBE_PORT": "443",
    "FAILOVER_PROBE_TIMEOUT": "3",
    "FAILOVER_PROBE_TLS": "1",
    "FAILOVER_PROBE_MODE": "bind",
    "FAILOVER_STARTUP_GRACE": "60",
    "FAILOVER_DRY_RUN": "0",
}

AMNEZIAWG_VOLUME = "/opt/amneziawg:/opt/amneziawg:ro"


def _read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def _docker_compose_available():
    if not shutil.which("docker"):
        return False
    try:
        r = subprocess.run(["docker", "compose", "version"],
                           capture_output=True, text=True, timeout=15)
        return r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


class TestComposeFailover(unittest.TestCase):
    def setUp(self):
        self.text = _read(COMPOSE)

    def test_failover_env_present(self):
        for key, value in EXPECTED_ENV.items():
            self.assertIn(f"- {key}={value}", self.text,
                          f"в docker-compose.yml нет {key}={value}")

    def test_amneziawg_binaries_volume_readonly(self):
        self.assertIn(f"- {AMNEZIAWG_VOLUME}", self.text)

    def test_upstream_extra_has_vpn1_and_awg2(self):
        import json
        path = os.path.join(ROOT, "upstream-extra.json")
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        self.assertIn("vpn1", data)
        self.assertIn("awg2", data)
        self.assertEqual(data["vpn1"]["endpoint"], "13.143.175.34:443")
        self.assertEqual(data["awg2"]["endpoint"], "13.143.175.34:42535")

    def test_yaml_parses_and_has_expected_structure(self):
        try:
            import yaml
        except ImportError:  # pragma: no cover - зависит от окружения
            self.skipTest("PyYAML не установлен")

        data = yaml.safe_load(self.text)
        self.assertIn("services", data)
        svc = data["services"].get("dns-vpn-gateway")
        self.assertIsNotNone(svc)

        env = svc.get("environment") or []
        env_map = {}
        for item in env:
            key, _, value = str(item).partition("=")
            env_map[key] = value
        for key, value in EXPECTED_ENV.items():
            self.assertEqual(env_map.get(key), value, key)

        self.assertIn(AMNEZIAWG_VOLUME, svc.get("volumes") or [])

    @unittest.skipUnless(_docker_compose_available(), "docker compose недоступен")
    def test_docker_compose_config_is_valid(self):
        r = subprocess.run(
            ["docker", "compose", "-f", COMPOSE, "config"],
            capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        out = r.stdout
        self.assertIn("FAILOVER_SECONDARY: awg1", out)
        # `docker compose config` нормализует volume в структурный YAML,
        # поэтому проверяем source/target и read_only по отдельности
        self.assertIn("source: /opt/amneziawg", out)
        self.assertIn("target: /opt/amneziawg", out)
        self.assertRegex(out, r"target: /opt/amneziawg\s*\n\s*read_only: true")


class TestAwgExampleConf(unittest.TestCase):
    def setUp(self):
        self.text = _read(AWG_EXAMPLE)

    def test_table_off_prevents_full_tunnel(self):
        self.assertRegex(self.text, r"(?m)^\s*Table\s*=\s*off\s*$")

    def test_allowed_ips(self):
        self.assertIn("AllowedIPs = 0.0.0.0/0", self.text)

    def test_no_private_key_leaked(self):
        self.assertIn("<CLIENT_PRIVATE_KEY>", self.text)
        self.assertIn("<SERVER_PUBLIC_KEY>", self.text)
        self.assertIn("<PRESHARED_KEY>", self.text)


if __name__ == "__main__":
    unittest.main()
