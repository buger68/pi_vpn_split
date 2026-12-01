"""Тест атомарного сохранения domains.json.

Запуск: python3 tools/test_domains_atomic_save.py
Зачем: 15.11.2026 рестарт контейнера (SIGTERM) попал в момент записи domains.json —
файл остался обрезанным на середине JSON, load() получил JSONDecodeError и стартовал
с пустым списком доменов (39 из 67 доменов выпали из управления).

Проверяет:
  1. save() пишет через .tmp + os.replace и не оставляет .tmp;
  2. прерванная запись (исключение в json.dump) НЕ портит существующий domains.json;
  3. битый domains.json + целый .tmp -> восстановление из .tmp;
  4. битый domains.json без .tmp -> пустой список, без падения;
  5. сохранённое состояние читается новым экземпляром DomainStore.
"""
import json
import os
import shutil
import sys
import tempfile

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

import domain_store  # noqa: E402

TMP = tempfile.mkdtemp(prefix="dgw-store-")
DATA = os.path.join(TMP, "domains.json")
domain_store.DATA_FILE = DATA

FAILS = []
REAL_DUMP = json.dump


def check(cond, msg):
    print(("  OK   " if cond else "  FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def read_raw():
    with open(DATA) as f:
        return f.read()


# ---- 1. обычное сохранение ----
store = domain_store.DomainStore()
store.domains = {"example.com": {"1.2.3.4": {"route_added": True, "ttl": 60,
                                            "last_resolved": 1, "last_seen": 1,
                                            "source": "query"}}}
store.save()
check(os.path.exists(DATA) and not os.path.exists(DATA + ".tmp"),
      "save() создал domains.json и не оставил .tmp")
check(json.loads(read_raw())["example.com"]["1.2.3.4"]["route_added"] is True,
      "файл содержит сохранённый IP")

# ---- 2. прерванная запись не портит файл ----
good_tail = read_raw()


def broken_dump(obj, fp, *a, **k):
    fp.write('{"example.com": {"5.6.7.8": ')   # частично записали и «умерли»
    raise IOError("kill")


json.dump = broken_dump
try:
    store.domains["new.com"] = {}
    store.save()
    check(False, "save() должен был упасть при прерванной записи")
except IOError:
    check(True, "прерванная запись -> исключение I/O")
finally:
    json.dump = REAL_DUMP

check(read_raw() == good_tail, "прерванная запись не изменила domains.json (атомарность)")
check(json.loads(read_raw())["example.com"]["1.2.3.4"]["route_added"] is True,
      "старые данные целы после прерванной записи")

# ---- 3. восстановление из .tmp ----
with open(DATA, "w") as f:
    f.write('{"example.com": {"1.2.3.4": ', )   # обрезано, как после kill
with open(DATA + ".tmp", "w") as f:
    json.dump({"example.com": {}, "recovered.com": {}}, f)
store2 = domain_store.DomainStore()
check(sorted(store2.domains) == ["example.com", "recovered.com"],
      "битый domains.json восстановлен из .tmp")

# ---- 4. битый файл без .tmp ----
os.remove(DATA + ".tmp")
store3 = domain_store.DomainStore()
check(store3.domains == {}, "битый домен-файл без .tmp -> пустой список, без падения")

# ---- 5. полный цикл ----
os.remove(DATA)
store4 = domain_store.DomainStore()
store4.add_domain("a.com")
store4.add_ip_for_domain("a.com", "9.9.9.9", ttl=30, source="query")
store5 = domain_store.DomainStore()
check(store5.list_domains() == ["a.com"], "домен выжил перезагрузку store")
check(list(store5.get_domain_ips("a.com")) == ["9.9.9.9"], "IP выжил перезагрузку store")
check(not os.path.exists(DATA + ".tmp"), "после всех записей .tmp отсутствует")

# ---- 6. fallback, если os.replace невозможен (bind-mount отдельного файла -> EBUSY) ----
real_replace = os.replace


def busy_replace(src, dst, *a, **k):
    raise OSError(16, "Device or resource busy")


os.replace = busy_replace
try:
    store4.domains["b.com"] = {}
    store4.save()
    check(True, "save() не упал при EBUSY (сработал fallback)")
except OSError as e:
    check(False, f"save() упал при EBUSY: {e}")
finally:
    os.replace = real_replace

check("b.com" in json.loads(read_raw()), "fallback: данные записаны в domains.json на месте")
check(not os.path.exists(DATA + ".tmp"), "fallback: .tmp удалён")

shutil.rmtree(TMP, ignore_errors=True)
print()
if FAILS:
    print(f"ПРОВАЛЕНО {len(FAILS)}:")
    for f_ in FAILS:
        print("  - " + f_)
    sys.exit(1)
print("Все проверки пройдены")
