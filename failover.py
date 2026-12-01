"""Auto-failover между upstream'ами: primary (VLESS tun vpn0) и secondary (AmneziaWG awg1).

Контроллер — daemon-thread, все внешние эффекты инжектируются (prober, switch_fn,
get_current, start_iface, prepare_iface, state_get/set, clock/mono, logger), поэтому
логика тестируется без сети и без root.

Проба обязана проверять данные, а не «интерфейс up»: TCP-connect через tun `vpn0`
локально терминируется Xray (~0.1 мс) и не отражает здоровье туннеля. Поэтому по
умолчанию делается TLS-handshake внутри сокета, привязанного к интерфейсу
(SO_BINDTODEVICE), до FAILOVER_PROBE_IP:PORT; сертификат не проверяется.
"""

import socket
import ssl
import subprocess
import threading
import time

try:
    from config import (FAILOVER_ENABLED, FAILOVER_PRIMARY, FAILOVER_SECONDARY,
                        FAILOVER_INTERVAL, FAILOVER_FAIL_THRESHOLD, FAILOVER_OK_THRESHOLD,
                        FAILOVER_COOLDOWN, FAILOVER_PROBE_IP, FAILOVER_PROBE_PORT,
                        FAILOVER_PROBE_TIMEOUT, FAILOVER_PROBE_TLS, FAILOVER_PROBE_MODE,
                        FAILOVER_STARTUP_GRACE, FAILOVER_DRY_RUN)
except ImportError:  # pragma: no cover - модуль всегда лежит рядом с config.py
    FAILOVER_ENABLED = True
    FAILOVER_PRIMARY = "vpn0"
    FAILOVER_SECONDARY = "awg1"
    FAILOVER_INTERVAL = 30
    FAILOVER_FAIL_THRESHOLD = 3
    FAILOVER_OK_THRESHOLD = 3
    FAILOVER_COOLDOWN = 300
    FAILOVER_PROBE_IP = "1.1.1.1"
    FAILOVER_PROBE_PORT = 443
    FAILOVER_PROBE_TIMEOUT = 5
    FAILOVER_PROBE_TLS = True
    FAILOVER_PROBE_MODE = "bind"
    FAILOVER_STARTUP_GRACE = 60
    FAILOVER_DRY_RUN = False

# Ключ cooldown в upstream.json (переживает рестарт контейнера)
COOLDOWN_KEY = "failover_cooldown_until"

SO_BINDTODEVICE = getattr(socket, "SO_BINDTODEVICE", 25)


class FailoverLogger:
    """Минимальный логгер в стиле проекта (print с префиксом)."""

    def __init__(self, prefix="[FAILOVER]"):
        self.prefix = prefix

    def _log(self, level, msg, *args):
        text = (msg % args) if args else msg
        print(f"{self.prefix} {level}{text}")

    def debug(self, msg, *args):
        pass

    def info(self, msg, *args):
        self._log("", msg, *args)

    def warning(self, msg, *args):
        self._log("WARN: ", msg, *args)

    def error(self, msg, *args):
        self._log("ERROR: ", msg, *args)


