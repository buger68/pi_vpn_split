# pi_vpn_split — DNS-based VPN Split Tunnelling

Route traffic to specific domains (YouTube, Telegram, ChatGPT) through WireGuard VPN without affecting the rest of your network traffic.

## Architecture

```
Client → AdGuard Home (:53) → DNS-VPN Gateway (:5353) → resolves managed domains → adds point-to-point routes via wg0 → only matching IPs go through VPN
```

## Requirements

- **Raspberry Pi** or any Linux host with Docker
- **WireGuard config** from your VPN provider (set `AllowedIPs = 0.0.0.0/0, ::/0`)
- Docker + Docker Compose installed

## Quick Start (one-line host setup)

```bash
# 1. Run host setup (ip_forward, iptables, ipset, systemd-resolved, etc.)
sudo bash host_setup.sh

# 2. Create WireGuard config directory and place your config
sudo mkdir -p /etc/wireguard
# IMPORTANT: Save your WG config to /etc/wireguard/wg0.conf
# Keep AllowedIPs = 0.0.0.0/0, ::/0 — the script will clean up unwanted routes

# 3. Start services
docker compose pull && docker compose up -d

# 4. Complete AdGuard Home setup at http://YOUR_PI_IP:3000
#    - Web interface: 0.0.0.0:3000
#    - DNS port: 53
#    - Upstream DNS: 127.0.0.1:5353
#    - Bootstrap DNS: 8.8.8.8, 1.1.1.1

# 5. Open DNS-VPN Gateway at http://YOUR_PI_IP:3001
#    - Upload your WG config (if not already in /etc/wireguard/wg0.conf)
#    - Click "+ YouTube", "+ Telegram", "+ ChatGPT"
#    - Your clients should now get DNS from AdGuard, and traffic to managed domains goes through VPN
```

## WireGuard Config Note

Your `wg0.conf` **must** include `AllowedIPs = 0.0.0.0/0, ::/0`. This is required for the VPN server to accept the connection. The `dns-vpn-gateway` service on startup will automatically remove `wg-quick` routing rules that would redirect all traffic through the VPN. Only IPs of managed domains will be routed through wg0.

Do **NOT** set `DNS = ...` in your WG config — DNS is handled by AdGuard Home.

## Ports

| Service | Port | Description |
|---|---|---|
| AdGuard Home | :53 (UDP) | DNS server for clients |
| AdGuard Home | :80 (TCP) | AdGuard web UI |
| DNS-VPN Gateway | :3001 (TCP) | Domain management web UI |
| DNS-VPN Gateway | :5353 (UDP) | DNS upstream for AdGuard |

## Manual Setup (without host_setup.sh)

```bash
# Enable IP forwarding
sudo sysctl -w net.ipv4.ip_forward=1
echo "net.ipv4.ip_forward=1" | sudo tee /etc/sysctl.d/99-ipforward.conf

# Allow packet forwarding in iptables
sudo iptables -P FORWARD ACCEPT

# Create ipset
sudo ipset create vpn_domains hash:net family inet 2>/dev/null || true

# Add iptables mangle rules
sudo iptables -t mangle -A PREROUTING -m set --match-set vpn_domains dst -j MARK --set-mark 0x01
sudo iptables -t mangle -A FORWARD -m set --match-set vpn_domains dst -j MARK --set-mark 0x01

# Setup policy routing
sudo ip route replace default dev wg0 table 100
sudo ip rule add fwmark 0x1 table 100 priority 4000

# Stop systemd-resolved (frees port 53)
sudo systemctl stop systemd-resolved
sudo systemctl disable systemd-resolved
echo "nameserver 8.8.8.8" | sudo tee /etc/resolv.conf
```

## GitHub Container Registry

The Docker image is automatically built for `linux/arm64` and published to:

```
ghcr.io/buger68/pi_vpn_split:latest
```

## License

MIT
---

# 🇷🇺 pi_vpn_split — Разделение трафика через DNS

Направляйте трафик к определённым доменам (YouTube, Telegram, ChatGPT) через WireGuard VPN, не затрагивая остальной интернет.

## Архитектура

