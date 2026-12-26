#!/usr/bin/env python3
"""
DNS-VPN Gateway
Шлюз + DNS-сервер с веб-интерфейсом.
Управляемые домены резолвятся, их IP попадают в ipset и направляются в туннель
(**WireGuard** `wg*` или **AmneziaWG** `awg*` — upstream переключается в веб-интерфейсе).
"""

import json
import os
import signal
import sys
import threading
import time

from config import (DNS_PORT, WEB_PORT, WEB_HOST, VPN_INTERFACE, VPN_UPSTREAMS,
                    UPSTREAM_STATE_FILE,
                    FAILOVER_ENABLED, FAILOVER_PRIMARY, FAILOVER_SECONDARY,
                    FAILOVER_UPSTREAMS,
                    FAILOVER_INTERVAL, FAILOVER_FAIL_THRESHOLD, FAILOVER_OK_THRESHOLD,
                    FAILOVER_COOLDOWN, FAILOVER_PROBE_IP, FAILOVER_PROBE_PORT,
                    FAILOVER_PROBE_TIMEOUT, FAILOVER_PROBE_TLS, FAILOVER_PROBE_MODE,
                    FAILOVER_STARTUP_GRACE, FAILOVER_DRY_RUN)
from domain_store import DomainStore
from route_manager import RouteManager
from dns_server import DNSServer
from wg_manager import WireGuardManager, available_upstreams, detect_tool, load_upstream_extra
from failover import FailoverController, Prober
from web_ui import app as web_app
import web_ui

running = True
# Ссылка на DomainStore выставляется в main(): нужна signal_handler'у, чтобы
# сохранить состояние доменов перед выходом (Docker присылает SIGTERM при рестарте).
_store = None
# Ссылка на FailoverController: останавливаем поток при завершении.
_failover = None
# upstream.json пишется из main.switch_upstream и из failover-потока (cooldown).
_state_lock = threading.Lock()


def signal_handler(signum, frame):
    global running
    print("\n[MAIN] Получен сигнал завершения...")
    running = False
    try:
        if _failover is not None:
            _failover.stop()
    except Exception as e:
        print(f"[MAIN] Не удалось остановить failover: {e}")
    # Без этого терялись последние last_seen/ttl/новые IP, а главное — не было
    # гарантии, что файл цел на момент выхода. save() атомарен (.tmp + replace).
    try:
        if _store is not None:
            _store.save()
            print("[MAIN] domains.json сохранён")
    except Exception as e:
        print(f"[MAIN] Не удалось сохранить domains.json: {e}")
    sys.exit(0)


# ------------------------- выбор upstream (persist) -------------------------
def load_state() -> dict:
    try:
        with open(UPSTREAM_STATE_FILE, "r") as f:
            return json.load(f)
    except Exception:
        return {}


def save_state(**kw):
    """Обновить upstream.json. Вызывается из двух потоков: lock + atomic replace."""
    with _state_lock:
        state = load_state()
        state.update(kw)
        tmp = f"{UPSTREAM_STATE_FILE}.tmp"
        try:
            d = os.path.dirname(UPSTREAM_STATE_FILE)
            if d:
                os.makedirs(d, exist_ok=True)
            with open(tmp, "w") as f:
                json.dump(state, f, ensure_ascii=False, indent=2)
                f.flush()
                os.fsync(f.fileno())
            try:
                os.replace(tmp, UPSTREAM_STATE_FILE)
            except OSError:
                # upstream.json может быть single-file bind-mount: rename поверх
                # точки монтирования даёт EBUSY — пишем на месте под тем же lock
                with open(UPSTREAM_STATE_FILE, "w") as f:
                    json.dump(state, f, ensure_ascii=False, indent=2)
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
        except Exception as e:
            print(f"[MAIN] Не смог сохранить состояние upstream: {e}")


