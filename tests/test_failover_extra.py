"""Дополнительные тесты auto-failover: пробелы покрытия и edge-cases.

Файл отдельный, чтобы не менять базовый набор tests/test_failover.py:
переиспользуем его Env/Clock/make. Все проверки — без сети, root и реального switch.
"""

import contextlib
import io
import os
import socket
import ssl
import sys
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TESTS = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
sys.path.insert(0, TESTS)

from failover import COOLDOWN_KEY, FailoverLogger, Prober  # noqa: E402
from test_failover import Clock, Env, QuietLogger, make  # noqa: E402


class EnvExtra(Env):
    """Env + управляемые результаты start/prepare (для веток _start_secondary)."""

    def __init__(self, current="vpn0"):
        super().__init__(current=current)
        self.start_result = (True, "ok")
        self.start_raises = False
        self.prepare_raises = False

    def start(self, iface):
        self.start_calls.append(iface)
        if self.start_raises:
            raise RuntimeError("start boom")
        return self.start_result

    def prepare(self, iface):
        self.prepare_calls.append(iface)
        if self.prepare_raises:
            raise RuntimeError("prepare boom")


def make_extra(**overrides):
    env = overrides.pop("env", None) or EnvExtra()
    clock = overrides.pop("clock", None) or Clock()
    return env, clock, make(env, clock, **overrides)


class TestCounterReset(unittest.TestCase):
    def test_primary_success_resets_fail_count(self):
        env, clock, fo = make_extra(fail_threshold=3)
        env.probe_result["vpn0"] = False
        for _ in range(2):
            fo.check_once()
        self.assertEqual(fo.status()["fail_count"], 2)

        env.probe_result["vpn0"] = True
        res = fo.check_once()
        self.assertEqual(res["action"], "candidate_ok")
        self.assertEqual(fo.status()["fail_count"], 0)

        # после сброса снова нужны полные N фейлов, а не один
        env.probe_result["vpn0"] = False
        for _ in range(2):
            res = fo.check_once()
        self.assertEqual(res["action"], "candidate_fail")
        self.assertEqual(env.switch_calls, [])
        self.assertEqual(fo.status()["fail_count"], 2)

    def test_secondary_failure_resets_ok_count(self):
        env, clock, fo = make_extra(env=EnvExtra(current="awg1"),
                                    candidates=["vpn0", "awg1"])
        env.probe_result["vpn0"] = False  # чтобы не было upgrade на vpn0
        for _ in range(2):
            res = fo.check_once()
        self.assertEqual(res["action"], "candidate_ok")
        self.assertEqual(fo.status()["ok_count"], 2)

        env.probe_result["awg1"] = False
        res = fo.check_once()
        self.assertEqual(res["action"], "candidate_fail")
        self.assertEqual(fo.status()["ok_count"], 0)

        env.probe_result["awg1"] = True
        res = fo.check_once()
        self.assertEqual(res["action"], "candidate_ok")
        self.assertEqual(fo.status()["ok_count"], 1)

    def test_primary_still_down_resets_ok_count(self):
        env, clock, fo = make_extra(env=EnvExtra(current="awg1"),
                                    candidates=["vpn0", "awg1"])
        env.probe_result["vpn0"] = False
        for _ in range(3):
            res = fo.check_once()
        self.assertEqual(res["action"], "candidate_ok")
        cands = {c["name"]: c for c in fo.status()["candidates"]}
        self.assertEqual(cands["vpn0"]["ok_count"], 0)
        self.assertEqual(cands["vpn0"]["fail_count"], 3)
        self.assertEqual(env.switch_calls, [])

    def test_other_interface_resets_counters_and_ignores(self):
        env, clock, fo = make_extra(env=EnvExtra(current="wg0"))
        env.probe_result["vpn0"] = False
        for _ in range(5):
            res = fo.check_once()
        self.assertEqual(res["action"], "other")
        self.assertEqual(res["current"], "wg0")
        self.assertEqual(env.probe_calls, [])
        self.assertEqual(env.switch_calls, [])
        self.assertEqual(fo.status()["fail_count"], 0)