```
Клиент → AdGuard Home (:53) → DNS-VPN Gateway (:5353) → определяет управляемые домены → добавляет точечные маршруты через wg0 → только эти IP идут через VPN
```

## Быстрый старт (одна команда)

```bash
# 1. Настройка хоста (ip_forward, iptables, ipset, отключение systemd-resolved)
sudo bash host_setup.sh

# 2. Конфиг WireGuard
sudo mkdir -p /etc/wireguard
# Сохраните свой WG конфиг в /etc/wireguard/wg0.conf
# AllowedIPs = 0.0.0.0/0, ::/0 — ОБЯЗАТЕЛЬНО оставить, иначе сервер не примет соединение
# DNS = ... в конфиге НЕ СТАВИТЬ — DNS работает через AdGuard

# 3. Запуск
docker compose pull && docker compose up -d

# 4. Настройка AdGuard Home на http://АДРЕС_МАЛИНКИ:3000
#    - Веб-интерфейс: 0.0.0.0:3000
#    - DNS порт: 53
#    - Upstream DNS: 127.0.0.1:5353
#    - Bootstrap DNS: 8.8.8.8, 1.1.1.1

# 5. Откройте DNS-VPN Gateway на http://АДРЕС_МАЛИНКИ:3001
#    - Загрузите конфиг WG (если ещё не в /etc/wireguard/wg0.conf)
#    - Нажмите "+ YouTube", "+ Telegram", "+ ChatGPT"
```

## Важно про WireGuard

В конфиге `wg0.conf` **обязательно** должен быть `AllowedIPs = 0.0.0.0/0, ::/0` — без этого VPN-сервер не примет подключение. При старте `dns-vpn-gateway` сам удалит правила wg-quick, которые направляют весь трафик через VPN. Только IP управляемых доменов пойдут через wg0.

**Не ставьте `DNS = ...`** в конфиге WG — DNS обслуживается AdGuard Home.

## Порты

| Сервис | Порт | Назначение |
|---|---|---|
| AdGuard Home | :53 (UDP) | DNS для клиентов |
| AdGuard Home | :80 (TCP) | Веб-интерфейс AdGuard |
| DNS-VPN Gateway | :3001 (TCP) | Управление доменами |
| DNS-VPN Gateway | :5353 (UDP) | DNS upstream для AdGuard |

## Ручная настройка (без host_setup.sh)

```bash
sudo sysctl -w net.ipv4.ip_forward=1
sudo iptables -P FORWARD ACCEPT
sudo ipset create vpn_domains hash:net family inet 2>/dev/null || true
sudo iptables -t mangle -A PREROUTING -m set --match-set vpn_domains dst -j MARK --set-mark 0x01
sudo iptables -t mangle -A FORWARD -m set --match-set vpn_domains dst -j MARK --set-mark 0x01
sudo ip route replace default dev wg0 table 100
sudo ip rule add fwmark 0x1 table 100 priority 4000
sudo systemctl stop systemd-resolved && sudo systemctl disable systemd-resolved
echo "nameserver 8.8.8.8" | sudo tee /etc/resolv.conf
```

## GitHub Container Registry

Образ автоматически собирается для `linux/arm64` и публикуется в:

```
ghcr.io/buger68/pi_vpn_split:latest
```

## Upstream: WireGuard ИЛИ AmneziaWG (переключение на ходу)

Шлюз не привязан к одному туннелю — upstream выбирается на ходу из веб-интерфейса.

| Переменная env | Смысл |
|---|---|
| `VPN_INTERFACE` | upstream по умолчанию (например `wg0`) |
| `VPN_UPSTREAMS` | какие интерфейсы разрешено выбирать (`wg0,awg1`) |
| `VPN_TYPE` | `auto` \| `wg` \| `awg` (auto — по имени интерфейса и AWG-параметрам в конфиге) |
| `UPSTREAM_STATE_FILE` | где хранится выбранный upstream (по умолчанию `/app/upstream.json`, монтируется с хоста) |

