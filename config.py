import os


def _env_bool(name, default):
    """Bool из env; при непонятном значении — default (не падаем на старте)."""
    raw = os.getenv(name)
    if raw is None:
        return default
    value = raw.strip().lower()
    if value in ("1", "true", "yes", "on"):
        return True
    if value in ("0", "false", "no", "off"):
        return False
    return default


def _env_int(name, default):
    """Int из env; при ошибке парсинга — default."""
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        return int(raw)
    except (TypeError, ValueError):
        return default


# Порт для веб-интерфейса
WEB_PORT = int(os.getenv("WEB_PORT", "5000"))
WEB_HOST = os.getenv("WEB_HOST", "0.0.0.0")

# Порт для DNS-сервера
DNS_PORT = int(os.getenv("DNS_PORT", "53"))
DNS_HOST = os.getenv("DNS_HOST", "0.0.0.0")

# VPN: интерфейс по умолчанию (upstream) и список доступных вариантов.
#   VPN_INTERFACE  — какой туннель используется сейчас (можно переключить в веб-интерфейсе)
#   VPN_UPSTREAMS  — какие интерфейсы показывать/разрешать для переключения (через запятую)
#                    в списке могут быть и WireGuard (wg0), и AmneziaWG (awg1)
VPN_INTERFACE = os.getenv("VPN_INTERFACE", "wg0")
VPN_UPSTREAMS = [x.strip() for x in os.getenv("VPN_UPSTREAMS", VPN_INTERFACE).split(",") if x.strip()]

# Каталог с конфигами туннелей (.conf). Для awg-* и wg-* он общий: /etc/wireguard.
# (awg-quick из amneziawg-tools ищет конфиги и в /etc/amnezia/amneziawg, но путь пишем явно.)
IFACE_DIR = os.getenv("IFACE_DIR", "/etc/wireguard")

# Файл, в котором запоминается выбранный upstream (переживает перезапуск контейнера)
UPSTREAM_STATE_FILE = os.getenv("UPSTREAM_STATE_FILE", "/app/upstream.json")

# Тип туннеля: "auto" (определяем по имени/конфигу), "wg" (WireGuard) или "awg" (AmneziaWG)
VPN_TYPE = os.getenv("VPN_TYPE", "auto").lower()

# ------------------------- auto-failover (пул upstream'ов по приоритету) -------------------------
# FAILOVER_ENABLED=0 — kill-switch: контроллер не запускается, POST /api/vpn/failover → 409.
FAILOVER_ENABLED = _env_bool("FAILOVER_ENABLED", True)
FAILOVER_PRIMARY = os.getenv("FAILOVER_PRIMARY", "vpn0")
FAILOVER_SECONDARY = os.getenv("FAILOVER_SECONDARY", "awg1")
# Упорядоченный список кандидатов (порядок = приоритет). Если не задан — пара PRIMARY,SECONDARY.
FAILOVER_UPSTREAMS = [x.strip() for x in os.getenv(
    "FAILOVER_UPSTREAMS", f"{FAILOVER_PRIMARY},{FAILOVER_SECONDARY}").split(",") if x.strip()]
# Период проверки и пороги анти-флаппинга
FAILOVER_INTERVAL = _env_int("FAILOVER_INTERVAL", 10)
FAILOVER_FAIL_THRESHOLD = _env_int("FAILOVER_FAIL_THRESHOLD", 2)
FAILOVER_OK_THRESHOLD = _env_int("FAILOVER_OK_THRESHOLD", 3)
FAILOVER_COOLDOWN = _env_int("FAILOVER_COOLDOWN", 180)
# Проба данных (не «интерфейс up»): TLS-handshake к IP:порт через SO_BINDTODEVICE.
# TCP-connect через tun vpn0 терминируется локально Xray и не отражает здоровье туннеля.
FAILOVER_PROBE_IP = os.getenv("FAILOVER_PROBE_IP", "1.1.1.1")
FAILOVER_PROBE_PORT = _env_int("FAILOVER_PROBE_PORT", 443)
FAILOVER_PROBE_TIMEOUT = _env_int("FAILOVER_PROBE_TIMEOUT", 3)
# 1 — TLS-handshake после connect, 0 — только TCP-connect (fallback)
FAILOVER_PROBE_TLS = _env_bool("FAILOVER_PROBE_TLS", True)
# bind — SO_BINDTODEVICE, route — временный /32 маршрут (опционально)
FAILOVER_PROBE_MODE = os.getenv("FAILOVER_PROBE_MODE", "bind").lower()
# Не проверять первые N секунд после старта (туннель/маршруты ещё поднимаются)
FAILOVER_STARTUP_GRACE = _env_int("FAILOVER_STARTUP_GRACE", 60)
# 1 — только логировать решения, не переключать
FAILOVER_DRY_RUN = _env_bool("FAILOVER_DRY_RUN", False)