class Prober:
    """Проверка реального egress через интерфейс.

    mode="bind": SO_BINDTODEVICE на сокете (основной режим).
    mode="route": временный /32-маршрут на probe-IP через интерфейс, затем TCP/TLS.
    """

    def __init__(self, ip=FAILOVER_PROBE_IP, port=FAILOVER_PROBE_PORT,
                 timeout=FAILOVER_PROBE_TIMEOUT, tls=FAILOVER_PROBE_TLS,
                 mode=FAILOVER_PROBE_MODE, logger=None):
        self.ip = ip
        self.port = int(port)
        self.timeout = timeout
        self.tls = tls
        self.mode = (mode or "bind").lower()
        self.logger = logger or FailoverLogger()

    def __call__(self, iface: str) -> bool:
        return self.probe(iface)

    def probe(self, iface: str) -> bool:
        iface = (iface or "").strip()
        if not iface:
            return False
        if self.mode == "route":
            return self._probe_via_route(iface)
        return self._probe_via_bind(iface)

    # ---------- режимы ----------
    def _probe_via_bind(self, iface: str) -> bool:
        try:
            sock = self._open(iface)
        except Exception as e:
            self.logger.debug("probe %s: %s", iface, e)
            return False
        return self._handshake(sock, iface)

    def _probe_via_route(self, iface: str) -> bool:
        target = f"{self.ip}/32"
        added = False
        try:
            r = subprocess.run(["ip", "route", "replace", target, "dev", iface],
                               capture_output=True, text=True, timeout=self.timeout)
            added = r.returncode == 0
            if not added:
                return False
            sock = self._open(None)
            return self._handshake(sock, iface)
        except Exception as e:
            self.logger.debug("probe route %s: %s", iface, e)
            return False
        finally:
            if added:
                try:
                    subprocess.run(["ip", "route", "del", target, "dev", iface],
                                   capture_output=True, timeout=self.timeout)
                except Exception:
                    pass

    # ---------- сокет ----------
    def _open(self, iface):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        if iface:
            sock.setsockopt(socket.SOL_SOCKET, SO_BINDTODEVICE, iface.encode())
        sock.connect((self.ip, self.port))
        return sock

    def _handshake(self, sock, iface: str) -> bool:
        try:
            if self.tls:
                ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
                ctx.check_hostname = False
                ctx.verify_mode = ssl.CERT_NONE
                wrapped = ctx.wrap_socket(sock, server_hostname=self.ip)
                try:
                    wrapped.do_handshake()
                finally:
                    wrapped.close()
                return True
            sock.close()
            return True
        except Exception as e:
            self.logger.debug("probe handshake %s: %s", iface, e)
            try:
                sock.close()
            except Exception:
                pass
            return False


