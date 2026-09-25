#!/usr/bin/env python3
"""
DNS-VPN Gateway
Шлюз-прокси + DNS-сервер с веб-интерфейсом.
Перехватывает DNS-запросы для указанных доменов,
резолвит их IP и направляет трафик через туннель (WireGuard `wg0` ИЛИ AmneziaWG `awg1`)
используя ipset + policy routing. Upstream переключается в веб-интерфейсе.
"""

import json
import os
import threading
import sys
import signal
import time

from config import (DNS_PORT, WEB_PORT, WEB_HOST, VPN_INTERFACE, VPN_UPSTREAMS,
                    UPSTREAM_STATE_FILE)
from domain_store import DomainStore
from route_manager import RouteManager
from dns_server import DNSServer
from wg_manager import WireGuardManager, available_upstreams, detect_tool
from web_ui import app as web_app
import web_ui

running = True


def signal_handler(signum, frame):
    global running
    print("\n[MAIN] Получен сигнал завершения...")
    running = False
    sys.exit(0)


# ------------------------- выбор upstream (сохраняется между запусками) -------------------------

def load_state() -> dict:
    try:
        with open(UPSTREAM_STATE_FILE, "r") as f:
            return json.load(f)
    except Exception:
        return {}


def save_state(**kw):
    state = load_state()
    state.update(kw)
    try:
        d = os.path.dirname(UPSTREAM_STATE_FILE)
        if d:
            os.makedirs(d, exist_ok=True)
        with open(UPSTREAM_STATE_FILE, "w") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"[MAIN] Не смог сохранить состояние upstream: {e}")


def main():
    print("=" * 50)
    print("   DNS-VPN Gateway")
    print("   Шлюз + DNS + VPN маршрутизация (WireGuard / AmneziaWG)")
    print("=" * 50)

    state = load_state()
    current_iface = state.get("interface") or VPN_INTERFACE

    store = DomainStore()
    rm = RouteManager(interface=current_iface)
    wg = WireGuardManager(interface=current_iface)

    dns = DNSServer(store, rm)
    web_ui.domain_store = store
    web_ui.route_manager = rm
    web_ui.wg_manager = wg
    web_ui.dns_server = dns

    def switch_upstream(iface: str) -> dict:
        """Переключить upstream на другой туннель (вызывается из веб-интерфейса)."""
        iface = (iface or "").strip()
        if not iface:
            return {"error": "Не указан интерфейс"}
        if iface not in VPN_UPSTREAMS:
            return {"error": f"Интерфейс {iface} не разрешён "
                             f"(VPN_UPSTREAMS: {', '.join(VPN_UPSTREAMS)})"}
        new_mgr = WireGuardManager(interface=iface)
        if not new_mgr.has_config():
            return {"error": f"Нет конфига {new_mgr.config_path}"}
        started = False
        if not new_mgr.get_status()["up"]:
            ok, msg = new_mgr.start()
            started = ok
            print(f"[MAIN] Запуск {iface}: {msg}")
            if not ok:
                return {"error": msg}
        # quick-инструмент при AllowedIPs=0.0.0.0/0 ставит full-tunnel правила (3998/3999,
        # для IPv6 — 32764/32765) + таблицу 51820 — снимаем, чтобы split не сломался
        rm.disable_full_tunnel()
        report = rm.switch_interface(iface)
        save_state(interface=iface)
        web_ui.wg_manager = new_mgr
        web_ui.current_upstream = iface
        report.update({"info": f"upstream = {iface} ({new_mgr.tool_label})", "started": started})
        print(f"[MAIN] Переключение upstream: {report}")
        return report

    web_ui.switch_upstream = switch_upstream
    web_ui.get_upstreams = lambda: available_upstreams(VPN_UPSTREAMS)
    web_ui.current_upstream = current_iface

    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)

    print(f"[MAIN] DNS-сервер на :{DNS_PORT}")
    print(f"[MAIN] Веб-интерфейс на http://{WEB_HOST}:{WEB_PORT}")
    print(f"[MAIN] Доступные upstream: {', '.join(VPN_UPSTREAMS)}")
    print(f"[MAIN] VPN интерфейс: {current_iface} (тип: {detect_tool(current_iface)})")

    # Отключаем full-tunnel правила quick-инструмента (3998/3999 -> таблица 51820),
    # из-за которых ВЕСЬ трафик уходит в VPN
    rm.disable_full_tunnel()

    rm.setup_policy_routing()

    wg_up = False
    if wg.has_config():
        print(f"[MAIN] Конфиг {wg.tool_label} найден: {wg.config_path}")
        wg_status = wg.get_status()
        if wg_status["up"]:
            wg_up = True
            print(f"[MAIN] {wg.tool_label} {current_iface} активен")
        else:
            print(f"[MAIN] {wg.tool_label} {current_iface} не запущен")
    else:
        print(f"[MAIN] Конфиг не найден ({wg.config_path})")

    if wg_up:
        rm.setup_nft(current_iface)

    # Синхронизируем сохранённые IP при старте (только добавляем, не удаляем)
    managed_ips = set()
    for domain in store.list_domains():
        for ip in store.get_domain_ips(domain):
            managed_ips.add(ip)
    if managed_ips:
        print(f"[MAIN] Синхронизация {len(managed_ips)} IP в ipset...")
        rm.sync_routes(managed_ips, skip_deletes=True)

    # Запускаем DNS
    dns_thread = threading.Thread(target=dns.start, daemon=True)
    dns_thread.start()

    # Даём DNS-серверу время запуститься, потом сразу резолвим домены
    time.sleep(2)
    print("[MAIN] Первоначальный ре-резолвинг доменов...")
    try:
        dns._refresh_all_managed()
    except Exception as e:
        print(f"[MAIN] Ошибка при первом ре-резолвинге: {e}")

    web_app.run(host=WEB_HOST, port=WEB_PORT, debug=False, use_reloader=False)


if __name__ == "__main__":
    main()
