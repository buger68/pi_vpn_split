import threading
from flask import Flask, render_template, request, jsonify
from config import (WEB_HOST, WEB_PORT, VPN_INTERFACE, DNS_PORT, DATA_FILE,
                    STATIC_ROUTES_FILE)
from domain_store import DomainStore
from route_manager import RouteManager
from wg_manager import WireGuardManager
import subprocess
import json
import os

app = Flask(__name__)

# Эти будут установлены из main
domain_store: DomainStore = None
route_manager: RouteManager = None
wg_manager: WireGuardManager = None
switch_upstream = None      # функция из main: переключить upstream (wg0 <-> awg1)
resync_routes = None        # функция из main: пере-применить точечные маршруты
get_upstreams = None        # функция из main: список доступных интерфейсов
current_upstream = None     # текущий выбранный интерфейс
failover = None             # FailoverController из main (auto-failover)
failover_hard_disabled = False  # FAILOVER_ENABLED=0 → POST переключения запрещён (409)


@app.route("/")
def index():
    domains = domain_store.list_domains()
    domain_ips = {}
    for d in domains:
        ips = domain_store.get_domain_ips(d)
        domain_ips[d] = ips
    routes = route_manager.get_active_routes()
    wg_config = wg_manager.get_config() if wg_manager else ""
    wg_status = wg_manager.get_status() if wg_manager else {"up": False, "has_config": False}
    return render_template(
        "index.html",
        domains=domains,
        domain_ips=domain_ips,
        routes=routes,
        wg_config=wg_config,
        wg_status=wg_status,
        dns_port=DNS_PORT,
        web_port=WEB_PORT
    )


# ===== API: Domain Management =====

@app.route("/api/domains", methods=["GET"])
def api_list_domains():
    domains = domain_store.list_domains()
    result = {}
    for d in domains:
        ips = domain_store.get_domain_ips(d)
        result[d] = ips
    return jsonify(result)


@app.route("/api/domains/add", methods=["POST"])
def api_add_domain():
    data = request.get_json()
    if not data or "domain" not in data:
        return jsonify({"error": "Поле 'domain' обязательно"}), 400
    domain = data["domain"].strip().lower()
    if not domain:
        return jsonify({"error": "Домен не может быть пустым"}), 400
    if domain_store.add_domain(domain):
        return jsonify({"status": "ok", "domain": domain})
    return jsonify({"error": "Домен уже существует", "domain": domain}), 409


@app.route("/api/domains/remove", methods=["POST"])
def api_remove_domain():
    data = request.get_json()
    if not data or "domain" not in data:
        return jsonify({"error": "Поле 'domain' обязательно"}), 400
    domain = data["domain"].strip().lower()
    removed_ips = domain_store.remove_domain(domain)
    for ip in removed_ips:
        route_manager.remove_route(ip)
    return jsonify({"status": "ok", "domain": domain, "removed_ips": list(removed_ips.keys())})


@app.route("/api/domains/export", methods=["GET"])
def api_export_domains():
    domains = domain_store.list_domains()
    result = {}
    for d in sorted(domains):
        ips = domain_store.get_domain_ips(d)
        result[d] = ips
    return jsonify(result)


@app.route("/api/domains/import", methods=["POST"])
def api_import_domains():
    data = request.get_json()
    if not data or not isinstance(data, dict):
        return jsonify({"error": "Ожидается объект с доменами"}), 400
    
    added = []
    for domain in data:
        domain = domain.strip().lower()
        if domain and domain_store.add_domain(domain):
            added.append(domain)
    
    return jsonify({"status": "ok", "added": len(added)})


# ===== API: Routes =====

@app.route("/api/routes", methods=["GET"])
def api_list_routes():
    routes = route_manager.get_active_routes()
    return jsonify({"routes": routes})


# ===== API: статические CIDR-маршруты (Telegram и т.п.) =====

@app.route("/api/static-routes", methods=["GET"])
def api_list_static_routes():
    if not route_manager:
        return jsonify({"error": "RouteManager не инициализирован"}), 500
    return jsonify({"nets": route_manager.get_static_routes(),
                    "interface": route_manager.interface,
                    "file": STATIC_ROUTES_FILE})


@app.route("/api/static-routes/add", methods=["POST"])
def api_add_static_route():
    if not route_manager:
        return jsonify({"error": "RouteManager не инициализирован"}), 500
    data = request.get_json(silent=True) or {}
    res = route_manager.add_static_route(data.get("cidr") or data.get("net") or "")
    return (jsonify(res), 400) if "error" in res else jsonify(res)