def main():
    global _failover
    print("=" * 56)
    print("   DNS-VPN Gateway (upstream: WireGuard / AmneziaWG)")
    print("=" * 56)

    state = load_state()
    current_iface = state.get("interface") or VPN_INTERFACE
    print(f"[MAIN] Доступные upstream'ы: {', '.join(VPN_UPSTREAMS)}")
    print(f"[MAIN] Текущий upstream: {current_iface} (тип: {detect_tool(current_iface)})")

    global _store
    store = DomainStore()
    _store = store
    rm = RouteManager(interface=current_iface)
    mgr = WireGuardManager(interface=current_iface)

    dns = DNSServer(store, rm)

    # контроллер auto-failover создаётся ниже; здесь — чтобы switch_upstream
    # мог уведомить его о ручном переключении (closure по имени)
    failover = None

    # ---- функция переключения upstream (вызывается из веб-интерфейса) ----
    def resync_routes() -> dict:
        """Пере-применить точечные маршруты для текущего upstream.

        Нужно, когда внешний интерфейс (tun `vpn0`) пересоздали: ядро удалило маршруты
        вместе с интерфейсом, а в памяти шлюза они остались «добавленными».
        Пере-собираем active_ips по факту и заново синхронизируем IP управляемых доменов.
        """
        rm.resync_active_routes()
        ips = set()
        for domain in store.list_domains():
            for ip in store.get_domain_ips(domain):
                ips.add(ip)
        rm.sync_routes(ips)
        # пересозданный tun удаляет из ядра и default-маршрут в table 100 (он привязан к dev):
        # без этого маркированный трафик проваливается в main table (egress = домашний WAN)
        rm.setup_policy_routing()
        rm.setup_nft(rm.interface)
        print(f"[MAIN] Маршруты пере-применены для {rm.interface}: {len(ips)} IP")
        return {"interface": rm.interface, "routes": len(ips)}

    def switch_upstream(iface: str) -> dict:
        iface = (iface or "").strip()
        if not iface:
            return {"error": "Не указан интерфейс"}
        if iface not in VPN_UPSTREAMS:
            return {"error": f"Интерфейс {iface} не разрешён (см. VPN_UPSTREAMS: {', '.join(VPN_UPSTREAMS)})"}
        new_mgr = WireGuardManager(interface=iface)
        extras = load_upstream_extra()
        ext_info = extras.get(iface) if isinstance(extras.get(iface), dict) else {}
        started = False
        if not new_mgr.has_config():
            # Внешний upstream (например tun vpn0 от Xray/VLESS): конфига
            # /etc/wireguard/<iface>.conf нет, интерфейс поднимает свой сервис —
            # шлюзу остаётся только перевести на него маршрутизацию.
            if not new_mgr.get_status()["up"]:
                hint = ext_info.get("hint") or "проверь внешний сервис, который поднимает интерфейс"
                return {"error": f"Интерфейс {iface} не поднят — {hint}"}
        elif not new_mgr.get_status()["up"] or not new_mgr.config_applied():
            # поднимаем (или доводим до применения конфиг), если iface мёртв/не настроен
            ok, msg = new_mgr.start()
            started = ok
            print(f"[MAIN] Запуск {iface}: {msg}")
            if not ok:
                return {"error": msg}
        # переносим маршрутизацию на новый интерфейс
        report = rm.switch_interface(iface)
        save_state(interface=iface)
        # обновляем ссылки для веб-интерфейса
        web_ui.vpn_manager = new_mgr
        web_ui.wg_manager = new_mgr
        web_ui.current_upstream = iface
        # NAT/FORWARD для нового интерфейса
        rm.setup_nft(iface)
        report.update({"info": f"upstream = {iface} ({ext_info.get('tool_label') or new_mgr.tool_label})",
                       "started": started})
        print(f"[MAIN] Switch: {report}")
        # ручное переключение сбрасывает счётчики failover и даёт cooldown
        if failover is not None:
            failover.note_manual_switch(iface)
        return report

    # ---- auto-failover: пул кандидатов по приоритету (FAILOVER_UPSTREAMS) ----
    failover_candidates = [c for c in FAILOVER_UPSTREAMS if c in VPN_UPSTREAMS]
    if not FAILOVER_ENABLED:
        print("[MAIN] Failover выключен: FAILOVER_ENABLED=0")
    elif len(failover_candidates) < 2:
        print(f"[MAIN] Failover выключен: меньше двух кандидатов "
              f"({failover_candidates}) из VPN_UPSTREAMS ({', '.join(VPN_UPSTREAMS)})")
    else:
        prober = Prober(ip=FAILOVER_PROBE_IP, port=FAILOVER_PROBE_PORT,
                        timeout=FAILOVER_PROBE_TIMEOUT, tls=FAILOVER_PROBE_TLS,
                        mode=FAILOVER_PROBE_MODE)
        failover = FailoverController(
            candidates=failover_candidates,
            primary=failover_candidates[0],
            secondary=failover_candidates[1],
            prober=prober,
            switch_fn=switch_upstream,
            get_current=lambda: rm.interface,
            start_iface=lambda i: WireGuardManager(interface=i).start(),
            prepare_iface=lambda i: WireGuardManager(interface=i).disable_full_tunnel(),
            state_get=load_state,
            state_set=save_state,
            interval=FAILOVER_INTERVAL,
            fail_threshold=FAILOVER_FAIL_THRESHOLD,
            ok_threshold=FAILOVER_OK_THRESHOLD,
            cooldown=FAILOVER_COOLDOWN,
            startup_grace=FAILOVER_STARTUP_GRACE,
            enabled=FAILOVER_ENABLED,
            dry_run=FAILOVER_DRY_RUN,
        )
        _failover = failover

    web_ui.domain_store = store
    web_ui.route_manager = rm
    web_ui.vpn_manager = mgr
    web_ui.wg_manager = mgr
    web_ui.dns_server = dns
    web_ui.switch_upstream = switch_upstream
    web_ui.resync_routes = resync_routes
    web_ui.get_upstreams = lambda: available_upstreams(VPN_UPSTREAMS)
    web_ui.current_upstream = current_iface
    web_ui.failover = failover
    web_ui.failover_hard_disabled = not FAILOVER_ENABLED

    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)

    print(f"[MAIN] DNS-сервер на :{DNS_PORT}")
    print(f"[MAIN] Веб-интерфейс на http://{WEB_HOST}:{WEB_PORT}")

    # чистим full-tunnel правила quick-инструмента (если конфиг без Table=off)
    mgr.disable_full_tunnel()
    rm.setup_policy_routing()
    # форвардинг из LAN: Docker держит FORWARD policy drop, без этого у клиентов
    # со шлюзом 192.168.0.99 нет интернета
    rm.setup_lan_forward()

    if mgr.has_config():
        st = mgr.get_status()
        print(f"[MAIN] {mgr.tool_label} {current_iface}: "
              + ("активен" if st["up"] else "не запущен"))
        if st["up"]:
            rm.setup_nft(current_iface)
    else:
        print(f"[MAIN] Конфиг не найден: {mgr.config_path}")

    managed_ips = set()
    for domain in store.list_domains():
        for ip in store.get_domain_ips(domain):
            managed_ips.add(ip)
    if managed_ips:
        print(f"[MAIN] Синхронизация {len(managed_ips)} IP в ipset...")
        rm.sync_routes(managed_ips, skip_deletes=True)

    # Статические подсети (Telegram и т.п.) — маршрут нужен сразу, не дожидаясь DNS-запроса
    static_nets = rm.get_static_routes()
    if static_nets:
        applied = rm.apply_static_routes()
        print(f"[MAIN] Статические маршруты: {applied}/{len(static_nets)} подсетей "
              f"через {rm.interface}")

    # auto-failover стартует после настройки маршрутов (иначе проба увидит неготовый egress)
    if failover is not None and FAILOVER_ENABLED:
        failover.start()

    dns_thread = threading.Thread(target=dns.start, daemon=True)
    dns_thread.start()

    def initial_refresh():
        # ре-резолвинг 77 доменов может занять минуты — не блокируем старт веб-UI
        time.sleep(2)
        print("[MAIN] Первоначальный ре-резолвинг доменов...")
        try:
            dns._refresh_all_managed()
        except Exception as e:
            print(f"[MAIN] Ошибка при первом ре-резолвинге: {e}")

    threading.Thread(target=initial_refresh, daemon=True, name="initial-refresh").start()

    def lan_watchdog():
        """Сторож LAN-форвардинга: `docker`/`nft` перезапуски стирают таблицу filter,
        и у клиентов со шлюзом 192.168.0.99 снова пропадает интернет — возвращаем правила."""
        while running:
            time.sleep(60)
            try:
                rm.setup_lan_forward()
            except Exception as e:
                print(f"[MAIN] LAN-watchdog: {e}")

    threading.Thread(target=lan_watchdog, daemon=True).start()

    web_app.run(host=WEB_HOST, port=WEB_PORT, debug=False, use_reloader=False)


if __name__ == "__main__":
    main()
