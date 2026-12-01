"""Тест статических CIDR-маршрутов (Telegram и т.п.).

Запуск: python3 tools/test_static_routes.py
Проверяет:
  1. CIDR читается из файла ({"nets": [...]} и просто список), IPv6 и мусор отбрасываются;
  2. подсеть, пересекающаяся с LAN_NET, не принимается (иначе Pi перестанет быть шлюзом);
  3. sync_routes() по DNS-IP НЕ сносит статические подсети и возвращает их, если маршрут пропал;
  4. add_static_route()/remove_static_route() правят и файл, и маршруты (ip route replace/del);
  5. switch_interface() переносит статические подсети на новый интерфейс.
ip/ipset не вызываются по-настоящему — подменены заглушкой, которая пишет команды в список.
"""
import json
import os
import sys
import tempfile
import time

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

TMP = tempfile.mkdtemp(prefix="dgw-static-")
STATIC_FILE = os.path.join(TMP, "static-routes.json")
with open(STATIC_FILE, "w") as f:
    json.dump({"nets": ["91.108.4.0/22", "149.154.160.0/20", "bad-value",
                        "2001:b28:f23d::/48"]}, f)

import config  # noqa: E402
import route_manager as rmmod  # noqa: E402

rmmod.STATIC_ROUTES_FILE = STATIC_FILE
FAILS = []
CALLS = []


def check(cond, msg):
    print(("  OK   " if cond else "  FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


class FakeSubprocess:
    """Заглушка для subprocess.run: пишет ipset-команды в CALLS."""

    @staticmethod
    def run(cmd, **kw):
        CALLS.append(list(cmd))

        class R:
            returncode = 0
            stdout = ""
            stderr = ""
        return R()


# ---- нормализация ----
check(rmmod.normalize_net("91.108.4.5/22") == "91.108.4.0/22", "CIDR нормализуется по границе сети")
check(rmmod.normalize_net("1.2.3.4") == "1.2.3.4/32", "одиночный IPv4 -> /32")
check(rmmod.normalize_net("2a00:1450::/32") is None, "IPv6 отбрасывается")
check(rmmod.normalize_net("not-a-net") is None, "мусор отбрасывается")
check(rmmod.normalize_net(config.LAN_NET) is None, f"LAN {config.LAN_NET} не заворачивается в туннель")

# ---- чтение файла ----
nets = rmmod.load_static_nets()
check(nets == {"91.108.4.0/22", "149.154.160.0/20"}, "из файла прочитаны только валидные IPv4 (dict-формат)")

with open(STATIC_FILE, "w") as f:
    json.dump(["185.76.151.0/24"], f)
check(rmmod.load_static_nets() == {"185.76.151.0/24"}, "список верхнего уровня тоже поддерживается")

rmmod.save_static_nets({"185.76.151.0/24", "91.108.4.0/22"})
with open(STATIC_FILE) as f:
    saved = json.load(f)
check(saved["nets"] == ["185.76.151.0/24", "91.108.4.0/22"], "save пишет отсортированный {\"nets\": [...]}")

# ---- RouteManager ----
rmmod.subprocess.run = FakeSubprocess.run
RouteManager = rmmod.RouteManager
rm = RouteManager(interface="vpn0")
rm._external_ip = "203.0.113.9"          # не ходим в интернет за своим IP
rm._external_ip_ts = time.time()
rm.get_current_routes_from_system = lambda: set()   # маршрутов в системе «нет»


def ip_calls(substr):
    return [c for c in CALLS if substr in " ".join(c)]


CALLS.clear()
rm.sync_routes({"1.2.3.4"})
check(rm.active_ips == {"1.2.3.4"}, "DNS-IP попал в active_ips")
check(rm.static_nets == {"185.76.151.0/24", "91.108.4.0/22"}, "sync_routes не изменил статические подсети")
check(any("route" in c and "replace" in c and "185.76.151.0/24" in c for c in CALLS),
      "sync_routes вернул пропавшие статические маршруты (ip route replace)")
check(all(n not in rm.active_ips for n in rm.static_nets), "статические подсети не смешиваются с active_ips")

CALLS.clear()
rm.sync_routes(set())   # всё «устарело» — маршруты по DNS снимаются
check(rm.active_ips == set(), "sync_routes снял DNS-маршруты")
check(rm.static_nets == {"185.76.151.0/24", "91.108.4.0/22"}, "статические подсети выжили после sync_routes([])")

CALLS.clear()
res = rm.add_static_route("5.6.7.0/24")
check(res.get("status") == "ok" and "5.6.7.0/24" in rm.static_nets, "add_static_route добавил подсеть")
check(any("replace" in c and "5.6.7.0/24" in c for c in CALLS), "для новой подсети выполнен ip route replace")
with open(STATIC_FILE) as f:
    check("5.6.7.0/24" in json.load(f)["nets"], "новая подсеть сохранена в файл")

check("error" in rm.add_static_route("192.168.0.128/25"), "пересечение с LAN отклоняется")
check("error" in rm.add_static_route("192.168.0.0/16"), "суперсеть над LAN отклоняется")
check("error" in rm.add_static_route("nonsense"), "невалидный CIDR отклоняется")

CALLS.clear()
res = rm.remove_static_route("5.6.7.0/24")
check(res.get("status") == "ok" and "5.6.7.0/24" not in rm.static_nets, "remove_static_route удалил подсеть")
check(any("del" in c and "5.6.7.0/24" in c for c in CALLS), "для удалённой подсети выполнен ip route del")
check("error" in rm.remove_static_route("5.6.7.0/24"), "повторное удаление -> ошибка")

CALLS.clear()
rep = rm.switch_interface("awg1")
check(rep.get("changed") and rm.interface == "awg1", "switch_interface переключил интерфейс")
check(any("replace" in c and "91.108.4.0/22" in c and "awg1" in c for c in CALLS),
      "статические подсети перенесены на новый интерфейс")

print()
if FAILS:
    print(f"ПРОВАЛЕНО {len(FAILS)}:")
    for f_ in FAILS:
        print("  - " + f_)
    sys.exit(1)
print("Все проверки пройдены")