class TestCooldownBothDirections(unittest.TestCase):
    def test_cooldown_blocks_reverse_switch_after_return(self):
        env, clock, fo = make_extra(env=EnvExtra(current="awg1"))
        # возврат на приоритетный vpn0 после ok_threshold успешных проб
        for _ in range(3):
            res = fo.check_once()
        self.assertTrue(res["switched"])
        self.assertEqual(res["action"], "upgrade:vpn0")
        self.assertEqual(env.current, "vpn0")
        self.assertEqual(env.switch_calls, ["vpn0"])

        # primary тут же снова упал, остальные здоровы — уходим с мёртвого primary,
        # cooldown не должен блокировать уход (защищает только возврат на приоритетный)
        env.probe_result["vpn0"] = False
        for _ in range(2):
            res = fo.check_once()
        self.assertEqual(res["action"], "failover:vpn1")
        self.assertEqual(env.current, "vpn1")
        self.assertEqual(env.switch_calls, ["vpn0", "vpn1"])

    def test_cooldown_persists_across_controller_restart(self):
        env, clock, fo = make_extra()
        env.probe_result["vpn0"] = False
        for _ in range(2):
            fo.check_once()
        self.assertEqual(env.current, "vpn1")
        self.assertIn(COOLDOWN_KEY, env.state)

        # «рестарт контейнера»: новый контроллер, тот же upstream.json
        fo2 = make(env, clock)
        env.probe_result["vpn0"] = True
        for _ in range(3):
            res = fo2.check_once()
        self.assertEqual(res["action"], "cooldown")
        self.assertEqual(env.current, "vpn1")
        self.assertEqual(env.switch_calls, ["vpn1"])


class TestSecondaryDownLogic(unittest.TestCase):
    def test_secondary_down_but_primary_healthy_returns_to_primary(self):
        """Если активный резерв умер, а primary здоров — надо вернуться на primary.

        Сейчас _check_secondary() при неудачной пробе secondary сразу возвращает
        secondary_down и primary вообще не проверяет, поэтому шлюз остаётся на
        мёртвом туннеле. Тест намеренно падает (баг логики).
        """
        env, clock, fo = make_extra(env=EnvExtra(current="awg1"))
        env.probe_result["awg1"] = False
        env.probe_result["vpn0"] = True

        results = [fo.check_once() for _ in range(5)]

        self.assertIn(
            "vpn0", env.probe_calls,
            "при упавшем secondary контроллер не проверяет здоровье primary",
        )
        self.assertTrue(any(r["switched"] for r in results))
        self.assertEqual(env.switch_calls, ["vpn0"])
        self.assertEqual(env.current, "vpn0")


class TestSwitchAndStartEdgeCases(unittest.TestCase):
    def test_switch_fn_calling_note_manual_is_ignored(self):
        """main.switch_upstream в конце зовёт note_manual_switch и при авто-switch.

        Флаг _switching должен не дать авто-переключению поставить себе manual-cooldown
        и перезаписать last_switch.
        """
        env = EnvExtra()
        clock = Clock()
        fo = make(env, clock)

        def switch_and_note(iface):
            env.switch_calls.append(iface)
            env.current = iface
            fo.note_manual_switch(iface)  # как в main.switch_upstream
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

    def test_no_switch_fn_reports_switch_error(self):
        env, clock, fo = make_extra(switch_fn=None)
        env.probe_result["vpn0"] = False
        for _ in range(2):
            res = fo.check_once()
        self.assertEqual(res["action"], "switch_error")
        self.assertIn("switch_fn", res["error"])
        self.assertNotIn(COOLDOWN_KEY, env.state)
        self.assertEqual(env.current, "vpn0")

    def test_start_exception_does_not_crash_and_skips_prepare(self):
        env, clock, fo = make_extra()
        env.probe_result = {name: False for name in ("vpn0", "vpn1", "awg1", "awg2")}
        env.start_raises = True
        for _ in range(2):
            res = fo.check_once()
        # start упал — исключение проглочено, prepare не вызывается, switch нет
        self.assertEqual(res["action"], "all_down")
        self.assertIn("vpn1", env.start_calls)
        self.assertEqual(env.prepare_calls, [])
        self.assertEqual(env.current, "vpn0")

    def test_prepare_exception_does_not_crash(self):
        env, clock, fo = make_extra()
        env.probe_result["vpn0"] = False
        env.prepare_raises = True
        for _ in range(2):
            res = fo.check_once()
        self.assertTrue(res["switched"])
        self.assertEqual(env.prepare_calls, ["vpn1"])
        self.assertEqual(env.current, "vpn1")

    def test_dry_run_does_not_start_or_prepare_secondary(self):
        """README: dry-run — «только логировать решения, не переключать».

        В dry-run не поднимаем secondary и не чистим full-tunnel правила.
        """
        env, clock, fo = make_extra(dry_run=True)
        env.probe_result["vpn0"] = False
        for _ in range(2):
            res = fo.check_once()
        self.assertEqual(res["action"], "dry_run")
        self.assertEqual(env.switch_calls, [])
        self.assertEqual(env.start_calls, [])
        self.assertEqual(env.prepare_calls, [])

    def test_switch_fn_exception_is_handled_as_switch_error(self):
        """Исключение из switch_fn не должно вылетать наружу (иначе /check → 500).

        _do_switch ловит исключения switch_fn и рапортует switch_error без cooldown.
        """
        env = EnvExtra()

        def boom(iface):
            env.switch_calls.append(iface)
            raise RuntimeError("switch boom")

        clock = Clock()
        fo = make(env, clock, switch_fn=boom)
        env.probe_result["vpn0"] = False
        try:
            for _ in range(2):
                res = fo.check_once()
        except Exception as exc:  # noqa: BLE001 - фиксируем текущее поведение
            self.fail(f"switch_fn exception propagated: {exc!r}")
        self.assertEqual(res["action"], "switch_error")
        self.assertNotIn(COOLDOWN_KEY, env.state)