Конфиги туннелей лежат в `/etc/wireguard`: `wg0.conf` (WireGuard) и `awg1.conf` (AmneziaWG).
У AWG-конфига для шлюза обязателен `Table = off` — маршрутизацией управляет сам шлюз.
Для AmneziaWG в контейнер монтируются бинарники с хоста: `/opt/amneziawg/{awg,awg-quick,amneziawg-go}`
(на Pi ядро без модуля → используется userspace `amneziawg-go`).

```bash
# переключение из UI: вкладка 🔐 WireGuard → 🔀 Upstream туннеля → «Переключить»
curl -X POST -H 'Content-Type: application/json' -d '{"interface":"awg1"}' http://192.168.0.99:3001/api/vpn/switch

# проверка
ip route show table 100        # default dev awg1 scope link
ip route get 172.217.118.4     # управляемый IP -> dev awg1
ip route get 8.8.8.8           # обычный IP -> via 192.168.0.1 dev eth0
sudo awg show awg1 | tail -3   # latest handshake / transfer
```

Переключение переносит **все** точечные маршруты, `default` таблицы 100 и правила NAT/FORWARD на выбранный
туннель — перезапуск контейнера не требуется. Выбор сохраняется в `upstream.json` и применяется после рестарта.


## Внешний upstream `vpn0` (VLESS/REALITY)

Шлюз может маршрутизировать трафик через внешний tun `vpn0`, который поднимает
systemd-сервис `xray-vless-tun` (конфигом такого интерфейса шлюз не управляет).
Подпись и подсказка задаются в `upstream-extra.json`:

```json
{
  "vpn0": {
    "tool_label": "VLESS (tun)",
    "endpoint": "177.3.221.161:443",
    "note": "Xray VLESS+Reality (SNI cdn.jsdelivr.net, flow xtls-rprx-vision); tun vpn0 поднимает systemd-сервис xray-vless-tun",
    "hint": "sudo systemctl status xray-vless-tun"
  }
}
```

`ExecStartPost` сервиса `xray-vless-tun` вызывает `POST /api/vpn/resync`: после
пересоздания интерфейса ядро теряет точечные маршруты, и шлюз пере-применяет их.
Resync (и синхронизация маршрутов) удаляет **посторонние host-route** на текущем
интерфейсе: остаются только IP управляемых доменов и статические подсети — ручные
`ip route add <ip> dev vpn0` после resync не сохраняются.

```bash
# переключиться на внешний tun
curl -X POST -H 'Content-Type: application/json' -d '{"interface":"vpn0"}' http://192.168.0.99:3001/api/vpn/switch

# пере-применить точечные маршруты после пересоздания vpn0
curl -X POST http://192.168.0.99:3001/api/vpn/resync
```

## Auto-failover: VLESS `vpn0` → AmneziaWG `awg1` (и назад)

Шлюз сам проверяет текущий upstream и при деградации переключается на резерв,
а после восстановления возвращается. Ручной switch в UI/API продолжает работать.

| Переменная env | По умолчанию | Смысл |
|---|---|---|
| `FAILOVER_ENABLED` | `1` | kill-switch: `0` — контроллер не запускается, POST `/api/vpn/failover` → 409 |
| `FAILOVER_PRIMARY` | `vpn0` | основной upstream |
| `FAILOVER_SECONDARY` | `awg1` | резерв |
| `FAILOVER_INTERVAL` | `30` | период проверки, с |
| `FAILOVER_FAIL_THRESHOLD` | `3` | подряд неудач primary для переключения |
| `FAILOVER_OK_THRESHOLD` | `3` | подряд успехов secondary для возврата |
| `FAILOVER_COOLDOWN` | `300` | пауза после переключения (анти-флаппинг), с |
| `FAILOVER_PROBE_IP` / `_PORT` | `1.1.1.1` / `443` | цель проверки данных |
| `FAILOVER_PROBE_TIMEOUT` | `5` | таймаут пробы, с |
| `FAILOVER_PROBE_TLS` | `1` | `1` — TLS-handshake, `0` — только TCP-connect |
| `FAILOVER_PROBE_MODE` | `bind` | `bind` (SO_BINDTODEVICE) или `route` (временный `/32`) |
| `FAILOVER_STARTUP_GRACE` | `60` | не проверять первые N секунд после старта |
| `FAILOVER_DRY_RUN` | `0` | только логировать решения, не переключать |

