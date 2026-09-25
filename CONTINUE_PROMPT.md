# CONTINUE_PROMPT — pi_vpn_split (DNS-based VPN split tunnelling)

## Текущая задача: ✅ ВЫПОЛНЕНА (25.09.2026) — «весь трафик ушёл в VPN» после замены AWG-конфига

### Симптом и причина
Пользователь залил новый конфиг AmneziaWG через UI (`POST /api/wg/config`, 19:34) и перезапустил туннель
(`POST /api/wg/restart`, 19:35). Новый конфиг содержал `AllowedIPs = 0.0.0.0/0, ::/0` и **не содержал `Table = off`**,
поэтому `awg-quick` поставил правила полного туннеля: v4 `3998/3999` + таблица `51820 default dev awg1`,
v6 `32764/32765` + таблица 51820. Всё, что делал `disable_full_tunnel()`, выполнялось только при старте приложения,
а `/api/wg/restart` и `/api/vpn/restart` очистку не вызывали → весь трафик Pi (и контейнеров) ушёл в туннель
(exit-IP `64.188.66.2`), а внешние сервисы Pi перестали отвечать (обратный маршрут тоже уходил в VPN).

### Что сделано (файлы в этом репозитории = то, что развёрнуто на Pi)
| Файл | Правка |
|---|---|
| `wg_manager.py` | `ensure_table_off()` + `_has_key()` — при `save_config()` (UI `POST /api/wg/config`) в конфиг автоматически дописывается `Table = off`, если его нет |
| `route_manager.py` | `disable_full_tunnel()` чистит **оба** семейства (`_cleanup_full_tunnel_family('-4'/'-6')`): правила `51820`/`suppress_prefixlength` + flush таблицы 51820; новый `resync_active_routes()` — пересборка `active_ips` по факту (после пересоздания интерфейса ядро удаляет маршруты, а память процесса считала их «добавленными», из-за чего `sync_routes()` ничего не возвращал) |
| `web_ui.py` | `_restore_split_state(reason)` + `_restore_routes_background()`; вызывается после успешных `start`/`restart` в `/api/wg/start`, `/api/wg/restart`, `/api/vpn/<start|restart>` — снимает full-tunnel, возвращает `setup_policy_routing()` (таблица 100) и per-IP маршруты + ре-резолвинг |
| `main.py` | `rm.disable_full_tunnel()` перед `switch_interface()` в `/api/vpn/switch` (если туннель поднимался с нуля) |
| `entrypoint.sh` | чистка ещё и IPv6-правил (`32764/32765`) + `ip -6 route flush table 51820` |
| `/etc/wireguard/awg1.conf` (Pi) | добавлен `Table = off`; бэкап `awg1.conf.bak-20260925-195032` |

### Деплой (выполнен)
1. Файлы: rsync с дев-машины (`rsync -e ssh ... raspberry-pi:/home/buger68/dns-vpn/`) — **впервые настроен
   ключевой доступ**: в `~/.ssh/authorized_keys` на Pi добавлен ключ `~/.ssh/id_ed25519.pub` дев-машины
   (`m.kozachenko@bft.ru`), SSH-алиас `raspberry-pi` из `~/.ssh/config`.
2. Бэкап кода на Pi: `/home/buger68/dns-vpn.backup-splitguard-20260925-195428/`
3. Образ: `docker tag dns-vpn-gateway:awg dns-vpn-gateway:pre-splitguard-20260925` → `docker cp` 5 файлов в `/app` →
   `docker commit dns-vpn-gateway dns-vpn-gateway:awg` (текущий образ `b76246662686`) → `docker restart`
4. Проверено живьём: `POST /api/vpn/restart`, `POST /api/wg/restart`, `POST /api/vpn/start` — full-tunnel правила
   не появляются, таблица 100 = `default dev awg1`, 1955 маршрутов, `ip route get 8.8.8.8` → eth0,
   управляемый IP → awg1, exit-IP Pi `178.69.26.235`, exit через awg1 `64.188.66.2`, handshake/transfer живые,
   `dia2.vezdenet.ru` → 200 с внешних узлов (inbound работает)

### Актуальные факты (обновлено 25.09.2026)
- Upstream: `awg1` → **новый** AmneziaWG-сервер `64.188.66.2:46914`, адрес `10.8.1.7/32` (старый `31.77.132.132:51930` больше не используется)
- `wg0` по-прежнему нерабочий (нет модуля ядра), `awg1` поднимается userspace `amneziawg-go` внутри контейнера
- Репозиторий: `/home/buger68/pythelm/pi_vpn_split/` (origin github.com/buger68/pi_vpn_split), на Pi — `/home/buger68/dns-vpn/`
- UI/API: `http://192.168.0.99:3001`, DNS-гейтвей :5354 (upstream AdGuard :53)

### Следующий шаг (по желанию)
1. Перенести те же правки в родственный проект `../dns_vpn_gateway` (там `disable_full_tunnel()` лежит в `wg_manager.py`
   и IPv6/`ensure_table_off`/`resync` пока нет) — сейчас зафиксировано только заметкой в его `CONTINUE_PROMPT.md`.
2. Вариант A из анализа маршрутов (`ipset`-only + mangle OUTPUT, ~1955 маршрутов → ~5).
3. Оживить классический WireGuard (`wireguard-go` в образ или модуль ядра).
4. `git commit` локальных правок сделан, `git push` — за пользователем.


