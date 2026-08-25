import subprocess
import threading
from config import VPN_INTERFACE

VPN_TABLE = "100"
VPN_MARK = "0x01"
IPSET_NAME = "vpn_domains"

# Сообщение File exists — маршрут уже есть, это не ошибка
FILE_EXISTS_MSG = "File exists"


class RouteManager:
    """Управление маршрутизацией — точечные маршруты + policy routing + ipset"""

    def __init__(self):
        self._lock = threading.Lock()
        self.active_ips = set()

    def _run_cmd(self, cmd: list, check=True) -> bool:
        try:
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
            if result.returncode != 0:
                err = result.stderr.strip()
                # File exists не считается ошибкой
                if FILE_EXISTS_MSG in err:
                    return True
                if check:
                    print(f"[ROUTE] Ошибка: {' '.join(cmd)} -> {err}")
                return False
            return True
        except Exception as e:
            print(f"[ROUTE] Исключение: {e}")
            return False

    def add_route(self, ip: str) -> bool:
        """Добавить точечный маршрут через wg0 + ipset"""
        with self._lock:
            if ip in self.active_ips:
                return True
            success = self._run_cmd(["/usr/sbin/ip", "route", "add", ip, "dev", VPN_INTERFACE])
            if success:
                self._run_cmd(["/usr/sbin/ipset", "add", IPSET_NAME, ip], check=False)
                self.active_ips.add(ip)
            return success

    def remove_route(self, ip: str) -> bool:
        """Удалить точечный маршрут и из ipset"""
        with self._lock:
            if ip not in self.active_ips:
                return True
            self._run_cmd(["/usr/sbin/ip", "route", "del", ip, "dev", VPN_INTERFACE], check=False)
            self._run_cmd(["/usr/sbin/ipset", "del", IPSET_NAME, ip], check=False)
            self.active_ips.discard(ip)
            return True

    def sync_routes(self, ips: set, skip_deletes: bool = False):
        """Синхронизировать маршруты и ipset"""
        with self._lock:
            to_add = ips - self.active_ips
            for ip in to_add:
                if self._run_cmd(["/usr/sbin/ip", "route", "add", ip, "dev", VPN_INTERFACE]):
                    self._run_cmd(["/usr/sbin/ipset", "add", IPSET_NAME, ip], check=False)
                    self.active_ips.add(ip)
            if not skip_deletes:
                to_remove = self.active_ips - ips
                for ip in to_remove:
                    self._run_cmd(["/usr/sbin/ip", "route", "del", ip, "dev", VPN_INTERFACE], check=False)
                    self._run_cmd(["/usr/sbin/ipset", "del", IPSET_NAME, ip], check=False)
                    self.active_ips.discard(ip)
            print(f"[ROUTE] Синхронизация: {len(self.active_ips)} маршрутов")

    def disable_full_tunnel(self):
        """Отключить full-tunnel правила wg-quick.

        Современный wg-quick при AllowedIPs=0.0.0.0/0 добавляет правила:
          3998: from all lookup main suppress_prefixlength 0
          3999: not from all fwmark 0xca6c lookup 51820
        Из-за них ВЕСЬ трафик уходит через VPN. Здесь удаляем их
        и очищаем таблицу 51820, оставляя только точечные маршруты.
        """
        print("[ROUTE] Отключение full-tunnel правил wg-quick...")
        removed = 0
        try:
            result = subprocess.run(
                ["/usr/sbin/ip", "rule", "show"],
                capture_output=True, text=True, timeout=10
            )
            if result.returncode == 0:
                for line in result.stdout.splitlines():
                    line = line.strip()
                    if not line:
                        continue
                    # Full-tunnel правила wg-quick (таблица 51820) и анти-loop
                    # suppress_prefixlength 0 (lookup main)
                    if (
                        "lookup 51820" in line or "table 51820" in line
                        or "suppress_prefixlength" in line and "lookup main" in line
                    ):
                        parts = line.split(":", 1)
                        if parts and parts[0].strip().isdigit():
                            prio = parts[0].strip()
                            if self._run_cmd(["/usr/sbin/ip", "rule", "del", "priority", prio], check=False):
                                removed += 1
                                print(f"[ROUTE] Удалено full-tunnel правило: {line}")
            else:
                print(f"[ROUTE] Ошибка чтения ip rule: {result.stderr.strip()}")
        except Exception as e:
            print(f"[ROUTE] Ошибка отключения full-tunnel: {e}")
        # Очищаем таблицу wg-quick
        self._run_cmd(["/usr/sbin/ip", "route", "flush", "table", "51820"], check=False)
        # Убираем случайный default-маршрут через wg0 из main table
        self._run_cmd(["/usr/sbin/ip", "route", "del", "default", "dev", VPN_INTERFACE], check=False)
        print(f"[ROUTE] Full-tunnel отключён (удалено правил: {removed})")

    def get_active_routes(self) -> list:
        with self._lock:
            return sorted(list(self.active_ips))

    def get_current_routes_from_system(self) -> set:
        try:
            result = subprocess.run(
                ["/usr/sbin/ip", "route", "show", "dev", VPN_INTERFACE],
                capture_output=True, text=True, timeout=10
            )
            if result.returncode != 0:
                return set()
            routes = set()
            for line in result.stdout.splitlines():
                parts = line.split()
                if parts and parts[0] != "default":
                    routes.add(parts[0])
            return routes
        except Exception as e:
            print(f"[ROUTE] Ошибка получения маршрутов: {e}")
            return set()

    def setup_policy_routing(self, priority='4000'):
        """Настроить policy routing"""
        print(f"[ROUTE] Настройка policy routing...")
        self._run_cmd([
            "/usr/sbin/iptables", "-t", "mangle", "-C", "PREROUTING",
            "-m", "set", "--match-set", IPSET_NAME, "dst",
            "-j", "MARK", "--set-mark", VPN_MARK
        ], check=False)
        self._run_cmd([
            "/usr/sbin/iptables", "-t", "mangle", "-A", "PREROUTING",
            "-m", "set", "--match-set", IPSET_NAME, "dst",
            "-j", "MARK", "--set-mark", VPN_MARK
        ], check=False)
        self._run_cmd([
            "/usr/sbin/iptables", "-t", "mangle", "-C", "FORWARD",
            "-m", "set", "--match-set", IPSET_NAME, "dst",
            "-j", "MARK", "--set-mark", VPN_MARK
        ], check=False)
        self._run_cmd([
            "/usr/sbin/iptables", "-t", "mangle", "-A", "FORWARD",
            "-m", "set", "--match-set", IPSET_NAME, "dst",
            "-j", "MARK", "--set-mark", VPN_MARK
        ], check=False)
        self._run_cmd([
            "/usr/sbin/ip", "route", "replace", "default", "dev", VPN_INTERFACE, "table", VPN_TABLE
        ])
        self._run_cmd(["/usr/sbin/ip", "rule", "del", "fwmark", VPN_MARK, "table", VPN_TABLE], check=False)
        self._run_cmd(["/usr/sbin/ip", "rule", "add", "fwmark", VPN_MARK, "table", VPN_TABLE, "priority", priority])
        print(f"[ROUTE] Policy routing настроен: mark={VPN_MARK}, table={VPN_TABLE}")

    def cleanup_policy_routing(self):
        self._run_cmd(["/usr/sbin/ip", "rule", "del", "fwmark", VPN_MARK, "table", VPN_TABLE], check=False)
        self._run_cmd(["/usr/sbin/ip", "route", "flush", "table", VPN_TABLE], check=False)
        for chain in ["PREROUTING", "FORWARD"]:
            self._run_cmd([
                "/usr/sbin/iptables", "-t", "mangle", "-D", chain,
                "-m", "set", "--match-set", IPSET_NAME, "dst",
                "-j", "MARK", "--set-mark", VPN_MARK
            ], check=False)
        print("[ROUTE] Policy routing очищен")