**Почему TLS, а не TCP:** TCP-connect через tun `vpn0` локально терминируется Xray
(~0.1 мс) и ничего не говорит о здоровье туннеля. Поэтому проба делает TLS-handshake
внутри сокета, привязанного к интерфейсу (`SO_BINDTODEVICE=<iface>`), до
`FAILOVER_PROBE_IP:PORT`; SNI = IP, сертификат не проверяется. Это проверяет реальный egress.

**Поведение:**

1. `N` подряд провалов primary → резерв поднимается (`awg-quick`/userspace) и проверяется пробой.
2. Переключение — только если резерв здоров, и не раньше, чем истёк cooldown.
3. На резерве: `M` успехов secondary **и** здоровая проба primary → возврат на primary.
4. Если secondary мёртв — primary проверяется, возврат после `M` подряд успешных проб (с cooldown).
5. Оба недоступны — ничего не переключаем, пишем в лог.
6. Ошибка switch — cooldown не ставится (попытка повторится на следующем интервале).
7. Ручной switch сбрасывает счётчики и ставит cooldown (в `upstream.json`, переживает рестарт).

Проба из контейнера требует `CAP_NET_RAW` (`SO_BINDTODEVICE`) — контейнер запускается
`privileged` (или `cap_add: NET_RAW`).

**API:**

```bash
# состояние: enabled/dry_run/current/счётчики/cooldown/probe
curl http://192.168.0.99:3001/api/vpn/failover

# включить/выключить и dry-run в рантайме
curl -X POST -H 'Content-Type: application/json' -d '{"enabled":true,"dry_run":true}' \
     http://192.168.0.99:3001/api/vpn/failover

# одна проверка прямо сейчас
curl -X POST http://192.168.0.99:3001/api/vpn/failover/check
```

В UI: вкладка 🔐 WireGuard → карточка «Auto-failover» (состояние, счётчики, cooldown,
проба, toggle, dry-run, «Проверить сейчас»).

**AmneziaWG runtime.** Бинарники aarch64 (`amneziawg-go`, `awg`, `awg-quick`) лежат на
хосте в `/opt/amneziawg` и монтируются в контейнер read-only:
`/opt/amneziawg:/opt/amneziawg:ro`. Конфиг резерва — `/etc/wireguard/awg1.conf`
(шаблон без секретов: `awg1.conf.example`), обязателен `Table = off` — маршрутами
управляет шлюз.

## Статические маршруты (без DNS)

Часть сервисов ходит на зашитые в клиент IP (Telegram: DC-адреса), DNS-запроса на
них нет — точечный маршрут сам не появится. Такие подсети лежат в `static-routes.json`
(`STATIC_ROUTES_FILE`) и применяются при старте и ресинке:

```json
{"nets": ["91.108.4.0/22", "149.154.160.0/20"]}
```

Правятся из веб-интерфейса (вкладка «Маршруты») или через `/api/static-routes/add`
и `/api/static-routes/remove`. Подсети, пересекающиеся с `LAN_NET`, отклоняются.

## LAN-шлюз (Pi как роутер для домашней сети)

Docker держит `FORWARD policy DROP`, поэтому клиенты, у которых шлюз = `192.168.0.99`,
без явных accept-правил остаются без интернета. Шлюз создаёт цепочку `lan_forward`
и NAT для трафика LAN → LAN-интерфейс:

| env | по умолчанию | смысл |
|---|---|---|
| `LAN_FORWARD_ENABLED` | `1` | включить правила LAN-forward |
| `LAN_IFACE` | `eth0` | LAN-интерфейс |
| `LAN_NET` | `192.168.0.0/24` | домашняя подсеть |

## MSS clamp (PMTU black hole)

tun `vpn0` имеет MTU 1420, а клиенты LAN считают MSS от своего MTU 1500 (1460 байт) —
такие сегменты не влезают в туннель: соединение открывается, но крупные ответы и
загрузки «подвисают». Шлюз клампит MSS на SYN, идущих в туннель (`MSS_CLAMP`,
по умолчанию 1360; `0` — выключить).