class FailoverController:
    """Переключение primary -> secondary при деградации и обратно при восстановлении."""

    def __init__(self, primary=FAILOVER_PRIMARY, secondary=FAILOVER_SECONDARY,
                 prober=None, switch_fn=None, get_current=None,
                 start_iface=None, prepare_iface=None,
                 state_get=None, state_set=None,
                 interval=FAILOVER_INTERVAL,
                 fail_threshold=FAILOVER_FAIL_THRESHOLD,
                 ok_threshold=FAILOVER_OK_THRESHOLD,
                 cooldown=FAILOVER_COOLDOWN,
                 startup_grace=FAILOVER_STARTUP_GRACE,
                 enabled=FAILOVER_ENABLED,
                 dry_run=FAILOVER_DRY_RUN,
                 clock=time.time, mono=time.monotonic,
                 logger=None):
        self.primary = primary
        self.secondary = secondary
        self.prober = prober or Prober(logger=logger)
        self.switch_fn = switch_fn
        self.get_current = get_current or (lambda: self.primary)
        self.start_iface = start_iface
        self.prepare_iface = prepare_iface
        self.interval = max(1, int(interval))
        self.fail_threshold = max(1, int(fail_threshold))
        self.ok_threshold = max(1, int(ok_threshold))
        self.cooldown = max(0, int(cooldown))
        self.startup_grace = max(0, int(startup_grace))
        self.enabled = bool(enabled)
        self.dry_run = bool(dry_run)
        self.clock = clock
        self.mono = mono
        self.logger = logger or FailoverLogger()

        self._local_state = {}
        self.state_get = state_get or (lambda: dict(self._local_state))
        self.state_set = state_set or self._local_set

        self._lock = threading.RLock()
        self._switching = False
        self._fail_count = 0
        self._ok_count = 0
        self._grace_until = self.mono() + self.startup_grace
        self._last_action = "none"
        self._last_error = ""
        self._last_probe = None
        self._last_switch = None
        self._thread = None
        self._stop_event = threading.Event()

    # ---------- state (upstream.json) ----------
    def _local_set(self, **kw):
        self._local_state.update(kw)

    def _cooldown_until(self) -> float:
        try:
            state = self.state_get() or {}
        except Exception:
            return 0.0
        try:
            return float(state.get(COOLDOWN_KEY) or 0)
        except (TypeError, ValueError):
            return 0.0

    def _set_cooldown(self):
        until = self.clock() + self.cooldown
        try:
            self.state_set(**{COOLDOWN_KEY: until})
        except Exception as e:
            self.logger.warning("не смог сохранить cooldown: %s", e)
        return until

    def _in_cooldown(self) -> bool:
        return self.clock() < self._cooldown_until()

    # ---------- управление ----------
    def set_enabled(self, enabled: bool):
        with self._lock:
            enabled = bool(enabled)
            if enabled and not self.enabled:
                self._grace_until = self.mono() + self.startup_grace
                self._reset_counters()
            self.enabled = enabled

    def set_dry_run(self, dry_run: bool):
        with self._lock:
            self.dry_run = bool(dry_run)

    def note_manual_switch(self, iface: str):
        """Ручной switch: счётчики сбрасываются, включается cooldown.

        Вызов из авто-переключения игнорируется (иначе switch_fn сам себе ставил бы cooldown).
        """
        with self._lock:
            if self._switching:
                return
            self._reset_counters()
            until = self._set_cooldown()
            self._last_switch = {"to": iface, "at": self.clock(), "manual": True}
            self.logger.info("ручной switch на %s: cooldown до %.0f", iface, until)

    def _reset_counters(self):
        self._fail_count = 0
        self._ok_count = 0

    def start(self):
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._grace_until = self.mono() + self.startup_grace
            self._thread = threading.Thread(target=self._loop, name="failover", daemon=True)
            self._thread.start()
        self.logger.info("контроллер запущен: %s -> %s, интервал %ss, dry_run=%s",
                         self.primary, self.secondary, self.interval, self.dry_run)

    def stop(self, timeout=5):
        self._stop_event.set()
        t = self._thread
        if t is not None and t.is_alive():
            t.join(timeout=timeout)
        self.logger.info("контроллер остановлен")

    def _loop(self):
        while not self._stop_event.wait(self.interval):
            try:
                self.check_once()
            except Exception as e:
                self.logger.error("check_once: %s", e)

    # ---------- проверка ----------
    def _probe(self, iface: str) -> bool:
        try:
            ok = bool(self.prober(iface))
        except Exception as e:
            self.logger.warning("probe %s: исключение (%s) — считаю неудачей", iface, e)
            ok = False
        self._last_probe = {"interface": iface, "ok": ok, "at": self.clock()}
        return ok

    def _start_secondary(self):
        if self.start_iface is None:
            return
        try:
            res = self.start_iface(self.secondary)
        except Exception as e:
            self.logger.warning("start %s: исключение (%s)", self.secondary, e)
            return
        if isinstance(res, tuple):
            ok = bool(res[0]) if res else False
            msg = res[1] if len(res) > 1 else ""
        else:
            ok, msg = bool(res), ""
        if not ok:
            self.logger.warning("start %s: %s", self.secondary, msg or "не удалось")
        if self.prepare_iface is not None:
            try:
                self.prepare_iface(self.secondary)
            except Exception as e:
                self.logger.warning("prepare %s: %s", self.secondary, e)

    def _do_switch(self, target: str) -> dict:
        if self.dry_run:
            self.logger.info("dry-run: переключение %s -> %s пропущено",
                             self.get_current(), target)
            self._last_action = "dry_run"
            self._reset_counters()
            return {"action": "dry_run", "target": target, "switched": False}

        self._switching = True
        try:
            result = self.switch_fn(target) if self.switch_fn else {"error": "switch_fn не задан"}
            result = result if isinstance(result, dict) else {}
            error = result.get("error")
            if error:
                self._last_error = str(error)
                self._last_action = "switch_error"
                self.logger.warning("switch на %s не удался: %s (cooldown не ставим)", target, error)
                return {"action": "switch_error", "target": target, "error": error,
                        "switched": False}
            until = self._set_cooldown()
            self._last_switch = {"to": target, "at": self.clock(), "manual": False}
            self._last_error = ""
            self._last_action = f"switch:{target}"
            self._reset_counters()
            self.logger.info("переключено на %s, cooldown до %.0f", target, until)
            return {"action": f"switch:{target}", "target": target,
                    "switched": True, "cooldown_until": until}
        finally:
            self._switching = False

    def check_once(self) -> dict:
        with self._lock:
            if not self.enabled:
                self._last_action = "disabled"
                return {"action": "disabled", "switched": False}
            if self.mono() < self._grace_until:
                self._last_action = "grace"
                return {"action": "grace", "switched": False}

            current = self.get_current()
            if current == self.primary:
                return self._check_primary()
            if current == self.secondary:
                return self._check_secondary()
            # интерфейс не из пары (ручной выбор третьего upstream) — ничего не делаем
            self._reset_counters()
            self._last_action = "other"
            return {"action": "other", "current": current, "switched": False}

    def _check_primary(self) -> dict:
        self._ok_count = 0
        if self._probe(self.primary):
            self._fail_count = 0
            self._last_action = "primary_ok"
            return {"action": "primary_ok", "switched": False}

        self._fail_count += 1
        self.logger.warning("primary %s недоступен: %s/%s",
                            self.primary, self._fail_count, self.fail_threshold)
        if self._fail_count < self.fail_threshold:
            self._last_action = "primary_fail"
            return {"action": "primary_fail", "fail_count": self._fail_count, "switched": False}

        self._start_secondary()
        if not self._probe(self.secondary):
            self.logger.warning("secondary %s тоже недоступен — остаёмся на %s",
                                self.secondary, self.primary)
            self._last_action = "both_down"
            return {"action": "both_down", "switched": False}

        if self._in_cooldown():
            self._last_action = "cooldown"
            return {"action": "cooldown", "switched": False}

        return self._do_switch(self.secondary)

    def _check_secondary(self) -> dict:
        self._fail_count = 0
        if not self._probe(self.secondary):
            self._ok_count = 0
            self._last_action = "secondary_down"
            return {"action": "secondary_down", "switched": False}

        self._ok_count += 1
        if self._ok_count < self.ok_threshold:
            self._last_action = "secondary_ok"
            return {"action": "secondary_ok", "ok_count": self._ok_count, "switched": False}

        if not self._probe(self.primary):
            self._ok_count = 0
            self._last_action = "primary_still_down"
            return {"action": "primary_still_down", "switched": False}

        if self._in_cooldown():
            self._last_action = "cooldown"
            return {"action": "cooldown", "switched": False}

        return self._do_switch(self.primary)

    # ---------- статус ----------
    def status(self) -> dict:
        with self._lock:
            try:
                current = self.get_current()
            except Exception:
                current = None
            cooldown_until = self._cooldown_until()
            remaining = max(0, int(round(cooldown_until - self.clock())))
            return {
                "enabled": self.enabled,
                "dry_run": self.dry_run,
                "primary": self.primary,
                "secondary": self.secondary,
                "current": current,
                "state": ("primary" if current == self.primary
                          else "secondary" if current == self.secondary else "other"),
                "fail_count": self._fail_count,
                "ok_count": self._ok_count,
                "fail_threshold": self.fail_threshold,
                "ok_threshold": self.ok_threshold,
                "cooldown": self.cooldown,
                "cooldown_until": cooldown_until,
                "cooldown_remaining": remaining,
                "in_cooldown": remaining > 0,
                "interval": self.interval,
                "probe": {"ip": getattr(self.prober, "ip", None),
                          "port": getattr(self.prober, "port", None),
                          "timeout": getattr(self.prober, "timeout", None),
                          "tls": getattr(self.prober, "tls", None),
                          "mode": getattr(self.prober, "mode", None)},
                "switching": self._switching,
                "last_action": self._last_action,
                "last_error": self._last_error,
                "last_probe": self._last_probe,
                "last_switch": self._last_switch,
            }
