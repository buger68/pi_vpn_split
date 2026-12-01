import json
import os
import threading
import time
from config import DATA_FILE

class DomainStore:
    """Хранение управляемых доменов и их кэшированных IP-адресов"""

    def __init__(self):
        # domain -> {ip: {"route_added": bool, "ttl": int, "last_resolved": float,
        #                 "last_seen": float, "source": "query"|"probe"}}
        self.domains = {}
        self._last_save = 0.0
        # Потокобезопасность. В store одновременно лезут: потоки DNS-запросов клиентов
        # (handle_query), фоновый ре-резолвинг (refresh) и HTTP API (web_ui).
        # Без лока: "dictionary changed size during iteration", исключение уходило в
        # handle_query → клиенту вместо DNS-ответа ТИШИНА до таймаута → стрим YouTube
        # вставал. RLock — реентерабелен: save() под локом вызывается из методов.
        self._lock = threading.RLock()
        self.load()

    @staticmethod
    def _read_json(path):
        """Прочитать JSON из файла. None — если файла нет или он битый/обрезанный."""
        try:
            with open(path, "r") as f:
                return json.load(f)
        except FileNotFoundError:
            return None
        except (json.JSONDecodeError, IOError, UnicodeDecodeError):
            return None

    def load(self):
        raw = self._read_json(DATA_FILE)
        if not isinstance(raw, dict) and os.path.exists(DATA_FILE + ".tmp"):
            # DATA_FILE отсутствует или повреждён (например запись прервал kill контейнера) —
            # пробуем .tmp от недописанной атомарной записи
            raw = self._read_json(DATA_FILE + ".tmp")
            if isinstance(raw, dict):
                print(f"[STORE] {DATA_FILE} повреждён — восстановлен из .tmp")
        if isinstance(raw, dict):
            # Нормализация старого формата (если домен -> {ip: bool})
            self.domains = {}
            for domain, value in raw.items():
                if isinstance(value, dict):
                    ips = {}
                    for k, v in value.items():
                        if isinstance(v, bool):
                            ips[k] = {"route_added": v, "ttl": 300, "last_resolved": 0,
                                      "last_seen": 0, "source": "probe"}
                        elif isinstance(v, dict):
                            last_resolved = v.get("last_resolved", 0)
                            ips[k] = {
                                "route_added": v.get("route_added", False),
                                "ttl": v.get("ttl", 300),
                                "last_resolved": last_resolved,
                                # когда IP в последний раз приходил в ответе на запрос КЛИЕНТА
                                "last_seen": v.get("last_seen", last_resolved),
                                # "query" — IP пришёл из реального DNS-запроса (активный стрим),
                                # "probe" — из служебного ре-резолвинга поддоменов
                                "source": v.get("source", "probe"),
                            }
                    self.domains[domain] = ips
                else:
                    self.domains[domain] = value
        elif os.path.exists(DATA_FILE):
            print(f"[STORE] {DATA_FILE} не читается как JSON — стартую с пустым списком")

    def save(self):
        dirname = os.path.dirname(DATA_FILE)
        if dirname and not os.path.exists(dirname):
            os.makedirs(dirname, exist_ok=True)
        # Атомарная запись: сначала .tmp + fsync, потом os.replace.
        # Иначе kill/рестарт контейнера в момент json.dump оставляет ОБРЕЗАННЫЙ domains.json:
        # 15.11.2026 так потерялись 39 доменов из 67 (Docker прислал SIGTERM во время save,
        # файл кончился на середине объекта, load() получил JSONDecodeError -> пустой список).
        # Лок обязателен: два потока (DNS-запросы + API) не должны писать один .tmp.
        with self._lock:
            tmp = DATA_FILE + ".tmp"
            try:
                with open(tmp, "w") as f:
                    json.dump(self.domains, f, indent=2)
                    f.flush()
                    os.fsync(f.fileno())
            except Exception:
                # недописанный .tmp не должен пережить сбой: иначе при следующем
                # старте load() может подхватить его как «более свежий»
                try:
                    os.remove(tmp)
                except OSError:
                    pass
                raise
            try:
                os.replace(tmp, DATA_FILE)
            except OSError as e:
                # DATA_FILE — точка монтирования bind-mount'а ОТДЕЛЬНОГО файла:
                # rename поверх неё даёт EBUSY. Пишем на месте (не атомарно), источник — память.
                print(f"[STORE] атомарная замена не удалась ({e}) — пишу domains.json на месте")
                with open(DATA_FILE, "w") as f:
                    json.dump(self.domains, f, indent=2)
                try:
                    os.remove(tmp)
                except OSError:
                    pass
            self._last_save = time.time()

    def save_throttled(self, interval: float = 2.0):
        """Сохранить состояние, но не чаще `interval` секунд.

        `last_seen` обновляется на каждый DNS-запрос клиента (их десятки в секунду),
        переписывать при этом весь `domains.json` накладно — терять пару секунд
        точности не страшно.
        """
        if time.time() - self._last_save >= interval:
            self.save()

    def add_domain(self, domain: str):
        domain = domain.strip().lower()
        with self._lock:
            if domain not in self.domains:
                self.domains[domain] = {}
                self.save()
                return True
        return False

    def remove_domain(self, domain: str):
        domain = domain.strip().lower()
        with self._lock:
            if domain in self.domains:
                ips = dict(self.domains[domain])
                del self.domains[domain]
                self.save()
                # Возвращаем список IP (ключей), для удаления маршрутов
                return ips
        return {}

    def list_domains(self):
        with self._lock:
            return list(self.domains.keys())

    def _find_managed_domain(self, domain: str) -> str:
        """Найти управляемый домен (точный или wildcard), к которому относится domain"""
        domain = domain.strip().lower()
        if domain in self.domains:
            return domain
        # Проверка wildcard
        parts = domain.split(".")
        for i in range(1, len(parts)):
            wildcard = "*." + ".".join(parts[i:])
            if wildcard in self.domains:
                return wildcard
        return None

    def add_ip_for_domain(self, domain: str, ip: str, ttl: int = 300, source: str = "probe"):
        """Добавить IP к управляемому домену (с учётом wildcard).

        `source="query"` — IP пришёл из реального запроса клиента (вероятно, идёт стрим).
        Такие IP защищены от удаления ре-резолвингом (см. `DNSServer._refresh_all_managed`).
        """
        with self._lock:
            managed = self._find_managed_domain(domain)
            if not managed:
                return False
            now = time.time()
            ips = self.domains[managed]
            if ip not in ips:
                ips[ip] = {
                    "route_added": False,
                    "ttl": ttl,
                    "last_resolved": now,
                    "last_seen": now if source == "query" else 0,
                    "source": source,
                }
                self.save()
                return True
            # IP уже известен: запрос клиента «усиливает» запись и продлевает ей жизнь,
            # служебный ре-резолвинг источник не понижает
            info = ips[ip]
            if source == "query":
                info["source"] = "query"
                info["last_seen"] = now
                self.save_throttled()
            return False

    def touch_ip(self, domain: str, ip: str) -> bool:
        """Клиент снова спросил этот IP — продлить защиту от удаления."""
        with self._lock:
            managed = self._find_managed_domain(domain)
            if managed and ip in self.domains.get(managed, {}):
                info = self.domains[managed][ip]
                info["source"] = "query"
                info["last_seen"] = time.time()
                self.save_throttled()
                return True
            return False

    def get_ip_meta(self, domain: str, ip: str) -> dict:
        """Метаданные IP (ttl, last_resolved, last_seen, source, route_added)."""
        with self._lock:
            managed = self._find_managed_domain(domain)
            if managed:
                return dict(self.domains.get(managed, {}).get(ip, {}))
        return {}

    def update_ip_ttl(self, domain: str, ip: str, ttl: int):
        """Обновить TTL и время последнего разрешения для IP (source не меняем)"""
        with self._lock:
            managed = self._find_managed_domain(domain)
            if managed and ip in self.domains.get(managed, {}):
                self.domains[managed][ip]["ttl"] = ttl
                self.domains[managed][ip]["last_resolved"] = time.time()
                self.save_throttled()

    def remove_ip_for_domain(self, domain: str, ip: str) -> bool:
        """Удалить IP у управляемого домена (когда CDN перестал его отдавать).

        Без этого список IP/маршрутов пухнет бесконечно: ре-резолвинг каждую минуту
        добавлял новые адреса CDN, а старые оставались в ipset и в таблице маршрутов.
        """
        with self._lock:
            managed = self._find_managed_domain(domain)
            if managed and ip in self.domains.get(managed, {}):
                del self.domains[managed][ip]
                self.save()
                return True
            return False

    def mark_route_added(self, domain: str, ip: str):
        """Отметить, что маршрут для IP добавлен"""
        with self._lock:
            managed = self._find_managed_domain(domain)
            if managed and ip in self.domains.get(managed, {}):
                self.domains[managed][ip]["route_added"] = True
                self.save()

    def get_domain_ips(self, domain: str):
        with self._lock:
            domain = domain.strip().lower()
            if domain in self.domains:
                return list(self.domains[domain].keys())
        return []

    def get_domain_ips_with_meta(self, domain: str):
        """Вернуть IP с мета-данными (ttl, last_resolved, route_added)"""
        with self._lock:
            domain = domain.strip().lower()
            if domain in self.domains:
                return dict(self.domains[domain])
        return {}

    def is_managed(self, domain: str) -> bool:
        """Проверяет, управляется ли домен (точное совпадение или wildcard)"""
        with self._lock:
            return self._find_managed_domain(domain) is not None

    def is_stale(self, domain: str, ip: str, margin: int = 60) -> bool:
        """Проверить, устарел ли IP адрес домена по TTL"""
        with self._lock:
            managed = self._find_managed_domain(domain)
            if managed and ip in self.domains.get(managed, {}):
                info = self.domains[managed][ip]
                elapsed = time.time() - info.get("last_resolved", 0)
                return elapsed > (info.get("ttl", 300) + margin)
            return True

    def get_all_managed_ips(self, only_with_routes: bool = False) -> set:
        """Получить все IP управляемых доменов"""
        with self._lock:
            ips = set()
            for domain, ip_dict in self.domains.items():
                # итерация по копии: даже под локом защита от будущих правок
                for ip, info in dict(ip_dict).items():
                    if only_with_routes and not info.get("route_added", False):
                        continue
                    ips.add(ip)
            return ips

    def get_domain_ips_oldest_first(self, domain: str, protect: set = None) -> list:
        """IP домена, отсортированные по «свежести» (сначала самые старые).

        `protect` — IP, которые трогать нельзя (например, только что полученные).
        """
        domain = domain.strip().lower()
        protect = protect or set()
        with self._lock:
            items = []
            for ip, info in dict(self.domains.get(domain, {})).items():
                if ip in protect:
                    continue
                items.append((max(info.get("last_seen", 0), info.get("last_resolved", 0)), ip))
            items.sort()
            return [ip for _, ip in items]

    def get_domains_needing_refresh(self) -> list:
        """Вернуть список доменов, у которых есть IP нуждающиеся в обновлении"""
        now = time.time()
        result = []
        with self._lock:
            for domain, ip_dict in self.domains.items():
                if not ip_dict:
                    result.append(domain)
                    continue
                for ip, info in dict(ip_dict).items():
                    elapsed = now - info.get("last_resolved", 0)
                    if elapsed > (info.get("ttl", 300) + 60):
                        result.append(domain)
                        break
        return result

    def get_ip_set(self) -> set:
        """Вернуть все IP (без domain)"""
        result = set()
        with self._lock:
            for ip_dict in self.domains.values():
                for ip in list(ip_dict):
                    result.add(ip)
        return result
