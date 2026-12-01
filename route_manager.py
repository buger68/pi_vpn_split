import json
import os
import subprocess
import threading
import time
import urllib.request
from ipaddress import ip_address, ip_network

from config import (VPN_INTERFACE, LAN_FORWARD_ENABLED, LAN_IFACE, LAN_NET, MSS_CLAMP,
                    STATIC_ROUTES_FILE)

VPN_TABLE = "100"
VPN_MARK = "0x01"
IPSET_NAME = "vpn_domains"
FILE_EXISTS_MSG = "File exists"

IP = "/usr/sbin/ip"
IPSET = "/usr/sbin/ipset"
IPTABLES = "/usr/sbin/iptables"
NFT = "nft"

# Источники внешнего IP. Проверенные с домашнего канала:
# api.ipify.org / icanhazip.com / ifconfig.co — НЕ отвечают (блокировка), не добавлять.
IP_SOURCES = (
    "https://ifconfig.me",
    "https://ipinfo.io/ip",
    "https://ip.tyk.nu",
    "http://myexternalip.com/raw",
)
SELF_IP_TTL = 1800  # переспрашивать внешний IP не чаще раза в 30 минут


# ------------------- статические CIDR-маршруты (файл) -------------------
def normalize_net(cidr) -> str:
    """Нормализовать CIDR. None — если это не IPv4-подсеть или она задевает LAN.

    Зачем отсекать LAN_NET: `ip route add 192.168.0.0/16 dev vpn0` увёл бы в туннель
    домашнюю сеть, и Pi перестал бы быть шлюзом (клиенты без интернета).
    """
    try:
        net = ip_network(str(cidr).strip(), strict=False)
    except ValueError:
        return None
    if net.version != 4:
        return None
    if net.overlaps(ip_network(LAN_NET, strict=False)):
        return None
    return str(net)


def load_static_nets() -> set:
    """Прочитать подсети из STATIC_ROUTES_FILE ({"nets": [...]} или просто список)."""
    try:
        with open(STATIC_ROUTES_FILE, "r") as f:
            data = json.load(f)
    except FileNotFoundError:
        return set()
    except Exception as e:
        print(f"[ROUTE] Не смог прочитать {STATIC_ROUTES_FILE}: {e}")
        return set()
    items = data.get("nets") if isinstance(data, dict) else data
    if not isinstance(items, list):
        return set()
    nets, bad = set(), []
    for item in items:
        net = normalize_net(item)
        if net:
            nets.add(net)
        else:
            bad.append(str(item))
    if bad:
        print(f"[ROUTE] Статические маршруты: пропущены некорректные/пересекающиеся с LAN: {', '.join(bad)}")
    return nets