@app.route("/api/static-routes/remove", methods=["POST"])
def api_remove_static_route():
    if not route_manager:
        return jsonify({"error": "RouteManager не инициализирован"}), 500
    data = request.get_json(silent=True) or {}
    res = route_manager.remove_static_route(data.get("cidr") or data.get("net") or "")
    return (jsonify(res), 400) if "error" in res else jsonify(res)


# ===== API: WireGuard =====

@app.route("/api/wg/status", methods=["GET"])
def api_wg_status():
    if not wg_manager:
        return jsonify({"error": "WG Manager не инициализирован"}), 500
    status = wg_manager.get_status()
    return jsonify(status)


@app.route("/api/wg/config", methods=["GET"])
def api_wg_get_config():
    if not wg_manager:
        return jsonify({"error": "WG Manager не инициализирован"}), 500
    return jsonify({
        "config": wg_manager.get_config(),
        "has_config": wg_manager.has_config()
    })


@app.route("/api/wg/config", methods=["POST"])
def api_wg_save_config():
    if not wg_manager:
        return jsonify({"error": "WG Manager не инициализирован"}), 500
    data = request.get_json()
    if not data or "config" not in data:
        return jsonify({"error": "Поле 'config' обязательно"}), 400
    success, error = wg_manager.save_config(data["config"])
    if success:
        return jsonify({"status": "ok", "message": "Конфиг сохранён"})
    return jsonify({"error": error}), 400


@app.route("/api/wg/start", methods=["POST"])
def api_wg_start():
    if not wg_manager:
        return jsonify({"error": "WG Manager не инициализирован"}), 500
    success, message = wg_manager.start()
    if success:
        return jsonify({"status": "ok", "message": message})
    return jsonify({"error": message}), 500


@app.route("/api/wg/stop", methods=["POST"])
def api_wg_stop():
    if not wg_manager:
        return jsonify({"error": "WG Manager не инициализирован"}), 500
    success, message = wg_manager.stop()
    if success:
        return jsonify({"status": "ok", "message": message})
    return jsonify({"error": message}), 500


@app.route("/api/wg/restart", methods=["POST"])
def api_wg_restart():
    if not wg_manager:
        return jsonify({"error": "WG Manager не инициализирован"}), 500
    success, message = wg_manager.restart()
    if success:
        return jsonify({"status": "ok", "message": message})
    return jsonify({"error": message}), 500


# ===== API: Status =====

@app.route("/api/status", methods=["GET"])
def api_status():
    wg_status = wg_manager.get_status() if wg_manager else {}
    return jsonify({
        "domains_count": len(domain_store.list_domains()),
        "routes_count": len(route_manager.get_active_routes()),
        "static_routes_count": len(route_manager.get_static_routes()),
        "vpn_interface": wg_status.get("interface") or current_upstream or VPN_INTERFACE,
        "upstream": current_upstream,
        "vpn_tool": wg_status.get("tool", ""),
        "vpn_tool_label": wg_status.get("tool_label", ""),
        "wg_up": wg_status.get("up", False),
        "wg_has_config": wg_status.get("has_config", False),
        "wg_default_via_wg": wg_status.get("default_via_wg", False)
    })


# ===== API: Settings =====

CONFIG_FILE = os.path.join(os.path.dirname(__file__), "config.py")

@app.route("/api/settings", methods=["GET"])
def api_get_settings():
    return jsonify({
        "dns_port": DNS_PORT,
        "web_port": WEB_PORT,
        "vpn_interface": VPN_INTERFACE
    })


@app.route("/api/settings", methods=["POST"])
def api_save_settings():
    """Сохранить настройки портов в config.py"""
    data = request.get_json()
    if not data:
        return jsonify({"error": "Нет данных"}), 400
    
    new_dns = data.get("dns_port", DNS_PORT)
    new_web = data.get("web_port", WEB_PORT)
    
    # Читаем текущий config.py и заменяем порты
    try:
        with open(CONFIG_FILE, "r") as f:
            content = f.read()
    except:
        return jsonify({"error": "Не удалось прочитать config.py"}), 500
    
    # Замена значений
    import re
    content = re.sub(r'WEB_PORT\s*=\s*int\(os\.getenv\("WEB_PORT",\s*"[^"]*"\)\)',
                     f'WEB_PORT = int(os.getenv("WEB_PORT", "{new_web}"))', content)
    content = re.sub(r'DNS_PORT\s*=\s*int\(os\.getenv\("DNS_PORT",\s*"[^"]*"\)\)',
                     f'DNS_PORT = int(os.getenv("DNS_PORT", "{new_dns}"))', content)
    
    try:
        with open(CONFIG_FILE, "w") as f:
            f.write(content)
    except:
        return jsonify({"error": "Не удалось записать config.py"}), 500
    
    return jsonify({"status": "ok", "message": "Настройки сохранены. Перезапустите сервис для применения."})