# Необязательный файл с подписями для upstream'ов, которыми шлюз НЕ управляет сам.
# Такие интерфейсы (например tun `vpn0` от Xray/VLESS) поднимает внешний сервис,
# шлюз только маршрутизирует через них трафик. Формат:
#   {"vpn0": {"tool_label": "VLESS (tun)", "endpoint": "177.3.221.161:443",
#             "note": "Xray VLESS+Reality, интерфейс поднимает systemd", "hint": "systemctl status xray-vless-tun"}}
UPSTREAM_EXTRA_FILE = os.getenv("UPSTREAM_EXTRA_FILE", "/app/upstream-extra.json")

# Внешний DNS для резолвинга не-управляемых доменов
UPSTREAM_DNS = os.getenv("UPSTREAM_DNS", "8.8.8.8")

# DoH upstream (основной, шифрованный) — используется для резолвинга управляемых доменов,
# при ошибке автоматический fallback на UPSTREAM_DNS по UDP
UPSTREAM_DOH_URL = os.getenv("UPSTREAM_DOH_URL", "https://dns.quad9.net/dns-query")

# Интервал ре-резолвинга управляемых доменов (в секундах)
REFRESH_INTERVAL = int(os.getenv("REFRESH_INTERVAL", "60"))

# Сколько секунд держать IP, который приходил в ответе на запрос КЛИЕНТА (source="query"),
# после того как CDN перестал его отдавать.
# Зачем: клиент резолвит реальный хост CDN (например rr1---sn-xxx.googlevideo.com), шлюз
# заводит маршрут, а служебный ре-резолвинг такие поддомены не спрашивает и раньше считал
# IP «устаревшим» — маршрут исчезал у АКТИВНОГО стрима, и видео вставало (YouTube лагал).
IP_RETENTION = int(os.getenv("IP_RETENTION", "21600"))

# Предохранитель от бесконечного роста: максимальное число IP на домен.
# При переполнении удаляются самые старые (сначала не защищённые «query»-IP).
MAX_IPS_PER_DOMAIN = int(os.getenv("MAX_IPS_PER_DOMAIN", "300"))

# MSS clamp для TCP в туннель (tun MTU 1420). Клиенты на LAN считают MSS от своего
# MTU 1500 (1460 байт) — такие сегменты не влезают в туннель, крупные ответы/загрузки
# «подвисают» (PMTU black hole). 0 — выключить clamp.
MSS_CLAMP = int(os.getenv("MSS_CLAMP", "1360"))

# ------------------------- LAN-шлюз (Pi как роутер для домашней сети) -------------------------
# Docker держит FORWARD policy DROP: без явных accept-правил пакеты клиентов, у которых
# шлюз = 192.168.0.99, дропаются (нет интернета). Шлюз сам создаёт цепочку
# `lan_forward` (hook forward, priority -50 — раньше docker'овских FORWARD/DOCKER-USER)
# и NAT для трафика LAN → LAN-интерфейс (симметричный ответ через Pi).
LAN_FORWARD_ENABLED = os.getenv("LAN_FORWARD_ENABLED", "1").lower() not in ("0", "false", "no")
LAN_IFACE = os.getenv("LAN_IFACE", "eth0")
LAN_NET = os.getenv("LAN_NET", "192.168.0.0/24")

# Файл для хранения управляемых доменов (сохраняем настройки).
# Путь переопределяется DATA_FILE: в контейнере это /app/data/domains.json —
# КАТАЛОГ монтируется, а не отдельный файл, иначе атомарная запись (save()
# пишет .tmp и делает os.replace) невозможна: rename поверх точки монтирования
# отдельного файла даёт EBUSY.
DATA_FILE = os.getenv("DATA_FILE", os.path.join(os.path.dirname(__file__), "domains.json"))

# Статические маршруты в туннель — по АДРЕСАМ, без DNS.
# Нужны сервисам, которые ходят на зашитые в клиент IP (Telegram: DC-адреса в клиенте,
# DNS-запроса на них нет) — иначе такой трафик уходит напрямую и режется DPI.
# Формат файла: {"nets": ["91.108.4.0/22", "149.154.160.0/20", ...]} — IPv4 CIDR, правится из веб-интерфейса.
STATIC_ROUTES_FILE = os.getenv("STATIC_ROUTES_FILE",
                               os.path.join(os.path.dirname(__file__), "static-routes.json"))
