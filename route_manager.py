import subprocess
import threading

from config import VPN_INTERFACE

VPN_TABLE = "100"
VPN_MARK = "0x01"
IPSET_NAME = "vpn_domains"

# Сообщение File exists — маршрут уже есть, это не ошибка
FILE_EXISTS_MSG = "File exists"

IP = "/usr/sbin/ip"
IPSET = "/usr/sbin/ipset"
IPTABLES = "/usr/sbin/iptables"
NFT = "nft"


class RouteManager:
    """Управление маршрутизацией — точечные маршруты + policy routing + ipset.

    Upstream (интерфейс туннеля) можно менять на ходу: switch_interface() переносит
    точечные маршруты, default в таблице 100 и правила NAT/FORWARD на другой туннель
    (например wg0 ↔ awg1).
    """

    def __init__(self, interface=None):
        self._lock = threading.Lock()
        self.active_ips = set()
        self.interface = interface or VPN_INTERFACE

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

    # ---------------- точечные маршруты + ipset ----------------

    def add_route(self, ip: str) -> bool:
        """Добавить точечный маршрут через текущий туннель + ipset"""
        with self._lock:
            if ip in self.active_ips:
                return True
            success = self._run_cmd([IP, "route", "add", ip, "dev", self.interface])
            if success:
                self._run_cmd([IPSET, "add", IPSET_NAME, ip], check=False)
                self.active_ips.add(ip)
            return success

    def remove_route(self, ip: str) -> bool:
        """Удалить точечный маршрут и из ipset"""
        with self._lock:
            if ip not in self.active_ips:
                return True
            self._run_cmd([IP, "route", "del", ip, "dev", self.interface], check=False)
            self._run_cmd([IPSET, "del", IPSET_NAME, ip], check=False)
            self.active_ips.discard(ip)
            return True

    def sync_routes(self, ips: set, skip_deletes: bool = False):
        """Синхронизировать маршруты и ipset"""
        with self._lock:
            to_add = ips - self.active_ips
            for ip in to_add:
                if self._run_cmd([IP, "route", "add", ip, "dev", self.interface]):
                    self._run_cmd([IPSET, "add", IPSET_NAME, ip], check=False)
                    self.active_ips.add(ip)
            if not skip_deletes:
                to_remove = self.active_ips - ips
                for ip in to_remove:
                    self._run_cmd([IP, "route", "del", ip, "dev", self.interface], check=False)
                    self._run_cmd([IPSET, "del", IPSET_NAME, ip], check=False)
                    self.active_ips.discard(ip)
            print(f"[ROUTE] Синхронизация: {len(self.active_ips)} маршрутов (iface {self.interface})")

    def resync_active_routes(self) -> set:
        """Пересобрать `active_ips` по фактическим маршрутам интерфейса.

        Нужно после пересоздания интерфейса quick-инструментом (`awg-quick down/up`):
        ядро удаляет все маршруты вместе с устройством, а в памяти процесса они остались
        «добавленными» — из-за этого sync_routes() считал, что добавлять нечего.
        Маршруты-префиксы (кроме /32) не берём: они не наши и удалять их нельзя.
        """
        actual = {r for r in self.get_current_routes_from_system()
                  if r != "default" and ("/" not in r or r.endswith("/32"))}
        with self._lock:
            self.active_ips = set(actual)
        print(f"[ROUTE] Фактических маршрутов на {self.interface}: {len(self.active_ips)}")
        return self.active_ips

    def get_active_routes(self) -> list:
        with self._lock:
            return sorted(list(self.active_ips))

    def get_current_routes_from_system(self) -> set:
        try:
            result = subprocess.run(
                [IP, "route", "show", "dev", self.interface],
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

    # ---------------- full-tunnel и policy routing ----------------

    def disable_full_tunnel(self):
        """Отключить full-tunnel правила wg-quick/awg-quick.

        Современный wg-quick при AllowedIPs=0.0.0.0/0 добавляет правила:
          3998: from all lookup main suppress_prefixlength 0
          3999: not from all fwmark 0xca6c lookup 51820
        Из-за них ВЕСЬ трафик уходит через VPN. Здесь удаляем их
        и очищаем таблицу 51820, оставляя только точечные маршруты.
        """
        print("[ROUTE] Отключение full-tunnel правил quick-инструмента...")
        removed = 0
        for fam in ("-4", "-6"):
            removed += self._cleanup_full_tunnel_family(fam)
        # Убираем случайный default-маршрут через туннель из main table
        self._run_cmd([IP, "route", "del", "default", "dev", self.interface], check=False)
        print(f"[ROUTE] Full-tunnel отключён (удалено правил: {removed})")

    def _cleanup_full_tunnel_family(self, fam: str) -> int:
        """Удалить full-tunnel правила quick-инструмента для семейства (-4 / -6)
        и очистить таблицу 51820 этого семейства.

        Если конфиг содержит `AllowedIPs = 0.0.0.0/0, ::/0` без `Table = off`,
        awg-quick добавляет правила и для IPv6 (32764/32765) — их тоже надо убрать.
        Возвращает число удалённых правил.
        """
        removed = 0
        try:
            result = subprocess.run(
                [IP, fam, "rule", "show"],
                capture_output=True, text=True, timeout=10
            )
            if result.returncode == 0:
                for line in result.stdout.splitlines():
                    line = line.strip()
                    if not line:
                        continue
                    # Full-tunnel правила (таблица 51820) и анти-loop
                    # suppress_prefixlength 0 (lookup main)
                    if (
                        "lookup 51820" in line or "table 51820" in line
                        or "suppress_prefixlength" in line and "lookup main" in line
                    ):
                        parts = line.split(":", 1)
                        if parts and parts[0].strip().isdigit():
                            prio = parts[0].strip()
                            if self._run_cmd([IP, fam, "rule", "del", "priority", prio],
                                             check=False):
                                removed += 1
                                print(f"[ROUTE] Удалено full-tunnel правило ({fam}): {line}")
            else:
                print(f"[ROUTE] Ошибка чтения ip {fam} rule: {result.stderr.strip()}")
        except Exception as e:
            print(f"[ROUTE] Ошибка отключения full-tunnel ({fam}): {e}")
        # Очищаем таблицу wg-quick
        self._run_cmd([IP, fam, "route", "flush", "table", "51820"], check=False)
        return removed

    def ensure_ipset(self):
        self._run_cmd([IPSET, "create", IPSET_NAME, "hash:net", "family", "inet"], check=False)

    def setup_policy_routing(self, priority='4000'):
        """Настроить policy routing: ipset+mark (mangle) → fwmark → таблица 100 (default dev <iface>)"""
        with self._lock:
            iface = self.interface
            print(f"[ROUTE] Настройка policy routing (iface {iface})...")
            for chain in ("PREROUTING", "FORWARD"):
                self._run_cmd([IPTABLES, "-t", "mangle", "-C", chain,
                               "-m", "set", "--match-set", IPSET_NAME, "dst",
                               "-j", "MARK", "--set-mark", VPN_MARK], check=False)
                self._run_cmd([IPTABLES, "-t", "mangle", "-A", chain,
                               "-m", "set", "--match-set", IPSET_NAME, "dst",
                               "-j", "MARK", "--set-mark", VPN_MARK], check=False)
            self._run_cmd([IP, "route", "replace", "default", "dev", iface, "table", VPN_TABLE])
            self._run_cmd([IP, "rule", "del", "fwmark", VPN_MARK, "table", VPN_TABLE], check=False)
            self._run_cmd([IP, "rule", "add", "fwmark", VPN_MARK, "table", VPN_TABLE,
                           "priority", priority])
        print(f"[ROUTE] Policy routing настроен: mark={VPN_MARK}, table={VPN_TABLE}, iface={iface}")

    # ---------------- NAT / FORWARD (nftables) ----------------

    def setup_nft(self, iface=None):
        """MASQUERADE + FORWARD accept для интерфейса туннеля (правила для того же
        интерфейса предварительно удаляются, чтобы не копились при переключениях)."""
        iface = iface or self.interface
        subprocess.run([NFT, "add", "table", "ip", "nat"], capture_output=True, timeout=5)
        subprocess.run(
            [NFT, "add", "chain", "ip", "nat", "postrouting",
             "{ type nat hook postrouting priority srcnat ; policy accept ; }"],
            capture_output=True, timeout=5
        )
        self._nft_delete("ip nat postrouting", ["oifname", iface, "masquerade"])
        subprocess.run(
            [NFT, "add", "rule", "ip", "nat", "postrouting", "oifname", iface, "masquerade"],
            capture_output=True, timeout=5
        )
        subprocess.run([NFT, "add", "table", "ip", "filter"], capture_output=True, timeout=5)
        subprocess.run(
            [NFT, "add", "chain", "ip", "filter", "forward",
             "{ type filter hook forward priority filter ; policy accept ; }"],
            capture_output=True, timeout=5
        )
        self._nft_delete("ip filter forward", ["iifname", iface, "accept"])
        self._nft_delete("ip filter forward", ["oifname", iface, "accept"])
        subprocess.run([NFT, "add", "rule", "ip", "filter", "forward", "iifname", iface, "accept"],
                       capture_output=True, timeout=5)
        subprocess.run([NFT, "add", "rule", "ip", "filter", "forward", "oifname", iface, "accept"],
                       capture_output=True, timeout=5)
        print(f"[ROUTE] NAT и FORWARD для {iface} настроены")

    def _nft_delete(self, path: str, match: list):
        """Удалить правила, содержащие все элементы match (по handle)."""
        try:
            out = subprocess.run([NFT, "-a", "list", "ruleset"],
                                 capture_output=True, text=True, timeout=5).stdout
        except Exception:
            return
        for line in out.splitlines():
            if all(m in line for m in match) and "# handle" in line:
                handle = line.rsplit("# handle", 1)[1].strip()
                parts = path.split()
                if len(parts) == 2:
                    subprocess.run([NFT, "delete", "rule", parts[0], parts[1], "handle", handle],
                                   capture_output=True, timeout=5)

    # ---------------- переключение upstream ----------------

    def switch_interface(self, new_iface: str) -> dict:
        """Перенести маршрутизацию (точечные маршруты + таблица 100 + NAT) на другой туннель."""
        with self._lock:
            old = self.interface
            if new_iface == old:
                return {"changed": False, "old": old, "new": new_iface, "migrated": len(self.active_ips)}
            migrated, failed = 0, 0
            for ip in list(self.active_ips):
                self._run_cmd([IP, "route", "del", ip, "dev", old], check=False)
                if self._run_cmd([IP, "route", "add", ip, "dev", new_iface], check=False):
                    migrated += 1
                else:
                    failed += 1
            self._run_cmd([IP, "route", "replace", "default", "dev", new_iface, "table", VPN_TABLE])
            self.interface = new_iface
            print(f"[ROUTE] Upstream переключён: {old} -> {new_iface} "
                  f"(маршрутов перенесено: {migrated}, ошибок: {failed})")
        self.setup_nft(new_iface)
        return {"changed": True, "old": old, "new": new_iface, "migrated": migrated, "failed": failed}

    def cleanup_policy_routing(self):
        self._run_cmd([IP, "rule", "del", "fwmark", VPN_MARK, "table", VPN_TABLE], check=False)
        self._run_cmd([IP, "route", "flush", "table", VPN_TABLE], check=False)
        for chain in ["PREROUTING", "FORWARD"]:
            self._run_cmd([
                IPTABLES, "-t", "mangle", "-D", chain,
                "-m", "set", "--match-set", IPSET_NAME, "dst",
                "-j", "MARK", "--set-mark", VPN_MARK
            ], check=False)
        print("[ROUTE] Policy routing очищен")