# ===== API: Backup =====

@app.route("/api/backup/export", methods=["GET"])
def api_backup_export():
    """Полный экспорт: WG конфиг + домены + их IP"""
    wg_config = wg_manager.get_config() if wg_manager else ""
    
    domains = {}
    for d in sorted(domain_store.list_domains()):
        ips = domain_store.get_domain_ips(d)
        domains[d] = ips
    
    backup = {
        "version": "1.0",
        "dns_port": DNS_PORT,
        "web_port": WEB_PORT,
        "vpn_interface": VPN_INTERFACE,
        "wireguard_config": wg_config,
        "domains": domains,
        "active_routes": route_manager.get_active_routes(),
        "exported_at": __import__('datetime').datetime.now().isoformat()
    }
    
    return jsonify(backup)


@app.route("/api/backup/import", methods=["POST"])
def api_backup_import():
    """Полный импорт: WG конфиг + домены"""
    data = request.get_json()
    if not data:
        return jsonify({"error": "Нет данных"}), 400
    
    results = {"domains_added": 0, "wg_config_loaded": False}
    
    # Импорт WireGuard конфига
    if "wireguard_config" in data and data["wireguard_config"]:
        if wg_manager:
            success, error = wg_manager.save_config(data["wireguard_config"])
            if success:
                results["wg_config_loaded"] = True
    
    # Импорт доменов
    if "domains" in data and isinstance(data["domains"], dict):
        for domain in data["domains"]:
            domain = domain.strip().lower()
            if domain and domain_store.add_domain(domain):
                results["domains_added"] += 1
    
    return jsonify({
        "status": "ok",
        "message": f"Импортировано: {results['domains_added']} доменов, WG конфиг {'загружен' if results['wg_config_loaded'] else 'не изменён'}",
        "details": results
    })


# ===== API: Presets =====

PRESETS = {
    "youtube": {
        "name": "YouTube",
        "domains": [
            "*.youtube.com", "*.ytimg.com", "*.googlevideo.com",
            "*.googleapis.com", "*.ggpht.com", "*.youtu.be",
            "*.yt.be", "*.withyoutube.com"
        ]
    },
    "telegram": {
        "name": "Telegram",
        "domains": [
            "*.telegram.org", "*.t.me", "*.telegram.me",
            "*.stel.com", "*.tg.dev"
        ]
    },
    "chatgpt": {
        "name": "ChatGPT",
        "domains": [
            "*.openai.com", "*.chatgpt.com", "*.oaistatic.com",
            "*.oaiusercontent.com", "*.ai.com", "*.chat.com"
        ]
    }
}

@app.route("/api/presets", methods=["GET"])
def api_presets():
    return jsonify({k: v["name"] for k, v in PRESETS.items()})


@app.route("/api/presets/<preset_id>/apply", methods=["POST"])
def api_apply_preset(preset_id):
    if preset_id not in PRESETS:
        return jsonify({"error": "Пресет не найден"}), 404
    
    preset = PRESETS[preset_id]
    added = []
    for domain in preset["domains"]:
        if domain_store.add_domain(domain):
            added.append(domain)
    
    return jsonify({"status": "ok", "preset": preset_id, "name": preset["name"], "added": len(added)})


@app.route("/api/presets/<preset_id>/remove", methods=["POST"])
def api_remove_preset(preset_id):
    if preset_id not in PRESETS:
        return jsonify({"error": "Пресет не найден"}), 404
    
    preset = PRESETS[preset_id]
    removed = []
    for domain in preset["domains"]:
        removed_ips = domain_store.remove_domain(domain)
        for ip in removed_ips:
            route_manager.remove_route(ip)
        if removed_ips is not None:
            removed.append(domain)
    
    return jsonify({"status": "ok", "preset": preset_id, "name": preset["name"], "removed": len(removed)})


# ===== API: Upstream (WireGuard / AmneziaWG) =====