def save_static_nets(nets) -> bool:
    """Сохранить подсети (переживает перезапуск контейнера — файл на хосте)."""
    try:
        d = os.path.dirname(STATIC_ROUTES_FILE)
        if d:
            os.makedirs(d, exist_ok=True)
        tmp = f"{STATIC_ROUTES_FILE}.tmp"
        with open(tmp, "w") as f:
            json.dump({"nets": sorted(nets)}, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.replace(tmp, STATIC_ROUTES_FILE)
        return True
    except Exception as e:
        print(f"[ROUTE] Не смог сохранить {STATIC_ROUTES_FILE}: {e}")
        return False


class RouteManager:
    """Точечные маршруты + policy routing (ipset + mark + таблица 100).

    Upstream можно менять на ходу: switch_interface() переносит и точечные маршруты,
    и default в таблице 100, и правила NAT/FORWARD на другой интерфейс (wg0 / awg1 / …).
    """

    def __init__(self, interface=None):
        self._lock = threading.Lock()
        self.active_ips = set()
        self.interface = interface or VPN_INTERFACE
        self._external_ip = None
        self._external_ip_ts = 0.0
        # подсети из static-routes.json — живут отдельно от active_ips,
        # поэтому sync_routes() (пересчёт по DNS) их не сносит
        self.static_nets = load_static_nets()

    # ------------------- защита от собственных адресов -------------------
    def _get_external_ip(self):
        """Внешний (публичный) IP Pi, кэш на SELF_IP_TTL.

        Нужен, чтобы НЕ заворачивать в туннель собственный публичный адрес и LAN.
        Реальный инцидент 01.11.2026: управляемый домен `web.vezdenet.ru` резолвился
        в наш же внешний IP → `ip route add 92.100.102.5 dev vpn0` → ответы Pi на
        входящие из интернета (dia/nc/ha.vezdenet.ru) уходили в туннель, и сайты
        переставали открываться снаружи. Лечится фильтром в add_route/sync_routes.
        """
        now = time.time()
        if self._external_ip and now - self._external_ip_ts < SELF_IP_TTL:
            return self._external_ip
        for url in IP_SOURCES:
            try:
                with urllib.request.urlopen(url, timeout=5) as resp:
                    candidate = resp.read().decode("utf-8", "ignore").strip().split()[0]
                ip_address(candidate)  # валидация
                self._external_ip = candidate
                self._external_ip_ts = now
                return candidate
            except Exception:
                continue
        return self._external_ip

    def _is_own_ip(self, ip: str) -> bool:
        """True, если IP — наш внешний адрес или адрес домашней сети (в туннель нельзя)."""
        try:
            addr = ip_address(ip)
        except ValueError:
            return False
        if addr in ip_network(LAN_NET, strict=False):
            return True
        return ip == self._get_external_ip()

    def _drop_stale_route(self, ip: str):
        self._run_cmd([IP, "route", "del", ip, "dev", self.interface], check=False)
        self._run_cmd([IPSET, "del", IPSET_NAME, ip], check=False)
        self.active_ips.discard(ip)

    # ------------------------- точечные маршруты -------------------------
    def add_route(self, ip: str) -> bool:
        if self._is_own_ip(ip):
            self._drop_stale_route(ip)
            return False
        with self._lock:
            if ip in self.active_ips:
                return True
            ok = self._run_cmd([IP, "route", "add", ip, "dev", self.interface])
            if ok:
                self._run_cmd([IPSET, "add", IPSET_NAME, ip], check=False)
                self.active_ips.add(ip)
            return ok

    # ------------------------- служебное -------------------------
    def _run_cmd(self, cmd: list, check=True) -> bool:
        try:
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
            if result.returncode != 0:
                err = result.stderr.strip()
                if FILE_EXISTS_MSG in err:
                    return True
                if check:
                    print(f"[ROUTE] Ошибка: {' '.join(cmd)} -> {err}")
                return False
            return True
        except Exception as e:
            print(f"[ROUTE] Исключение: {e}")
            return False

    def remove_route(self, ip: str) -> bool:
        with self._lock:
            if ip not in self.active_ips:
                return True
            self._run_cmd([IP, "route", "del", ip, "dev", self.interface], check=False)
            self._run_cmd([IPSET, "del", IPSET_NAME, ip], check=False)
            self.active_ips.discard(ip)
            return True

    def sync_routes(self, ips: set, skip_deletes: bool = False):
        own = {ip for ip in ips if self._is_own_ip(ip)}
        if own:
            for ip in own:
                self._drop_stale_route(ip)
                print(f"[ROUTE] Пропуск собственного/LAN-адреса: {ip} (в туннель не заворачиваем)")
            ips = ips - own
        with self._lock:
            for ip in ips - self.active_ips:
                if self._run_cmd([IP, "route", "add", ip, "dev", self.interface]):
                    self._run_cmd([IPSET, "add", IPSET_NAME, ip], check=False)
                    self.active_ips.add(ip)
            if not skip_deletes:
                for ip in self.active_ips - ips:
                    self._run_cmd([IP, "route", "del", ip, "dev", self.interface], check=False)
                    self._run_cmd([IPSET, "del", IPSET_NAME, ip], check=False)
                    self.active_ips.discard(ip)
            # Статические подсети (static-routes.json) живут отдельно от active_ips:
            # DNS-пересчёт их не трогает, но вернуть их надо, если маршруты сбросились
            # (рестарт xray-vless-tun, `ip route flush dev vpn0`, перезагрузка).
            if self.static_nets and not self.static_nets <= self.get_current_routes_from_system():
                self._apply_static_locked()
            print(f"[ROUTE] Синхронизация: {len(self.active_ips)} маршрутов + "
                  f"{len(self.static_nets)} статических подсетей (iface {self.interface})")

    def get_active_routes(self) -> list:
        with self._lock:
            return sorted(list(self.active_ips))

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

    # ------------------- статические CIDR-маршруты -------------------
    def apply_static_routes(self) -> int:
        """(Пере)применить подсети в маршруты и ipset. Возвращает число применённых.

        `ip route replace` — идемпотентно, поэтому можно звать сколько угодно раз
        (старт контейнера, resync после рестарта xray, ручное добавление).
        """
        with self._lock:
            return self._apply_static_locked()

    def _apply_static_locked(self) -> int:
        applied = 0
        for net in sorted(self.static_nets):
            if self._run_cmd([IP, "route", "replace", net, "dev", self.interface], check=False):
                applied += 1
            # ipset может ответить «element already exists» — это норма, не логируем
            subprocess.run([IPSET, "add", IPSET_NAME, net], capture_output=True, timeout=10)
        return applied

    def get_static_routes(self) -> list:
        with self._lock:
            return sorted(self.static_nets)

    def add_static_route(self, cidr) -> dict:
        net = normalize_net(cidr)
        if not net:
            return {"error": f"Некорректная IPv4-подсеть: {cidr} (или пересекается с LAN {LAN_NET})"}
        with self._lock:
            self.static_nets.add(net)
            ok = self._run_cmd([IP, "route", "replace", net, "dev", self.interface], check=False)
            subprocess.run([IPSET, "add", IPSET_NAME, net], capture_output=True, timeout=10)
            save_static_nets(self.static_nets)
            nets = sorted(self.static_nets)
        print(f"[ROUTE] Статический маршрут добавлен: {net} dev {self.interface}")
        return {"status": "ok", "net": net, "applied": ok, "nets": nets}

    def remove_static_route(self, cidr) -> dict:
        net = normalize_net(cidr)
        if not net:
            return {"error": f"Некорректная IPv4-подсеть: {cidr}"}
        with self._lock:
            if net not in self.static_nets:
                return {"error": f"Нет такого статического маршрута: {net}"}
            self.static_nets.discard(net)
            self._run_cmd([IP, "route", "del", net, "dev", self.interface], check=False)
            subprocess.run([IPSET, "del", IPSET_NAME, net], capture_output=True, timeout=10)
            save_static_nets(self.static_nets)
            nets = sorted(self.static_nets)
        print(f"[ROUTE] Статический маршрут удалён: {net}")
        return {"status": "ok", "net": net, "nets": nets}

    def get_current_routes_from_system(self) -> set:
        try:
            result = subprocess.run([IP, "route", "show", "dev", self.interface],
                                    capture_output=True, text=True, timeout=10)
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

    # ------------------------- ipset / policy routing -------------------------
    def ensure_ipset(self):
        self._run_cmd([IPSET, "create", IPSET_NAME, "hash:net", "family", "inet"], check=False)

    def setup_policy_routing(self, priority='4000'):
        """ipset+mark (mangle PREROUTING/FORWARD) → правило fwmark → таблица 100 с default dev <iface>."""
        with self._lock:
            iface = self.interface
            self.ensure_ipset()
            for chain in ("PREROUTING", "FORWARD"):
                # `iptables -C` не всегда матчит уже добавленное правило (--set-mark 0x1),
                # поэтому дубли надёжнее удалять в цикле и добавлять ровно одно.
                while self._run_cmd([IPTABLES, "-t", "mangle", "-D", chain, "-m", "set",
                                     "--match-set", IPSET_NAME, "dst", "-j", "MARK",
                                     "--set-mark", VPN_MARK], check=False):
                    pass
                self._run_cmd([IPTABLES, "-t", "mangle", "-A", chain, "-m", "set",
                               "--match-set", IPSET_NAME, "dst", "-j", "MARK", "--set-mark", VPN_MARK],
                              check=False)
            self._run_cmd([IP, "route", "replace", "default", "dev", iface, "table", VPN_TABLE])
            self._run_cmd([IP, "rule", "del", "fwmark", VPN_MARK, "table", VPN_TABLE], check=False)
            self._run_cmd([IP, "rule", "add", "fwmark", VPN_MARK, "table", VPN_TABLE, "priority", priority])
        # MSS clamp ставим здесь: setup_policy_routing() вызывается на старте всегда,
        # а setup_nft() — только при наличии конфига туннеля (внешний vpn0 его не имеет).
        self.setup_mss_clamp(iface)
        print(f"[ROUTE] Policy routing: mark={VPN_MARK}, table={VPN_TABLE}, iface={iface}, priority={priority}")

    def setup_nft(self, iface=None):
        """NAT MASQUERADE + FORWARD accept для интерфейса туннеля (idempotent по смыслу: правила копятся,
        поэтому перед добавлением чистим по интерфейсу)."""
        iface = iface or self.interface
        subprocess.run([NFT, "add", "table", "ip", "nat"], capture_output=True, timeout=5)
        subprocess.run([NFT, "add", "chain", "ip", "nat", "postrouting",
                        "{ type nat hook postrouting priority srcnat ; policy accept ; }"],
                       capture_output=True, timeout=5)
        # чистим старые правила для этого интерфейса, чтобы не дублировались
        self._nft_delete("ip nat postrouting", "oifname", iface, "masquerade")
        subprocess.run([NFT, "add", "rule", "ip", "nat", "postrouting", "oifname", iface, "masquerade"],
                       capture_output=True, timeout=5)
        subprocess.run([NFT, "add", "table", "ip", "filter"], capture_output=True, timeout=5)
        subprocess.run([NFT, "add", "chain", "ip", "filter", "forward",
                        "{ type filter hook forward priority filter ; policy accept ; }"],
                       capture_output=True, timeout=5)
        self._nft_delete("ip filter forward", "iifname", iface, "accept")
        self._nft_delete("ip filter forward", "oifname", iface, "accept")
        subprocess.run([NFT, "add", "rule", "ip", "filter", "forward", "iifname", iface, "accept"],
                       capture_output=True, timeout=5)
        subprocess.run([NFT, "add", "rule", "ip", "filter", "forward", "oifname", iface, "accept"],
                       capture_output=True, timeout=5)
        print(f"[ROUTE] NAT/FORWARD для {iface} настроены")
        self.setup_mss_clamp(iface)

    def setup_mss_clamp(self, iface=None, mss=None):
        """Уменьшить TCP MSS для трафика в туннель (лечим PMTU black hole).

        tun `vpn0` имеет MTU 1420, а клиенты в LAN считают MSS от своего MTU 1500 →
        сегменты по 1460 байт не влезают в туннель, и крупные ответы/загрузки «подвисают»
        (соединение открывается, но данные не идут). Клампим MSS на SYN, идущих в туннель.
        Таблица своя (`ip dgw`) — не конфликтует с iptables-nft, который использует `ip mangle`.
        """
        mss = MSS_CLAMP if mss is None else mss
        if not mss:
            return
        iface = iface or self.interface
        subprocess.run([NFT, "add", "table", "ip", "dgw"], capture_output=True, timeout=5)
        subprocess.run([NFT, "add", "chain", "ip", "dgw", "postrouting",
                        "{ type filter hook postrouting priority mangle ; policy accept ; }"],
                       capture_output=True, timeout=5)
        self._nft_delete("ip dgw postrouting", "maxseg")
        res = subprocess.run([NFT, "add", "rule", "ip", "dgw", "postrouting", "oifname", iface,
                              "tcp", "flags", "syn", "tcp", "option", "maxseg", "size", "set",
                              str(mss), "counter"], capture_output=True, text=True, timeout=5)
        if res.returncode != 0:
            print(f"[ROUTE] MSS clamp не применён: {res.stderr.strip()}")
        else:
            print(f"[ROUTE] MSS clamp {mss} для трафика в {iface}")

    def setup_lan_forward(self):
        """Разрешить форвардинг из домашней сети (Pi как шлюз по умолчанию).

        Зачем: Docker создаёт базовую цепочку `FORWARD` с `policy drop`, поэтому пакеты
        клиентов со шлюзом 192.168.0.99 отбрасываются — «нет интернета».

        ⚠️ Важно (проверено 01.11.2026): разрешать трафик nft-цепочкой на hook forward
        (`type filter hook forward priority -50 ... accept`) НЕ работает — в nftables
        выполняются ВСЕ base-цепочки хука, и `accept` в одной не отменяет `policy drop`
        другой (docker'овской). Трасса `nft monitor trace` показывала:
            ip filter lan_forward rule ... accept (verdict accept)
            ip filter FORWARD ... policy drop
        Поэтому правила живут в `DOCKER-USER` (iptables-семантика: ACCEPT завершает
        обход цепочки FORWARD) — это официально рекомендованный Docker способ.

        Идемпотентно: лишние дубли удаляются, метод вызывается и на старте, и из
        watchdog-потока (рестарт docker'а стирает правила).
        """
        if not LAN_FORWARD_ENABLED:
            return
        # старая nft-цепочка из первой версии фикса — больше не нужна, убираем
        subprocess.run([NFT, "delete", "chain", "ip", "filter", "lan_forward"],
                       capture_output=True, timeout=5)

        rules = subprocess.run([IPTABLES, "-S", "DOCKER-USER"], capture_output=True,
                               text=True, timeout=5)
        if rules.returncode != 0:
            print("[ROUTE] LAN-форвардинг: цепочки DOCKER-USER нет (docker не запущен?)")
            return
        have_in = f"-i {LAN_IFACE} -j ACCEPT" in rules.stdout
        have_out = f"-o {LAN_IFACE} -j ACCEPT" in rules.stdout
        if not (have_in and have_out):
            for args in (["-i", LAN_IFACE], ["-o", LAN_IFACE]):
                while self._run_cmd([IPTABLES, "-D", "DOCKER-USER", *args, "-j", "ACCEPT"],
                                    check=False):
                    pass  # чистим дубли
                self._run_cmd([IPTABLES, "-I", "DOCKER-USER", "1", *args, "-j", "ACCEPT"],
                              check=False)
            print(f"[ROUTE] LAN-форвардинг: DOCKER-USER ACCEPT iif/oif {LAN_IFACE}")

        # NAT для трафика LAN → внешний мир через LAN-интерфейс (исходящий src = адрес Pi).
        # Трафик в туннель NAT'ится отдельным правилом (oifname <tunnel> masquerade).
        subprocess.run([NFT, "add", "table", "ip", "nat"], capture_output=True, timeout=5)
        subprocess.run([NFT, "add", "chain", "ip", "nat", "postrouting",
                        "{ type nat hook postrouting priority srcnat ; policy accept ; }"],
                       capture_output=True, timeout=5)
        self._nft_delete("ip nat postrouting", f"saddr {LAN_NET}", "masquerade")
        subprocess.run([NFT, "add", "rule", "ip", "nat", "postrouting",
                        "ip", "saddr", LAN_NET, "oifname", LAN_IFACE, "counter", "masquerade"],
                       capture_output=True, timeout=5)

    def _nft_delete(self, path: str, *match):
        """Удалить все правила с данным совпадением (по handle).

        path — "family table chain" (например "ip nat postrouting").
        Раньше здесь ошибочно требовалось ровно 2 слова в path, из-за чего удаление
        молча не работало и правила копились (oifname "vpn0" masquerade ×2).
        """
        parts = path.split()
        if len(parts) < 3:
            print(f"[ROUTE] _nft_delete: ожидалось 'family table chain', получено '{path}'")
            return
        try:
            out = subprocess.run([NFT, "-a", "list", "ruleset"], capture_output=True, text=True, timeout=5).stdout
        except Exception:
            return
        for line in out.splitlines():
            if not all(m in line for m in match) or "# handle" not in line:
                continue
            # не трогаем LAN-NAT (ip saddr <LAN_NET> ... masquerade), если он не запрошен явно
            if f"saddr {LAN_NET}" in line and not any(f"saddr {LAN_NET}" in m for m in match):
                continue
            handle = line.rsplit("# handle", 1)[1].strip()
            subprocess.run([NFT, "delete", "rule", *parts, "handle", handle],
                           capture_output=True, timeout=5)

    # ------------------------- переключение upstream -------------------------
    def switch_interface(self, new_iface: str) -> dict:
        """Перенести всю маршрутизацию на другой интерфейс туннеля."""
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
            # статические подсети переезжают вместе с остальными маршрутами
            for net in sorted(self.static_nets):
                if self._run_cmd([IP, "route", "replace", net, "dev", new_iface], check=False):
                    migrated += 1
                else:
                    failed += 1
            self._run_cmd([IP, "route", "replace", "default", "dev", new_iface, "table", VPN_TABLE])
            self.interface = new_iface
            print(f"[ROUTE] Upstream переключён: {old} -> {new_iface} (маршрутов: {migrated}, "
                  f"из них статических подсетей: {len(self.static_nets)}, ошибок: {failed})")
        # nft-правила для нового интерфейса (вне lock — там свои subprocess)
        self.setup_nft(new_iface)
        return {"changed": True, "old": old, "new": new_iface, "migrated": migrated, "failed": failed}

    def cleanup_policy_routing(self):
        self._run_cmd([IP, "rule", "del", "fwmark", VPN_MARK, "table", VPN_TABLE], check=False)
        self._run_cmd([IP, "route", "flush", "table", VPN_TABLE], check=False)
        for chain in ("PREROUTING", "FORWARD"):
            self._run_cmd([IPTABLES, "-t", "mangle", "-D", chain, "-m", "set",
                           "--match-set", IPSET_NAME, "dst", "-j", "MARK", "--set-mark", VPN_MARK], check=False)
        print("[ROUTE] Policy routing очищен")