Раньше код был жёстко привязан к `wg0` + `wg-quick`. Теперь upstream выбирается и переключается **на ходу**
без перезапуска контейнера. Практический смысл: на Pi классический WireGuard не работает
(ядро без модуля wireguard → интерфейс `wg0` — «фантом», `wg show wg0` = `Protocol not supported`),
а AmneziaWG (`awg1`) поднимается в userspace (`amneziawg-go`) и работает: exit-IP `31.77.132.132`.

### Что сделано
- `config.py`: `VPN_UPSTREAMS` (список разрешённых интерфейсов), `VPN_TYPE` (auto/wg/awg), `IFACE_DIR`, `UPSTREAM_STATE_FILE`.
- `wg_manager.py`: работает и с `wg`/`wg-quick`, и с `awg`/`awg-quick` (+ фоллбэк на userspace `amneziawg-go`);
  `detect_tool()` — по имени интерфейса и по AWG-параметрам в конфиге (Jc/S1..S4/H1..H4/I1/ContentPaddingAddition);
  `available_upstreams()` — данные для UI (интерфейс, тип, поднят, endpoint, latest handshake).
- `route_manager.py`: интерфейс стал параметром (`RouteManager(interface=…)`), добавлены `setup_nft()` и
  `switch_interface(new)` — переносит **все точечные маршруты + default таблицы 100 + правила NAT/FORWARD**.
  Проверено: 1693 маршрута мигрируют за секунды, ошибок 0, split не ломается (8.8.8.8 по-прежнему через eth0).
- `main.py`: читает выбор из `UPSTREAM_STATE_FILE` (`/app/upstream.json`, монтируется с хоста), функция `switch_upstream()`
  (поднимает туннель, если он лежит), сохраняет выбор, обновляет ссылки для UI.
- `web_ui.py` (патчится `apply_upstream_ui.py`): `GET /api/vpn/upstreams`, `POST /api/vpn/switch {"interface":"awg1"}`,
  `POST /api/vpn/{start|stop|restart}`, `/api/status` отдаёт текущий upstream и тип.
- `templates/index.html`: вкладка 🔐 WireGuard → блок «🔀 Upstream туннеля» (таблица + кнопки «Переключить»).
- `entrypoint.sh`: поднимает сохранённый/выбранный интерфейс нужным инструментом (`awg-quick` при AWG-параметрах в конфиге),
  чистит full-tunnel правила (3998/3999/4998/4999 → таблица 51820) для любого имени интерфейса.
- `apply_upstream_ui.py`: идемпотентный патч `web_ui.py` + `templates/index.html` (применён в репозитории и на Pi).
- Compose на Pi: образ `dns-vpn-gateway:awg`, env `VPN_UPSTREAMS=wg0,awg1`, `VPN_TYPE=auto`,
  `UPSTREAM_STATE_FILE=/app/upstream.json`, монтирование `/etc/wireguard` и бинарников `/usr/local/bin/{awg,awg-quick,amneziawg-go}`.

### Как переключать
```bash
# UI: http://192.168.0.99:3001 → вкладка 🔐 WireGuard → блок 🔀 Upstream → «Переключить»
curl -X POST -H 'Content-Type: application/json' -d '{"interface":"awg1"}' http://192.168.0.99:3001/api/vpn/switch
ip route show table 100          # default dev awg1 scope link
ip route get 172.217.118.4       # dev awg1 (управляемый IP)
ip route get 8.8.8.8             # via 192.168.0.1 dev eth0 (обычный трафик — не тронут)
sudo awg show awg1 | tail -3     # latest handshake / transfer
```

### Ключевые пути и факты
- Репозиторий (источник правды): `/home/buger68/pythelm/pi_vpn_split/`
- Развёрнуто на Pi: `/home/buger68/dns-vpn/` (контейнеры `dns-vpn-gateway` + `adguard-home`, оба host-network)
- Образы на Pi: `dns-vpn-gateway:awg` (с поддержкой AWG) и `dns-vpn-gateway:fix` (старый, для откатa)
- Бэкап кода до изменений на Pi: `/home/buger68/dns-vpn.backup-20260923-1810/`
- Upstream'ы: `awg1` → VPS `31.77.132.132:51930` (клиент `pi-gw`, конф в `vps-awg-server/clients-local/pi-gw.conf`,
  в `/etc/wireguard/awg1.conf` на Pi стоит `Table = off` — маршрутизацией рулит сам шлюз); `wg0` → `77.110.107.208:63320` (не работает)
- Порт DNS-гейтвея: **5354** (5353 занят avahi/HA), upstream AdGuard → 127.0.0.1:5354; UI гейтвея :3001, AdGuard :80
- `docker build` на Pi не работает (SSL в apt) → образы обновляются `docker cp` файлов в контейнер + `docker commit`

### Следующие возможные шаги
1. Оживить классический WireGuard (поставить `wireguard-go` в образ или модуль ядра) и перенастроить `wg0` на рабочий VPS —
   тогда WG↔AWG переключение станет реальной альтернативой, а не «вторым гнездом».
2. Вариант A из анализа маршрутов (`ipset`-only + mangle OUTPUT, 1603 маршрута → ~5) — детали ниже в `PLAN.md`.
3. Захват DNS-трафика (вместо правки DNS на клиентах): перенаправить 53-й порт LAN-клиентов на шлюз, чтобы домены
   попадали в ipset без ручной настройки DNS на каждом устройстве.
