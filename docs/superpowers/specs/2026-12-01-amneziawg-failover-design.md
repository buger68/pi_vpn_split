# AmneziaWG backup + auto-failover для pi_vpn_split — дизайн

Дата: 2026-12-01
Статус: на утверждении

## Intent / why

Pi VPN (VLESS/REALITY через `vpn0`) периодически попадает в DPI-окна: ClientHello до VPS
не проходит, туннель «висит», YouTube и управляемые домены недоступны. Нужен автоматический
резерв на AmneziaWG (UDP, обходит TCP-DPI), чтобы шлюз сам переключался и возвращался.
Основной VLESS и выданные клиентские конфиги **не трогаем**.

## Goals

- AmneziaWG как **рабочий** резерв: клиент `pi-awg` на VPS (`awg-46915`) → `awg1.conf` на Pi.
- Auto-failover: health-check текущего upstream, primary→secondary при N подряд неудачах,
  возврат при M успехах, с cooldown (анти-флаппинг).
- Ручное переключение (UI/API) продолжает работать.
- VLESS inbound 1 (UUID/pbk/sid/SNI/port) и выданные конфиги не меняются.
- Привести репозиторий в порядок, закоммитить и запушить.

## Non-goals

- Не меняем клиентские VLESS-ссылки и не удаляем VLESS.
- HydraRoute — только дизайн-заметка, без реализации сейчас.

## Anti-goals

- Флаппинг primary↔secondary.
- Переключение при недоступном резерве.
- Переключение из-за единичного сбоя.
- Полный туннель (full-tunnel правила `awg-quick`) — обязателен `Table = off` + cleanup.

## Факты текущего состояния

- WIP в репо = переключение upstream (`wg0`/`awg1`/`vpn0`) через UI и `/api/vpn/switch`, не закоммичен.
- Баги: `docker-compose.yml` дважды объявляет `adguard-home`; `upstream-extra.json` указывает на
  `13.143.175.34` (VPS Keenetic), а не на Pi-сервер `177.3.221.161`; `vpn0/` и `.bak` не закоммичены.
- На Pi (aarch64) **нет** `amneziawg-go`/`awg`/`awg-quick`; в образе контейнера тоже. `awg1.conf`
  смотрит на мёртвый `64.188.66.2`.
- VPS `177.3.221.161`: inbound `awg-46915` (UDP 46915, 5 клиентов), x-ui 3.10.2, API-токен
  `/root/.xui-api-token`. VLESS inbound 1 не трогаем.
- GitHub push доступен (`origin` = `github.com/buger68/pi_vpn_split`, `main`, ahead 3).

## Подходы к failover

1. **In-gateway thread (`failover.py`)** — рекомендую: прямой доступ к `route_manager` и
   `switch_upstream`, без HTTP-аутентификации, единое состояние.
2. systemd timer + HTTP `/api/vpn/switch` — проще, но внешняя зависимость и дублирование состояния.
3. Xray observatory/balancer — только между VLESS-эндпоинтами, в `awg` не умеет. Не подходит.

Выбран: **(1)**.

## Дизайн failover

`failover.py`: `FailoverController` (daemon thread). Env:

| env | default | смысл |
|---|---|---|
| `FAILOVER_ENABLED` | `1` | включён/выключен (kill-switch) |
| `FAILOVER_PRIMARY` | `vpn0` | основной upstream |
| `FAILOVER_SECONDARY` | `awg1` | резерв |
| `FAILOVER_INTERVAL` | `30` | период проверки, с |
| `FAILOVER_FAIL_THRESHOLD` | `3` | подряд неудач для переключения |
| `FAILOVER_OK_THRESHOLD` | `3` | подряд успехов для возврата |
| `FAILOVER_COOLDOWN` | `300` | пауза после переключения, с |
| `FAILOVER_PROBE_IP` / `_PORT` | `1.1.1.1` / `443` | цель проверки |
| `FAILOVER_PROBE_TIMEOUT` | `5` | таймаут, с |
| `FAILOVER_PROBE_TLS` | `1` | TLS-handshake (0 — только TCP-connect) |
| `FAILOVER_PROBE_MODE` | `bind` | `bind` (SO_BINDTODEVICE) или `route` (временный /32) |
| `FAILOVER_STARTUP_GRACE` | `60` | не проверять первые N секунд после старта |
| `FAILOVER_DRY_RUN` | `0` | только логировать, не переключать |