class TestStatusAndStateErrors(unittest.TestCase):
    def test_status_survives_get_current_exception(self):
        env = EnvExtra()

        def broken():
            raise RuntimeError("no current")

        fo = make(env, Clock(), get_current=broken)
        st = fo.status()
        self.assertIsNone(st["current"])
        self.assertEqual(st["state"], "other")

    def test_status_survives_state_get_exception(self):
        env = EnvExtra()

        def broken():
            raise RuntimeError("no state")

        fo = make(env, Clock(), state_get=broken)
        st = fo.status()
        self.assertEqual(st["cooldown_until"], 0.0)
        self.assertFalse(st["in_cooldown"])

    def test_invalid_cooldown_value_ignored(self):
        env = EnvExtra()
        env.state[COOLDOWN_KEY] = "not-a-number"
        fo = make(env, Clock())
        self.assertEqual(fo.status()["cooldown_until"], 0.0)
        self.assertFalse(fo.status()["in_cooldown"])

    def test_cooldown_save_failure_does_not_break_switch(self):
        env = EnvExtra()

        def broken_set(**kw):
            raise RuntimeError("disk full")

        fo = make(env, Clock(), state_set=broken_set)
        env.probe_result["vpn0"] = False
        for _ in range(2):
            res = fo.check_once()
        self.assertTrue(res["switched"])
        self.assertEqual(env.current, "vpn1")
        self.assertEqual(fo.status()["last_action"], "failover:vpn1")


class TestLogger(unittest.TestCase):
    def test_logger_prefixes_and_levels(self):
        logger = FailoverLogger(prefix="[TEST]")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            logger.info("hello %s", "world")
            logger.warning("warn")
            logger.error("err")
            logger.debug("debug is silent")
        out = buf.getvalue()
        self.assertIn("[TEST] hello world", out)
        self.assertIn("[TEST] WARN: warn", out)
        self.assertIn("[TEST] ERROR: err", out)
        self.assertNotIn("debug is silent", out)


