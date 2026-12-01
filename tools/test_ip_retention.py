"""Тест защиты IP активных стримов от вытеснения ре-резолвингом.

Запуск: python3 tools/test_ip_retention.py
Проверяет:
  1. IP, пришедший в запросе клиента (source="query"), выживает при ре-резолвинге;
  2. служебный (probe) IP вытесняется, если CDN его больше не отдаёт;
  3. query-IP вытесняется, когда не встречался дольше IP_RETENTION;
  4. старые записи domains.json (ip -> bool) нормализуются без падения;
  5. лимит MAX_IPS_PER_DOMAIN соблюдается.
"""
import json
import os
import sys
import tempfile
import time

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

import config

TMP = tempfile.mkdtemp(prefix="dgw-test-")
config.DATA_FILE = os.path.join(TMP, "domains.json")

import domain_store  # noqa: E402
import dns_server  # noqa: E402

domain_store.DATA_FILE = config.DATA_FILE
dns_server.IP_RETENTION = 3600
dns_server.MAX_IPS_PER_DOMAIN = 3

STREAM_HOST = "rr1---sn-4g5e6nze.googlevideo.com"
MANAGED = "*.googlevideo.com"
FAILS = []


def check(cond, msg):
    print(("  OK   " if cond else "  FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


class FakeRouteManager:
    """Повторяет контракт RouteManager: active_ips — источник правды для ipset."""

    def __init__(self):
        self.active_ips = set()

    def add_route(self, ip):
        self.active_ips.add(ip)
        return True

    def remove_route(self, ip):
        self.active_ips.discard(ip)
        return True

    def sync_routes(self, ips, skip_deletes=False):
        self.active_ips &= set(ips)
        self.active_ips |= set(ips)


def make_server(resolved):
    store = domain_store.DomainStore()
    store.add_domain(MANAGED)
    rm = FakeRouteManager()
    srv = dns_server.DNSServer(store, rm)
    srv._resolve_domain_subnames = lambda domain: list(resolved)
    return store, rm, srv


def client_query(store, rm, host, ip, ttl=300):
    """Имитация handle_query(): клиент спросил хост CDN."""
    if not store.add_ip_for_domain(host, ip, ttl, source="query"):
        store.touch_ip(host, ip)
    rm.add_route(ip)
    store.mark_route_added(host, ip)


print("1) query-IP активного стрима переживает ре-резолвинг")
store, rm, srv = make_server([("1.1.1.1", 300)])
srv._refresh_all_managed()
client_query(store, rm, STREAM_HOST, "173.194.187.198")
check("173.194.187.198" in rm.active_ips, "маршрут стрима добавлен после запроса клиента")
srv._resolve_domain_subnames = lambda domain: [("1.1.1.1", 300), ("3.3.3.3", 300)]
srv._refresh_all_managed()
check("173.194.187.198" in store.get_domain_ips(MANAGED), "IP стрима остался в domains.json")
check("173.194.187.198" in rm.active_ips, "маршрут стрима остался в ipset/active_ips")
check(store.get_ip_meta(STREAM_HOST, "173.194.187.198")["source"] == "query",
      "source у IP стрима = query")

print("2) probe-IP вытесняется, если CDN его больше не отдаёт")
store2, rm2, srv2 = make_server([("10.0.0.1", 300)])
srv2._refresh_all_managed()
srv2._resolve_domain_subnames = lambda domain: [("10.0.0.2", 300)]
srv2._refresh_all_managed()
check("10.0.0.1" not in store2.get_domain_ips(MANAGED), "probe-IP убран из domains.json")
check("10.0.0.1" not in rm2.active_ips, "маршрут probe-IP удалён")

print("3) query-IP вытесняется после IP_RETENTION")
store3, rm3, srv3 = make_server([("20.0.0.1", 300)])
srv3._refresh_all_managed()
client_query(store3, rm3, STREAM_HOST, "20.0.0.9")
old = time.time() - dns_server.IP_RETENTION - 60
store3.domains[MANAGED]["20.0.0.9"].update(
    {"last_seen": old, "last_resolved": old, "source": "query"})
store3.save()
srv3._resolve_domain_subnames = lambda domain: [("20.0.0.1", 300)]
srv3._refresh_all_managed()
check("20.0.0.9" not in store3.get_domain_ips(MANAGED),
      "query-IP старше IP_RETENTION убран из domains.json")
check("20.0.0.9" not in rm3.active_ips, "маршрут query-IP старше IP_RETENTION удалён")

print("4) старый формат domains.json нормализуется")
with open(config.DATA_FILE, "w") as f:
    json.dump({"example.com": {"5.5.5.5": True},
               "*.googlevideo.com": {"6.6.6.6": {"route_added": True, "ttl": 120,
                                                 "last_resolved": 1700000000}}}, f)
store4 = domain_store.DomainStore()
meta_bool = store4.get_ip_meta("example.com", "5.5.5.5")
meta_dict = store4.get_ip_meta("www.googlevideo.com", "6.6.6.6")
check(meta_bool.get("source") == "probe" and meta_bool.get("last_seen") == 0,
      "старый bool-формат -> source=probe, last_seen=0")
check(meta_dict.get("ttl") == 120 and meta_dict.get("last_seen") == 1700000000,
      "старый dict-формат без last_seen -> last_seen=last_resolved")

print("5) лимит MAX_IPS_PER_DOMAIN соблюдается")
store5, rm5, srv5 = make_server([("30.0.0.1", 300)])
srv5._refresh_all_managed()
for i in range(2, 8):
    client_query(store5, rm5, f"rr{i}---sn-x.googlevideo.com", f"30.0.0.{i}")
    time.sleep(0.01)
srv5._refresh_all_managed()
count = len(store5.get_domain_ips(MANAGED))
check(count <= dns_server.MAX_IPS_PER_DOMAIN,
      f"IP на домен не больше {dns_server.MAX_IPS_PER_DOMAIN} (было {count})")

print()
if FAILS:
    print(f"ПРОВАЛЕНО: {len(FAILS)}")
    for f in FAILS:
        print(" - " + f)
    sys.exit(1)
print("Все проверки пройдены")