- **Probe:** TLS-handshake внутри сокета, привязанного к интерфейсу (`SO_BINDTODEVICE=<iface>`),
  до `FAILOVER_PROBE_IP:PORT` (SNI = IP, сертификат не проверяется), таймаут `FAILOVER_PROBE_TIMEOUT`.
  Проверяются реальные данные через туннель, а не «интерфейс up»: TCP-connect через tun `vpn0`
  локально терминируется Xray (~0.1 мс). `FAILOVER_PROBE_TLS=0` — только TCP-connect (fallback).
  Режим `FAILOVER_PROBE_MODE=route` (существующий /32-маршрут к probe-IP сохраняется) — опционален.
  Требуется `CAP_NET_RAW` (SO_BINDTODEVICE), а не `CAP_NET_ADMIN`.
- **Логика:** на primary считать неудачи; `≥FAIL` → проверить secondary (поднять/`start` + probe);
  healthy и cooldown прошёл → switch. На secondary считать успехи; `≥OK` → switch назад при
  здоровом primary. Если secondary мёртв — проверять primary и вернуться после `≥OK` подряд
  успешных проб (с учётом cooldown). Оба unhealthy — ничего не делать, логировать.
  Cooldown после каждого переключения.
- Использовать существующий `switch_upstream` (перенос маршрутов/таблицы 100/nft, persist `upstream.json`).
- **API/UI:** `GET/POST /api/vpn/failover` (state/enabled/dry_run), индикатор + toggle во вкладке WireGuard.
- Kill-switch: `FAILOVER_ENABLED=0`.

## AWG runtime на Pi (prerequisite)

- Доставить aarch64 `amneziawg-go`, `awg`, `awg-quick` (сборка из исходников на Pi или извлечение из
  multi-arch `vnxme/amneziawg-go`; `amneziawg-tools` — сборка/арм64-пакет).
- Смонтировать бинарники в контейнер (docker-compose `volumes`, read-only).
- `awg1.conf` = новый клиент `pi-awg` (VPS `awg-46915`), `Table = off`, `AllowedIPs = 0.0.0.0/0`;
  старый `64.188.66.2` сохранить в `.bak`.

## VPS

- Добавить клиента `pi-awg` (`10.8.1.7/32`) в inbound `awg-46915` через 3x-ui API (токен),
  с бэкапом `x-ui.db`. VLESS inbound 1 не трогать.

## Репо-гигиена + коммит

- Убрать дубль `adguard-home`; поправить `upstream-extra.json` (`177.3.221.161` / `cdn.jsdelivr.net`);
  добавить `vpn0/` (секрет `pi-vless.txt` исключён `.gitignore` — проверено); игнорировать `*.bak-*`;
  обновить README; отдельный commit + push `origin main`.

## Тесты

- Unit `tests/test_failover.py`: пороги, cooldown, secondary-down, switch-back, dry-run
  (мок probe/switch).
- Integration (вручную на Pi): `FAILOVER_DRY_RUN`, затем реальное `vpn0→awg1→vpn0` с проверкой
  egress/YouTube; убедиться, что полный туннель не включается и управляемые IP не теряются.

## HydraRoute (design-only, отдельная заметка)

- Источник маршрутов: списки HydraRoute на Keenetic (`/opt/etc/HydraRoute/domain.conf`, ipset)
  → импорт в gateway как статические домены/CIDR (закрывает «по IP без DNS», как Telegram).
- Варианты транспорта: rsync/scp файла, HTTP с `hrweb`, периодический pull. Отдельный документ,
  без реализации сейчас.