@app.route("/api/vpn/upstreams", methods=["GET"])
def api_vpn_upstreams():
    """Список доступных туннелей: wg0 (WireGuard), awg1 (AmneziaWG) и т.п."""
    items = get_upstreams() if get_upstreams else []
    return jsonify({
        "current": current_upstream,
        "upstreams": items,
    })


@app.route("/api/vpn/switch", methods=["POST"])
def api_vpn_switch():
    """Переключить upstream. Тело: {"interface": "awg1"} (или {"upstream": "awg1"})."""
    data = request.get_json(silent=True) or {}
    iface = (data.get("interface") or data.get("upstream") or "").strip()
    if not iface:
        return jsonify({"error": "Поле 'interface' обязательно"}), 400
    if switch_upstream is None:
        return jsonify({"error": "Переключение недоступно"}), 500
    result = switch_upstream(iface)
    if isinstance(result, dict) and result.get("error"):
        return jsonify(result), 400
    return jsonify({"status": "ok", **result})


@app.route("/api/vpn/resync", methods=["POST"])
def api_vpn_resync():
    """Пере-применить точечные маршруты (вызывается после пересоздания внешнего tun)."""
    if resync_routes is None:
        return jsonify({"error": "Ре-синхронизация недоступна"}), 500
    result = resync_routes()
    return jsonify({"status": "ok", **(result or {})})


# ===== API: Auto-failover =====

_TRUE_STRINGS = ("1", "true", "yes", "on")
_FALSE_STRINGS = ("0", "false", "no", "off")


def _parse_bool(value):
    """Строгий bool: True/False, 1/0, "1"/"0"/"true"/"false"/"yes"/"no"/"on"/"off"."""
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        v = value.strip().lower()
        if v in _TRUE_STRINGS:
            return True
        if v in _FALSE_STRINGS:
            return False
    raise ValueError(f"ожидается bool, получено {value!r}")


@app.route("/api/vpn/failover", methods=["GET"])
def api_failover_status():
    if failover is None:
        return jsonify({"error": "Failover недоступен (проверьте FAILOVER_* и VPN_UPSTREAMS)"}), 500
    return jsonify(failover.status())


@app.route("/api/vpn/failover", methods=["POST"])
def api_failover_config():
    """Включить/выключить failover и dry-run. Тело: {"enabled": bool, "dry_run": bool}."""
    if failover is None:
        return jsonify({"error": "Failover недоступен (проверьте FAILOVER_* и VPN_UPSTREAMS)"}), 500
    if failover_hard_disabled:
        return jsonify({"error": "Failover отключён настройкой FAILOVER_ENABLED=0"}), 409
    data = request.get_json(silent=True)
    if data is None:
        data = {}
    if not isinstance(data, dict):
        return jsonify({"error": "Ожидается JSON-объект"}), 400
    try:
        enabled = _parse_bool(data["enabled"]) if "enabled" in data else None
        dry_run = _parse_bool(data["dry_run"]) if "dry_run" in data else None
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    if enabled is not None:
        failover.set_enabled(enabled)
    if dry_run is not None:
        failover.set_dry_run(dry_run)
    return jsonify({"status": "ok", **failover.status()})


@app.route("/api/vpn/failover/check", methods=["POST"])
def api_failover_check():
    """Одна проверка прямо сейчас (не дожидаясь интервала)."""
    if failover is None:
        return jsonify({"error": "Failover недоступен (проверьте FAILOVER_* и VPN_UPSTREAMS)"}), 500
    if failover_hard_disabled:
        return jsonify({"error": "Failover отключён настройкой FAILOVER_ENABLED=0"}), 409
    result = failover.check_once()
    return jsonify({"status": "ok", "result": result, "state": failover.status()})


@app.route("/api/vpn/<string:action>", methods=["POST"])
def api_vpn_action(action):
    """start / stop / restart текущего туннеля."""
    if wg_manager is None:
        return jsonify({"error": "Менеджер недоступен"}), 500
    if action == "start":
        ok, msg = wg_manager.start()
    elif action == "stop":
        ok, msg = wg_manager.stop()
    elif action == "restart":
        ok, msg = wg_manager.restart()
    else:
        return jsonify({"error": "Неизвестное действие"}), 404
    return jsonify({"status": "ok" if ok else "error", "message": msg,
                    "interface": wg_manager.interface, "tool": wg_manager.tool})


def run_web_server():
    print(f"[WEB] Веб-интерфейс запущен на http://{WEB_HOST}:{WEB_PORT}")
    app.run(host=WEB_HOST, port=WEB_PORT, debug=False, use_reloader=False)