class TestLocalStateAndLifecycle(unittest.TestCase):
    def test_local_state_without_injected_storage(self):
        env = EnvExtra()
        clock = Clock()
        fo = make(env, clock, state_get=None, state_set=None,
                  fail_threshold=1)
        env.probe_result["vpn0"] = False
        res = fo.check_once()
        self.assertTrue(res["switched"])
        self.assertIn(COOLDOWN_KEY, fo._local_state)
        self.assertTrue(fo.status()["in_cooldown"])

    def test_start_is_idempotent_and_stop_joins(self):
        env, clock, fo = make_extra(interval=30)
        fo.start()
        thread = fo._thread
        self.assertIsNotNone(thread)
        self.assertTrue(thread.is_alive())
        fo.start()  # второй start не создаёт новый поток
        self.assertIs(fo._thread, thread)
        fo.stop(timeout=2)
        self.assertFalse(thread.is_alive())

    def test_loop_catches_check_once_exceptions(self):
        env, clock, fo = make_extra()
        calls = []

        def flaky():
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("boom")

        fo.check_once = flaky

        class StopAfterTwo:
            def __init__(self):
                self.n = 0

            def wait(self, interval):
                self.n += 1
                return self.n > 2

        fo._stop_event = StopAfterTwo()
        fo._loop()  # не должно вылететь исключение
        self.assertEqual(len(calls), 2)

    def test_start_iface_none_is_allowed(self):
        env, clock, fo = make_extra(start_iface=None)
        env.probe_result["vpn0"] = False
        for _ in range(2):
            res = fo.check_once()
        self.assertTrue(res["switched"])
        self.assertEqual(env.current, "vpn1")

    def test_start_returning_false_skips_candidate_in_recovery(self):
        env, clock, fo = make_extra()
        env.probe_result = {name: False for name in ("vpn0", "vpn1", "awg1", "awg2")}
        env.start_result = False  # не tuple: сработает else-ветка с warning
        for _ in range(2):
            res = fo.check_once()
        self.assertEqual(res["action"], "all_down")
        self.assertIn("vpn1", env.start_calls)
        self.assertEqual(env.prepare_calls, [])
        self.assertEqual(env.current, "vpn0")


class FakeSock:
    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True


class RouteRunner:
    """Фейковый subprocess.run для `ip route show/replace/del`."""

    def __init__(self, existing="", replace_rc=0, delete_raises=False):
        self.existing = existing
        self.replace_rc = replace_rc
        self.delete_raises = delete_raises
        self.calls = []

    def __call__(self, cmd, **kwargs):
        self.calls.append(cmd)
        res = type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()
        if cmd[2] == "show":
            res.stdout = self.existing
        elif cmd[2] == "replace":
            res.returncode = self.replace_rc
        elif cmd[2] == "del" and self.delete_raises:
            raise OSError("del failed")
        return res

    def ops(self):
        return [c[2] for c in self.calls]


