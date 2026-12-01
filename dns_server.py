import socket
import struct
import threading
import time
import dns.resolver
import dns.message
import dns.query
import dns.rcode
import dns.rdatatype
import dns.flags
from config import (DNS_HOST, DNS_PORT, UPSTREAM_DNS, UPSTREAM_DOH_URL, REFRESH_INTERVAL,
                    VPN_INTERFACE, IP_RETENTION, MAX_IPS_PER_DOMAIN)
from domain_store import DomainStore

class DNSServer:
    """DNS-сервер, который перехватывает запросы к управляемым доменам"""

    def __init__(self, domain_store: DomainStore, route_manager):
        self.store = domain_store
        self.route_manager = route_manager
        self.resolver = dns.resolver.Resolver()
        self.resolver.nameservers = [UPSTREAM_DNS]

    def _resolve_via_doh(self, request: dns.message.Message) -> dns.message.Message:
        """Разрешить DNS-запрос через DoH (шифрованный)"""
        try:
            response = dns.query.https(request, UPSTREAM_DOH_URL, timeout=10)
            return response
        except Exception as e:
            print(f"[DNS] DoH ошибка, fallback к UDP: {e}")
            try:
                response = dns.query.udp(request, UPSTREAM_DNS, timeout=5)
                return response
            except Exception as e2:
                print(f"[DNS] UDP fallback ошибка: {e2}")
                raise

    def _resolve_a_via_doh(self, qname: str):
        """Разрешить A-запись домена через upstream, вернуть список (ip, ttl)"""
        try:
            answers = self.resolver.resolve(qname, "A")
            results = []
            for rdata in answers:
                results.append((str(rdata), answers.rrset.ttl if answers.rrset else 300))
            return results
        except Exception as e:
            print(f"[DNS] Ошибка resolve {qname}: {e}")
            return []

    def refresh_domains_loop(self):
        """Фоновый поток для периодического ре-резолвинга управляемых доменов"""
        print(f"[DNS] Поток ре-резолвинга запущен (интервал: {REFRESH_INTERVAL}с)")
        while True:
            time.sleep(REFRESH_INTERVAL)
            try:
                self._refresh_all_managed()
            except Exception as e:
                print(f"[DNS] Ошибка в цикле ре-резолвинга: {e}")

    def _resolve_domain_subnames(self, domain: str) -> list:
        """Для wildcard-домена резолвит несколько поддоменов, чтобы собрать больше IP"""
        if domain.startswith("*."):
            base = domain[2:]  # убираем *.
            subdomains = [
                "www." + base,
                base,
                "m." + base,
                "music." + base,
                "tv." + base,
                "video." + base,
                "api." + base,
                "cdn." + base,
            ]
        else:
            subdomains = [domain]

        all_results = {}  # ip -> ttl
        for sub in subdomains:
            try:
                results = self._resolve_a_via_doh(sub)
                for ip, ttl in results:
                    if ip not in all_results or ttl > all_results[ip]:
                        all_results[ip] = ttl
            except Exception:
                pass
        return [(ip, ttl) for ip, ttl in all_results.items()]

    def _is_protected(self, domain: str, ip: str, now: float) -> bool:
        """Недавно запрошенный клиентом IP удалять нельзя.

        Клиент резолвит реальный хост CDN (`rr1---sn-xxx.googlevideo.com`), шлюз заводит
        маршрут — но служебный ре-резолвинг такие поддомены не спрашивает и раньше считал
        IP «устаревшим». Маршрут исчезал у АКТИВНОГО стрима → трафик уходил напрямую,
        где DPI режет YouTube → видео вставало. Теперь query-IP живут `IP_RETENTION` секунд.
        """
        meta = self.store.get_ip_meta(domain, ip)
        if meta.get("source") != "query":
            return False
        last_seen = max(meta.get("last_seen", 0), meta.get("last_resolved", 0))
        return (now - last_seen) < IP_RETENTION

    def _prune_domain(self, domain: str, new_ips: set) -> list:
        """Уложить число IP домена в `MAX_IPS_PER_DOMAIN`, удаляя самые старые.

        Аварийный предохранитель от бесконечного роста: если IP на домен больше лимита,
        уходят самые старые (в т.ч. давно не спрашиваемые query-IP). Только что
        полученные от CDN IP (`new_ips`) не трогаем.
        Возвращает список IP, убранных из store (маршруты снимет финальный sync_routes).
        """
        removed = []
        extra = len(self.store.get_domain_ips(domain)) - MAX_IPS_PER_DOMAIN
        if extra <= 0:
            return removed
        for ip in self.store.get_domain_ips_oldest_first(domain, protect=set(new_ips))[:extra]:
            self.store.remove_ip_for_domain(domain, ip)
            removed.append(ip)
        return removed

    def _refresh_all_managed(self):
        """Пере-резолвить все управляемые домены, обновить маршруты"""
        domains = self.store.list_domains()
        if not domains:
            return

        print(f"[DNS] Ре-резолвинг {len(domains)} доменов...")
        all_current_ips = set()
        protected_count = 0
        stale_removals = []   # (domain, ip) — CDN больше не отдаёт
        pruned_removals = []  # (domain, ip) — сняты по лимиту MAX_IPS_PER_DOMAIN
        for domain in domains:
            try:
                old_ips = set(self.store.get_domain_ips(domain))
                new_ips_with_ttl = self._resolve_domain_subnames(domain)
                new_ips = set(ip for ip, ttl in new_ips_with_ttl)

                if not new_ips:
                    # домен временно не резолвится (сеть/CDN) — старые IP оставляем рабочими
                    all_current_ips |= old_ips
                    continue

                all_current_ips |= new_ips
                added_ips = new_ips - old_ips
                for ip, ttl in new_ips_with_ttl:
                    if ip in added_ips:
                        print(f"[DNS] Новый IP {ip} для {domain} (TTL: {ttl}с)")
                        self.store.add_ip_for_domain(domain, ip, ttl)
                        self.route_manager.add_route(ip)
                        self.store.mark_route_added(domain, ip)
                    elif ip in old_ips:
                        self.store.update_ip_ttl(domain, ip, ttl)

                # IP, которые CDN больше не отдаёт: убираем, чтобы ipset/маршруты не пухли
                # (ротация CDN каждую минуту). НО: IP, который клиент запрашивал сам и недавно
                # (реальный хост стрима), не трогаем — иначе рвём активное воспроизведение.
                now = time.time()
                protected = set()
                for ip in old_ips - new_ips:
                    if self._is_protected(domain, ip, now):
                        protected.add(ip)
                        continue
                    stale_removals.append((domain, ip))
                # защищённые IP обязаны остаться и в store, и в ipset/маршрутах
                all_current_ips |= protected
                protected_count += len(protected)
                for ip in self._prune_domain(domain, new_ips):
                    # по лимиту IP убираем даже защищённый — иначе набор растёт бесконечно
                    all_current_ips.discard(ip)
                    pruned_removals.append((domain, ip))

            except Exception as e:
                print(f"[DNS] Ошибка ре-резолвинга {domain}: {e}")

        # Убираем из store то, что CDN больше не отдаёт: если тот же IP ещё нужен
        # другому управляемому домену — оставляем (один CDN-адрес может обслуживать
        # несколько доменов). Маршруты снимает финальный sync_routes().
        for domain, ip in stale_removals:
            if ip in all_current_ips:
                continue
            print(f"[DNS] IP {ip} для {domain} устарел — убираю маршрут")
            self.store.remove_ip_for_domain(domain, ip)
        for domain, ip in pruned_removals:
            self.store.remove_ip_for_domain(domain, ip)
            if ip in all_current_ips:
                print(f"[DNS] IP {ip} снят по лимиту {MAX_IPS_PER_DOMAIN} у {domain}, "
                      f"но нужен другому домену — маршрут оставлен")
            else:
                print(f"[DNS] IP {ip} для {domain} снят по лимиту {MAX_IPS_PER_DOMAIN}")

        if protected_count:
            print(f"[DNS] Сохранено {protected_count} IP активных клиентских запросов")
        # финальная сверка с системой: в ipset/маршрутах не должно остаться ничего лишнего
        try:
            self.route_manager.sync_routes(all_current_ips)
        except Exception as e:
            print(f"[DNS] Ошибка синхронизации маршрутов: {e}")

        print(f"[DNS] Ре-резолвинг завершён (актуальных IP: {len(all_current_ips)})")

    def start(self):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((DNS_HOST, DNS_PORT))
        print(f"[DNS] Сервер запущен на {DNS_HOST}:{DNS_PORT}")
        print(f"[DNS] Upstream: {UPSTREAM_DOH_URL} (DoH), fallback: {UPSTREAM_DNS} (UDP)")

        # Запускаем фоновый поток ре-резолвинга
        refresh_thread = threading.Thread(target=self.refresh_domains_loop, daemon=True)
        refresh_thread.start()

        while True:
            data, addr = sock.recvfrom(1024)
            threading.Thread(target=self.handle_query, args=(sock, data, addr), daemon=True).start()

    def handle_query(self, sock, data, addr):
        try:
            request = dns.message.from_wire(data)
            response = dns.message.make_response(request)

            if len(request.question) == 0:
                return

            qname = str(request.question[0].name).rstrip(".")
            qtype = request.question[0].rdtype

            print(f"[DNS] Запрос: {qname} (тип {qtype})")

            # Нас интересуют только A-записи (IPv4)
            if qtype != dns.rdatatype.A:
                # Прокси запрос через DoH
                try:
                    upstream_resp = self._resolve_via_doh(request)
                    sock.sendto(upstream_resp.to_wire(), addr)
                except Exception as e:
                    print(f"[DNS] Ошибка upstream для {qname}: {e}")
                return

            if self.store.is_managed(qname):
                # Управляемый домен — резолвим сами, перехватываем IP и заводим маршруты.
                # ВАЖНО: в ЛЮБОМ исходе клиенту уходит ответ. Раньше при NXDOMAIN/ошибке
                # вылетал AttributeError (dns.flags.NXDOMAIN не существует) до sendto →
                # клиент получал ТИШИНУ и ждал до собственного таймаута: плеер YouTube
                # не переподключался → «ютуб не работает».
                try:
                    answers = self.resolver.resolve(qname, "A")
                except dns.resolver.NXDOMAIN:
                    # Имя реально не существует (ротация CDN, умерший URL стрима):
                    # честный быстрый NXDOMAIN — клиент сразу идёт дальше, а не ждёт.
                    print(f"[DNS] {qname}: NXDOMAIN от upstream")
                    response.set_rcode(dns.rcode.NXDOMAIN)
                except Exception as e:
                    print(f"[DNS] Не удалось резолвить {qname}: {e}")
                    response.set_rcode(dns.rcode.SERVFAIL)
                else:
                    for rdata in answers:
                        ip = str(rdata)
                        ttl = answers.rrset.ttl if answers.rrset else 300
                        print(f"[DNS] Управляемый домен {qname} -> {ip} (TTL: {ttl}с)")
                        # source="query": это реальный запрос клиента — IP защищаем от
                        # удаления ре-резолвингом (активный стрим не должен терять маршрут)
                        if not self.store.add_ip_for_domain(qname, ip, ttl, source="query"):
                            self.store.touch_ip(qname, ip)
                        # Добавляем маршрут через VPN (идемпотентно)
                        self.route_manager.add_route(ip)
                        self.store.mark_route_added(qname, ip)
                        # Добавляем A-запись в ответ
                        rrset = dns.rrset.RRset(
                            name=dns.name.from_text(qname + "."),
                            rdclass=dns.rdataclass.IN,
                            rdtype=dns.rdatatype.A
                        )
                        rrset.add(dns.rdtypes.IN.A.A(rdclass=dns.rdataclass.IN, rdtype=dns.rdatatype.A, address=ip))
                        response.answer.append(rrset)
            else:
                # Неуправляемый домен — прокси через DoH
                try:
                    upstream_resp = self._resolve_via_doh(request)
                    sock.sendto(upstream_resp.to_wire(), addr)
                    return
                except Exception as e:
                    print(f"[DNS] Ошибка upstream для {qname}: {e}")
                    response.set_rcode(dns.rcode.SERVFAIL)

            sock.sendto(response.to_wire(), addr)
        except Exception as e:
            print(f"[DNS] Ошибка обработки запроса: {e}")