class TestProber(unittest.TestCase):
    def test_empty_interface_is_false(self):
        p = Prober(logger=QuietLogger())
        self.assertFalse(p.probe(""))
        self.assertFalse(p.probe(None))
        self.assertFalse(p.probe("   "))

    def test_bind_open_exception_is_false(self):
        p = Prober(logger=QuietLogger())
        with mock.patch.object(p, "_open", side_effect=OSError("no route")):
            self.assertFalse(p.probe("vpn0"))

    def test_call_delegates_to_probe(self):
        p = Prober(logger=QuietLogger())
        with mock.patch.object(p, "probe", return_value=True) as probe:
            self.assertTrue(p("vpn0"))
        probe.assert_called_once_with("vpn0")

    def test_bind_success_path(self):
        p = Prober(logger=QuietLogger())
        sock = FakeSock()
        with mock.patch.object(p, "_open", return_value=sock) as opened, \
                mock.patch.object(p, "_handshake", return_value=True) as hs:
            self.assertTrue(p.probe("vpn0"))
        opened.assert_called_once_with("vpn0")
        hs.assert_called_once_with(sock, "vpn0")

    def test_open_sets_device_and_timeout(self):
        p = Prober(ip="1.2.3.4", port=8443, timeout=2, logger=QuietLogger())
        fake_sock = mock.Mock()
        with mock.patch("failover.socket.socket", return_value=fake_sock):
            sock = p._open("vpn0")
        self.assertIs(sock, fake_sock)
        fake_sock.settimeout.assert_called_once_with(2)
        fake_sock.setsockopt.assert_called_once_with(
            socket.SOL_SOCKET, getattr(socket, "SO_BINDTODEVICE", 25), b"vpn0")
        fake_sock.connect.assert_called_once_with(("1.2.3.4", 8443))

    def test_open_without_iface_skips_bind(self):
        p = Prober(logger=QuietLogger())
        fake_sock = mock.Mock()
        with mock.patch("failover.socket.socket", return_value=fake_sock):
            p._open(None)
        fake_sock.setsockopt.assert_not_called()

    def test_handshake_tls_success(self):
        p = Prober(tls=True, logger=QuietLogger())
        wrapped = mock.Mock()
        ctx = mock.Mock()
        ctx.wrap_socket.return_value = wrapped
        with mock.patch("failover.ssl.SSLContext", return_value=ctx) as ctx_cls:
            self.assertTrue(p._handshake(mock.Mock(), "vpn0"))
        ctx_cls.assert_called_once_with(ssl.PROTOCOL_TLS_CLIENT)
        self.assertFalse(ctx.check_hostname)
        self.assertEqual(ctx.verify_mode, ssl.CERT_NONE)
        ctx.wrap_socket.assert_called_once()
        wrapped.do_handshake.assert_called_once()
        wrapped.close.assert_called_once()

    def test_route_mode_success_adds_and_removes_route(self):
        p = Prober(mode="route", logger=QuietLogger())
        runner = RouteRunner()
        with mock.patch("failover.subprocess.run", side_effect=runner) as run, \
                mock.patch.object(p, "_open", return_value=FakeSock()) as opened, \
                mock.patch.object(p, "_handshake", return_value=True):
            self.assertTrue(p.probe("vpn0"))
        self.assertEqual(runner.ops(), ["show", "replace", "del"])
        self.assertEqual(run.call_args_list[1].args[0][2], "replace")
        self.assertEqual(run.call_args_list[2].args[0][2], "del")
        opened.assert_called_once_with(None)

    def test_route_mode_add_failure_is_false_without_delete(self):
        p = Prober(mode="route", logger=QuietLogger())
        runner = RouteRunner(replace_rc=1)
        with mock.patch("failover.subprocess.run", side_effect=runner):
            self.assertFalse(p.probe("vpn0"))
        self.assertEqual(runner.ops(), ["show", "replace"])

    def test_route_mode_exception_still_removes_route(self):
        p = Prober(mode="route", logger=QuietLogger())
        runner = RouteRunner()
        with mock.patch("failover.subprocess.run", side_effect=runner), \
                mock.patch.object(p, "_open", side_effect=OSError("boom")):
            self.assertFalse(p.probe("vpn0"))
        self.assertEqual(runner.ops(), ["show", "replace", "del"])

    def test_route_mode_delete_exception_is_swallowed(self):
        p = Prober(mode="route", logger=QuietLogger())
        runner = RouteRunner(delete_raises=True)
        with mock.patch("failover.subprocess.run", side_effect=runner), \
                mock.patch.object(p, "_open", return_value=FakeSock()), \
                mock.patch.object(p, "_handshake", return_value=True):
            self.assertTrue(p.probe("vpn0"))

    def test_route_mode_existing_own_route_is_reused(self):
        p = Prober(mode="route", logger=QuietLogger())
        runner = RouteRunner(existing="1.1.1.1 dev vpn0 scope link")
        with mock.patch("failover.subprocess.run", side_effect=runner), \
                mock.patch.object(p, "_open", return_value=FakeSock()) as opened, \
                mock.patch.object(p, "_handshake", return_value=True):
            self.assertTrue(p.probe("vpn0"))
        self.assertEqual(runner.ops(), ["show"])
        opened.assert_called_once_with(None)

    def test_route_mode_existing_foreign_route_is_refused(self):
        p = Prober(mode="route", logger=QuietLogger())
        runner = RouteRunner(existing="1.1.1.1 dev eth0 scope link")
        with mock.patch("failover.subprocess.run", side_effect=runner), \
                mock.patch.object(p, "_open") as opened:
            self.assertFalse(p.probe("vpn0"))
        self.assertEqual(runner.ops(), ["show"])
        opened.assert_not_called()

    def test_handshake_tcp_closes_socket(self):
        p = Prober(tls=False, logger=QuietLogger())
        sock = FakeSock()
        self.assertTrue(p._handshake(sock, "vpn0"))
        self.assertTrue(sock.closed)

    def test_handshake_exception_closes_socket(self):
        p = Prober(tls=True, logger=QuietLogger())
        sock = mock.Mock()
        with mock.patch("failover.ssl.SSLContext", side_effect=RuntimeError("boom")):
            self.assertFalse(p._handshake(sock, "vpn0"))
        sock.close.assert_called_once()

    def test_handshake_exception_on_close_is_swallowed(self):
        p = Prober(tls=True, logger=QuietLogger())
        sock = mock.Mock()
        sock.close.side_effect = RuntimeError("close failed")
        with mock.patch("failover.ssl.SSLContext", side_effect=RuntimeError("boom")):
            self.assertFalse(p._handshake(sock, "vpn0"))
        sock.close.assert_called_once()


if __name__ == "__main__":
    unittest.main()
