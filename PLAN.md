# PLAN — pi_vpn_split: upstream WireGuard ↔ AmneziaWG + сокращение маршрутов

## Задача 9 (18.12.2026): 🔄 upstream → vpn0 + деплой auto-failover на Pi

**Симптом:** YouTube/Telegram видео лагает. Диагноз: UDP-путь до VPS (`awg1`, 46915) теряет 60–95% пакетов
(даже 40Б; TCP до VPS 8.2 МБ/с, VLESS vpn0 6 МБ/с, DNS UDP к 8.8.8.8 без потерь) → awg1 нетранспортабелен.
Похоже на DPI/шейпер провайдера на UDP-поток AmneziaWG.
**Решение:** переключить upstream на `vpn0` (сделано 18.12 16:56), затем задеплоить auto-failover
(код в репо с 01.12, 80 тестов OK, деплой был отложен).

- [x] Ш1. Переключить upstream `awg1 → vpn0` (`POST /api/vpn/switch`), проверить: маршруты 1426→vpn0,
      nft masquerade/maxseg на vpn0, exit IP, YouTube 204, tgproxy egress.
- [x] Ш2. Бэкап prod `/home/buger68/dns_vpn_gateway` → `/home/buger68/dns_vpn_gateway.bak-20261218.tar.gz`.
- [x] Ш3. Синк репо→prod: `config.py, main.py, web_ui.py, route_manager.py, wg_manager.py, failover.py,
      docker-compose.yml, entrypoint.sh, templates/index.html` (не тронуты `upstream.json`, `data/`, adguard).
      Доп. фикс: volume `/run/amneziawg:/run/amneziawg` (без него `awg show awg1` в контейнере → `Protocol not supported`).
- [x] Ш4. Сборка/деплой: полный `docker compose build` тянул `python:3-slim` с Docker Hub ~3 КБ/с (убит),
      собран инкрементально `Dockerfile.incr` (FROM прежнего образа + COPY кода) за ~10 с; `up -d --no-deps`.
      `/api/vpn/failover` → enabled=true, primary=vpn0, secondary=awg1, probe 1.1.1.1:443 TLS/bind.
- [x] Ш5. Живой тест: `SIGSTOP` xray-vless-tun → 3 неудачных пробы → авто-переключение vpn0→awg1
      (FYI первый заход упал: `awg show awg1` в контейнере не видел сокет → добавлен volume, пересоздан).
      `SIGCONT` → после cooldown автопереключение awg1→vpn0. Затем DPI-окно на vpn0 повторилось и
      failover снова ушёл на awg1 (17:32). Наблюдение: в cooldown (300 с) при мёртвом текущем не
      переключается — до 5 мин деградации (кандидат на тюнинг).
- [x] Ш6. Обновить `PLAN.md`/`CONTINUE_PROMPT.md` (репо + prod `CONTINUE_PROMPT.md`).

## Задача 8 (01.12.2026): 🔄 AmneziaWG как резерв + auto-failover + привести репо в порядок

**Цель:** VLESS (`vpn0`) остаётся основным, AmneziaWG (`awg1`) — рабочий резерв с авто-переключением
при DPI-окнах; выданные VLESS-конфиги и inbound 1 не меняются.
Дизайн: `docs/superpowers/specs/2026-12-01-amneziawg-failover-design.md`.

- [x] Ф1. Репо-гигиена: реконсиляция prod→repo (static/LAN/MSS, `vpn_manager`), `resync`+`/api/vpn/resync`,
      добавлены `vpn0/`, `tools/`, `static-routes.json`, `upstream.json`; дубль `adguard-home` устранён; игнор `*.bak-*`.
- [x] Ф2. AWG runtime: собраны aarch64 `amneziawg-go v3.1` / `awg` / `awg-quick` → `/opt/amneziawg`;
      клиент `pi-awg` (`10.8.1.7/32`) добавлен в VPS `awg-46915`; `awg1.conf` (`Table = off`,
      Endpoint `177.3.221.161:46915`) на Pi (старый в `.bak`). Проверено: switch `vpn0→awg1` → handshake,
      YouTube `204×3`, full-tunnel нет; возврат на `vpn0` → `204×3`. (Персистентность в контейнере —
      volume `/opt/amneziawg` — вносится в compose в рамках Ф3/деплоя.)
- [x] Ф3. Auto-failover: `failover.py` (probe = TLS через `SO_BINDTODEVICE`) + `/api/vpn/failover`
      + UI + тесты. Реализовано, **80 тестов OK**, ревью пройдено (P1 fallback с мёртвого secondary исправлен).
- [~] Ф4. Проверка: проба валидирована на Pi (`vpn0` up→True, `awg1` down→False), ручной
      `vpn0→awg1→vpn0` — YouTube 204. **Деплой на прод отложен по решению пользователя** (01.12):
      auto-цикл на проде не запускался, прод работает на старом коде.
- [x] Ф5. Коммит + push `origin main` — `1a3f190` (репо реконсилирован + failover + awg + docs).
- [x] Ф6 (design-only). Заметка HydraRoute как источник маршрутов — `docs/superpowers/specs/2026-12-01-hydraroute-route-source-design.md`.

**Гарантии:** VLESS inbound 1 и конфиги не трогаем; всё аддитивно; при деплое сначала dry-run.

## Задача 7 (25.11.2026): ✅ ВЫПОЛНЕНО — «VPN на малинке не работает» = сломанный DoH (dnspython 2.9 без `[doh]`)

**Симптом (со слов):** «что-то VPN на малинке не работает».
**Проверено:** туннель жив — `xray-vless-tun` active (3+ недели uptime), `vpn0` up `10.99.0.1/30`,
exit через `vpn0` 13 МБ/с (== скорость напрямую), ~900 маршрутов, управляемые домены 200
(youtube/chatgpt/tiktok/telegram/whatsapp/flibusta/filmix).

- [x] Шаг 1: Собрать состояние — сервис/интерфейс/маршруты/API шлюза (`/api/vpn/upstreams`, `/api/status`)
- [x] Шаг 2: Найти дефект в логах: 10 000+ `[DNS] DoH ошибка, fallback к UDP: DNS-over-HTTP3 is not available.`
- [x] Шаг 3: Доказать причину: dnspython 2.9.2 требует extra `doh` (`httpx2`, `httpcore2`, `h2`), в
      `requirements.txt` было `dnspython>=2.4.0` → `dns.query.https()` падает, DNS уходит в UDP, провайдер
      подменяет ответы (`deb.debian.org` → `178.67.251.199`, `SSL certificate verify failed`)
- [x] Шаг 4: На малинке (`/home/buger68/dns_vpn_gateway`) → `dnspython[doh]>=2.4.0` (бэкап `requirements.txt.bak-20261125`)
- [x] Шаг 5: Починить сборку: apt в `Dockerfile` переведён на https (порт 80 к deb.debian.org режется провайдером);
      `docker compose build` проходит
- [x] Шаг 6: Пересоздать контейнер, проверить: DoH-ошибок 0, `dig @192.168.0.99` чистый, домены 200 через `vpn0`
- [x] Шаг 7: Обновить `PLAN.md`/`CONTINUE_PROMPT.md` (репо + каталог деплоя на Pi)

**Итог:** DNS снова через DoH (Quad9, HTTPS), подмена ответов провайдером больше не влияет на маршрутизацию.
**Осталось (по желанию пользователя):** добавить в управляемые домены `instagram.com`, `discord.com`,
`rutracker.org` — они не входят в 71 домен и потому идут напрямую (и не открываются).

## Задача 6 (23.10.2026): ✅ ВЫПОЛНЕНО — «VPN сломался»: РКН режет REALITY ClientHello с `fp=chrome` на :443

**Симптом:** весь туннель 000 (`youtube`, `telegram`, exit IP), при этом `xray-vless-tun` active, `vpn0` up, маршруты на месте.
Сервер исправен (self-тест с самого сервера → 200; `stream_settings` в БД = бэкап 22.10).

- [x] Шаг 1: Локализовать сторону — tcpdump на сервере (`host 78.37.59.3 and port 443`): доходит только первый
      сегмент ClientHello (`1:1401` из 1790 б), второй (`1401:1791`) теряется → сервер ждёт и молчит
- [x] Шаг 2: Исключить сервер — временный инстанс xray на :8443 с теми же priv/shortIds/клиентом → 200;
      тот же инстанс на :443 → 000 (значит дело не в x-ui и не в ключах)
- [x] Шаг 3: Матрица отпечатков на :443: `chrome` 000, `randomized` 000, `firefox` 200×3 (26.5 МБ/с), `safari` 200×3 (28.5 МБ/с)
- [x] Шаг 4: На Pi заменить `fingerprint` `chrome` → `firefox` в `vless-tun.json` и `upstreams/{berlin,vps1}.json`
      (бэкапы `*.bak.fp<ts>`), рестарт `xray-vless-tun`
- [x] Шаг 5: Проверка: exit IP `177.3.221.161`, youtube 200 за 0.54 с, telegram 302, `vpn0` → 16.9 МБ/с, маршрутов 2599
- [x] Шаг 6: Убрать тестовые юниты на сервере (`t443`, `t8443`, `t8443b`), вернуть `x-ui` (active, :443 LISTEN)
- [x] Шаг 7: Обновить `CONTINUE_PROMPT.md`

**Осталось пользователю:** в клиентах (телефон, Happ/v2rayNG) поставить отпечаток **firefox** (`fp=firefox`).

## Задача 4 (03.10.2026): ✅ ВЫПОЛНЕНО — Telegram на малинке без прокси (split по IP, а не по домену)

**Симптом:** «хочу, чтобы тг работал через малинку без прокси» — Telegram через туннель не открывался,
хотя домены в списке есть.

**Причина (доказана):** шлюз наполняет ipset `vpn_domains` **из DNS-ответов**, а приложения Telegram
подключаются к своим DC по «зашитому» IP **без DNS-запроса** → в набор не попадают → идут напрямую
в домашний провайдер, а он DC Telegram режет (напрямую `149.154.167.51:443` — FAIL; через `vpn0` — OK).
До фикса: `ipset test vpn_domains 149.154.167.51` → **NOT in set** (то же для `91.108.56.130`,
`91.108.4.1`, `95.161.76.100`) — список доменов тут бессилен.

- [x] Шаг 1: Собрать официальные CIDR Telegram по ASN (AS62041, AS59930, AS44907, AS62014, AS211157)
      через RIPEstat BGP, агрегировать → 8 префиксов (`vpn0/static-cidrs.txt`)
- [x] Шаг 2: `vpn0/install-static-split.sh`: ipset `vpn_static` + MARK 0x1 в mangle
      PREROUTING/FORWARD/OUTPUT → `fwmark 0x1 lookup 100` → `default dev vpn0`;
      systemd-unit `vpn-static-split.service` (enabled) + команды `install|apply|status|off`
- [x] Шаг 3: Развернуть на малинке (`/etc/vpn-static-cidrs.txt`, `/usr/local/sbin/vpn-static-split.sh`, unit):
      8 подсетей в наборе, по одному правилу в каждой из трёх цепочек
- [x] Шаг 4: A/B-проверка TCP/443 до DC Telegram **с малинки** (метка вкл → выкл → вкл) — см. «Итог»
- [x] Шаг 5: Устойчивость: `systemctl stop` (ExecStop=off) + `ipset destroy vpn_static` + `systemctl start`
      → набор (8) и правила восстанавливаются из `/etc/vpn-static-cidrs.txt`
- [x] Шаг 6: Проверить, что шлюз не конфликтует: `cleanup_policy_routing()` удаляет mangle-правила
      **только по имени `vpn_domains`**; NAT/FORWARD для `vpn0` шлюз ставит сам (`setup_nft`)
- [x] Шаг 7: Обновить `README.md`/`CONTINUE_PROMPT.md` + копии файлов на малинке (`/home/buger68/dns-vpn/vpn0/`)

### Итог (03.10.2026)
A/B с малинки (`sudo bash /home/buger68/dns-vpn/vpn0/tgtest.sh`; каждый замер — новое TCP-соединение,
source-порт случайный, поэтому conntrack не мешает):

| Метка `vpn_static` | 149.154.167.51 | 91.108.56.130 | 91.108.4.1 | 95.161.76.100 | 1.1.1.1 (контроль) |
|---|---|---|---|---|---|
| вкл | OK | OK | OK | OK | OK |
| выкл | FAIL | FAIL | FAIL | FAIL | OK |
| вкл снова | OK | OK | OK | OK | OK |

Счётчики `mangle FORWARD/PREROUTING` растут (246 → 430 пакетов за 10 с) — клиентский трафик к DC
Telegram идёт через малинку и метится, т.е. путь клиента тоже рабочий.
UDP (MTProto 443/80) закрыт тем же правилом: метка ставится по **dst**, протокол не важен.

## Задача 3 (25.09.2026): 🔴 В РАБОТЕ — весь трафик малинки ушёл в VPN после замены AWG-конфига

**Симптом (подтверждён):** `curl ifconfig.me` на Pi = `64.188.66.2` (exit нового AmneziaWG-сервера) — весь трафик Pi в туннеле.
**Причина:** новый `/etc/wireguard/awg1.conf` (залит 25.09 19:34 через `POST /api/wg/config`) содержит
`AllowedIPs = 0.0.0.0/0, ::/0` и **не содержит `Table = off`**. Рестарт туннеля через UI (`POST /api/wg/restart`, 19:35)
поднял `awg-quick`, который добавил full-tunnel правила: v4 `3998/3999` + таблица 51820 `default dev awg1`,
v6 `32764/32765` + таблица 51820 `default dev awg1`.
`disable_full_tunnel()` вызывается **только один раз при старте приложения** (`main.py`) — хендлеры
`/api/wg/restart`, `/api/pvn/restart`, `/api/vpn/start` очистку не делают (и IPv6 не чистят вообще).

- [x] Шаг 1: Диагностика на Pi (`ip rule`, таблица 51820, exit-IP, IP-адрес awg1, логи UI) — подтверждено
- [x] Шаг 2: Бэкап `awg1.conf` + добавить `Table = off` (маршрутизацией рулит сам шлюз, как требует NOTES)
- [x] Шаг 3: Перезапустить awg1 (awg-quick down/up) и убедиться, что full-tunnel правила больше не появляются
- [x] Шаг 4: `docker restart dns-vpn-gateway` → шлюз восстанавливает таблицу 100, NAT/FORWARD и ~1700 per-IP маршрутов
- [x] Шаг 5: Проверки split: `ip route get 8.8.8.8` → eth0, управляемый IP → awg1, exit-IP Pi = 178.69.26.235,
      exit через awg1 = 64.188.66.2, handshake/transfer растут
- [x] Шаг 6: Правка кода: `disable_full_tunnel()` + IPv6; вызов очистки + `setup_policy_routing()` +
      ре-резолвинг после `start/restart/switch`; `ensure_table_off()` при сохранении конфига;
      `resync_active_routes()` (после пересоздания интерфейса маршруты в ядре исчезают, а в памяти остаются)
- [x] Шаг 7: Деплой правки в контейнер (`docker cp` + `docker commit` + `restart`) и проверка рестартом через API
- [x] Шаг 8: Обновить `CONTINUE_PROMPT.md` и `NOTES-upstream-awg.md` (в т.ч. на Pi)

### Итог (25.09.2026)
- Причина: новый конфиг AmneziaWG (`AllowedIPs = 0.0.0.0/0, ::/0`, без `Table = off`) + `POST /api/wg/restart` →
  `awg-quick` поставил full-tunnel правила (`3998/3999`, `32764/32765`, таблица 51820) → весь трафик Pi в VPN.
- Исправлено в 3 местах, чтобы не повторилось:
  1. `/etc/wireguard/awg1.conf` → `Table = off` (бэкап `awg1.conf.bak-20260925-195032`);
  2. `wg_manager.ensure_table_off()` — при сохранении конфига через UI (`POST /api/wg/config`) `Table = off`
     дописывается автоматически (проверено: конфиг без `Table` → в файле появился `Table = off`);
  3. `web_ui._restore_split_state()` вызывается после `start`/`restart` (и `/api/vpn/*`, и `/api/wg/*`):
     убирает full-tunnel (v4+v6), возвращает policy routing и per-IP маршруты; `main.py` чистит full-tunnel
     и при переключении upstream (`/api/vpn/switch`).
- Проверено: `POST /api/vpn/restart`, `POST /api/wg/restart`, `POST /api/vpn/start` — правила не возвращаются,
  таблица 100 = `default dev awg1`, 1955 маршрутов, exit-IP Pi = 178.69.26.235, управляемые IP → awg1,
  туннель жив (handshake + transfer), внешние сервисы Pi отвечают (dia2.vezdenet.ru → 200 с внешних узлов).


---

## Задача 1 (23.09.2026): ✅ ВЫПОЛНЕНО — выбор upstream между WireGuard и AmneziaWG

- [x] Шаг 1: `config.py` — `VPN_UPSTREAMS`, `VPN_TYPE`, `IFACE_DIR`, `UPSTREAM_STATE_FILE`
- [x] Шаг 2: `wg_manager.py` — поддержка `awg`/`awg-quick`/`amneziawg-go` + `detect_tool()` + `available_upstreams()`
- [x] Шаг 3: `route_manager.py` — интерфейс как параметр, `switch_interface()`, `setup_nft()`
- [x] Шаг 4: `main.py` — сохранение выбора (`upstream.json`) + `switch_upstream()` для UI
- [x] Шаг 5: `web_ui.py` + `templates/index.html` — API `/api/vpn/upstreams`, `/api/vpn/switch`, блок «🔀 Upstream»
      (патч `apply_upstream_ui.py`, идемпотентный)
- [x] Шаг 6: `entrypoint.sh` — подъём выбранного туннеля нужным инструментом
- [x] Шаг 7: AWG-клиент `pi-gw` на VPS `31.77.132.132` → `/etc/wireguard/awg1.conf` на Pi (`Table = off`)
- [x] Шаг 8: Деплой на Pi (образ `dns-vpn-gateway:awg` через `docker cp`+`commit`, compose с AWG-бинарниками и `upstream.json`)
- [x] Шаг 9: Проверка: 1693 маршрута мигрируют wg0↔awg1 (0 ошибок), `ip route get` управляемого IP → awg1,
      8.8.8.8 → eth0, реальный трафик ушёл через AWG (transfer вырос, HTTP 301), handshake живой
- Итог: активный upstream = `awg1` (AmneziaWG → 31.77.132.132). Детали и пути — в `CONTINUE_PROMPT.md`.

---


# PLAN — pi_vpn_split: сокращение маршрутов (DNS-VPN split tunneling)

## Статус: 🟡 АНАЛИЗ ГОТОВ, ЖДЁМ ВЫБОРА ВАРИАНТА (ничего не изменено)

## Задача (со слов пользователя)
Исходно: «Сократить маршруты в DNS / в нашем AdGuard, чтобы из дома были покороче маршруты».

⚠️ **Уточнение от пользователя:** «задача чтобы дома они работали локально без впс» — то есть цель не в размере таблицы маршрутов,
а в том, чтобы дома `nc.vezdenet.ru`/`ha.vezdenet.ru` открывались **напрямую на малинке** (split-horizon DNS + локальный TLS).
Актуальный план: **`../pi-local-access/PLAN.md`**.

Анализ ниже (маршруты/ipset) остаётся валидным как **опциональная уборка** — не как текущая задача.


## Что реально происходит сейчас (замеры на Pi 12.09.2026)

| Метрика | Значение |
|---|---|
| Маршрутов в main-таблице | **1609**, из них **1603 `dev wg0`** (per-IP, `scope link`) |
| Записей в ipset `vpn_domains` (hash:net) | **1602** (память ~50 КБ) |
| `domains.json` | **322 КБ**, 38 доменов → **1602 уникальных IP** (например `*.openai.com` → 82 IP) |
| IPv6-маршрутов | ~11 (1 через wg0) |
| Таблица 100 | `default dev wg0 scope link` (одна запись) |
| `ip rule` | `4000: from all fwmark 0x1 lookup 100` |
| Правила mangle | **по 4 одинаковых** в PREROUTING и по 4 в FORWARD (каждое прошло ~6.2 млн пакетов / 5 ГБ) |
| AdGuard DHCP | `enabled: false` (шлюз у клиентов — роутер 192.168.0.1) |
| `ip_forward` | 1; SNAT для LAN-клиентов в nat **нет** (MASQUERADE только для docker-сетей) |

### Как это работает (два механизма одновременно)
1. **Основной (работает на 6.2 млн пакетов):** `ipset vpn_domains` → mangle `MARK 0x1` (PREROUTING + FORWARD) → `ip rule fwmark 0x1` → **таблица 100 с единственным `default dev wg0`** → трафик уходит в туннель. Это O(1)-хеш и один маршрут.
2. **Дублирующий:** per-IP маршруты `ip route add <IP> dev wg0` в **main**-таблице — нужны только для трафика, **рождаемого на самой малинке**: цепочка `OUTPUT` в mangle не маркируется, поэтому host-трафик к управляемым IP уходит через туннель именно по этим маршрутам.

**Вывод:** 1603 маршрута — это, по сути, копия ipset в FIB. Механизм (1) уже делает всю работу; маршруты нужны лишь как «OUTPUT-фолбэк» и могут быть заменены одним правилом mangle.

## Варианты

### A. Радикально: ipset-only (рекомендую)
- Добавить `iptables -t mangle -A OUTPUT -m set --match-set vpn_domains dst -j MARK --set-xmark 0x1/0xffffffff`
- Убрать добавление per-IP маршрутов (в `route_manager.py`: `add_route`/`sync_routes` — только ipset; удалить существующие 1603 маршрута).
- **Результат: маршрутов ~5 вместо 1603 (−99,7%)**, FIB чистый, churn при ре-резолве исчезает. ipset (50 КБ хеш) остаётся «таблицей маршрутов».
- Риск: минимальный (маршрутами ничего, кроме host-трафика малинки, не пользуется; при сбое ipset/mark трафик пойдёт напрямую).

### B. Умеренно: агрегировать /32 в префиксы
- `ipaddress.collapse_addresses()` по текущему набору: **1603 → 1180** (−26%; в наборе 278 пар /31).
- ipset (`hash:net`) тоже можно хранить префиксами.
- Плюс: логика почти не меняется. Минус: выигрыш небольшой, часть «соседних» адресов уедет в туннель.

### C. Гигиена (даст самый большой эффект по размеру)
- **prune устаревших IP** (TTL, напр. «не видели 7 дней») — сейчас 1602 IP для 38 доменов копятся вечно;
- лимит IP на домен (напр. 64) вместо `*.openai.com` = 82 IP;
- `REFRESH_INTERVAL` 60 → 300 c (меньше churn в ipset/маршрутах);
- дедуп правил mangle (по 4 копии → по 1: минус 6 поисков в ipset на пакет);
- ревизия списка доменов (оставить реально нужные).

### D. Если имеется в виду «путь покороче» (латентность, а не размер таблицы)
Тогда речь не о маршрутах в ядре, а о том, что трафик управляемых доменов идёт через Франкфурт (~45 мс):
- сократить список доменов через VPN (что не нужно — пустить напрямую);
- либо использовать другой exit-узел;
- либо не заворачивать домашние устройства на малинку.

## План (после выбора варианта)
- [ ] Шаг 1: Замеры и анализ (ВЫПОЛНЕНО — см. таблицу выше)
- [ ] Шаг 2: Согласовать вариант (A / B / C / D) с пользователем
- [ ] Шаг 3: Правки в `route_manager.py` (+ `main.py`, если нужно) локально, `PLAN`/`CONTINUE` обновить
- [ ] Шаг 4: Применить на Pi (`~/dns-vpn`), перезапустить контейнер, проверить, что YouTube/Telegram/ChatGPT по-прежнему идут через VPN, а остальное — напрямую
- [ ] Шаг 5: Проверить, что после ребута Pi состояние восстанавливается (ipset/правила/маршруты)
- [ ] Шаг 6: (по варианту C) добавить prune и лимиты, проверить размер `domains.json` и ipset

## Проверка (как убедиться, что не сломали split)
```bash
ip route | grep -c "dev wg0"          # должно упасть до ~1 (вариант A)
sudo ipset list vpn_domains | tail -2 # размер набора
curl -s ifconfig.me                  # внешний IP (напрямую)
curl --interface wg0 -s ifconfig.me   # внешний IP через туннель
# трассировка к управляемому IP: должна уходить в wg0
ip route get 142.250.150.138
# и к обычному: должна идти напрямую
ip route get 77.88.55.60
```

## Задача 5 (22.10.2026): ✅ «YouTube тормозит через малинку» — РЕШЕНО (переход на Берлин)

> **Итог:** причина — канал «дом ↔ VPS2 `13.143.175.34`». Тот же конфиг на другом сервере
> (VDS `177.3.221.161`, Берлин) даёт **21 Мбит/с** в socks и **40 Мбит/с** через `vpn0`.
> `vless-tun.json` переведён на Берлин 22.10.2026 17:46; бэкап `vless-tun.json.bak.20261022-1746`.

**Симптом:** видео через малинку тормозит/буферизуется.

**Замеры (22.10.2026, 17:00–17:20 MSK):**

| Что мерили | Результат |
|---|---|
| `ip route get 142.251.151.4` | `dev vpn0` — весь YouTube завёрнут в xray-tun |
| Pi→интернет напрямую (eth0, cachefly) | 58 МБ/с |
| Pi→OVH (Франция) напрямую | 15 МБ/с — провайдер не режет зарубеж |
| **Pi→VPS2 `13.143.175.34` напрямую (HTTP :18080 и scp :22)** | **96–137 КБ/с (~1 Мбит/с)**, ICMP 0 % потерь, RTT 48 мс, `cwnd:10` |
| Pi→VPS2 через `vpn0` (xray tun) | 7–30 КБ/с (100 МБ за 22 с = 156 КБ) |
| Pi→VPS1 `31.77.132.132` напрямую | 494–625 КБ/с (~4–5 Мбит/с) |
| Pi→VPS1 через xray socks `:10808` | 443–510 КБ/с — xray почти не мешает |
| VPS2→OVH (с самого сервера) | 39 МБ/с — исходящий канал у VPS2 хороший |
| VPS2 ресурсы | 1 vCPU, load 1.5, **steal 20 %** |
| PMTU до VPS2 | **1450**, ICMP «frag needed» не доходит (чёрная дыра) |
| `tcp_mtu_probing` на VPS2 | было **0** → включено и закреплено в `/etc/sysctl.d/99-mtu-probing.conf` |
| VPS2→Google CDN (`dl.google.com`) | **113 МБ/с** (69 МБ мгновенно), `i.ytimg.com` — 200 за 0.1 с |
| Pi→`i.ytimg.com` **напрямую** (без VPN) | **таймаут 14 с** — YouTube из дома не открывается |
| Pi→`dl.google.com` напрямую | 30 МБ/с |

**Вывод:** узкое место — канал «домашний провайдер ↔ VPS2 (PLAY2GO AS219337)»: ~1 Мбит/с при
нулевых потерях ICMP (признак шейпинга/плохого пиринга, а не потерь). Второй слой проблемы —
PMTU-дыра: VPS2 шлёт пакеты по 1500 при MTU пути 1450, ICMP не доходит → download через tun
падает до 7–30 КБ/с и соединения рвутся (в логах `xray-vless-tun` шквал повторных `accepted tcp:…`).
После `tcp_mtu_probing=1` на VPS2 скорость tun выросла 7 → 30 КБ/с (мало, но подтверждает диагноз).

- [x] Шаг 1: Собрать топологию (`vpn0` = xray tun → VPS2, `ip rule fwmark 0x1` → table 100, ipset `vpn_domains`)
- [x] Шаг 2: Замеры прямой канал / туннель / второй VPS (таблица выше)
- [x] Шаг 3: Включить и закрепить `tcp_mtu_probing=1` на VPS2
- [x] Шаг 4: Выбрать вариант — **новый клиент на существующем VDS `177.3.221.161` (Берлин, 3x-ui)**
- [x] Шаг 5: Применить и проверить скорость (замеры ниже)
- [ ] Шаг 6: Разобраться с `awg0` (handshake отсутствует) — нужен ли он как резерв
- [ ] Шаг 7: Решить судьбу VPS2 `13.143.175.34` (не оплачивать / оставить как резерв)

**Проверка гипотезы «дело в VPS2» (22.10.2026, 17:40–17:50):**

| Что мерили | Результат |
|---|---|
| Новый клиент `py-pi` на `177.3.221.161` (Берлин, VLESS+REALITY :443, SNI `cdn.jsdelivr.net`) | создан в 3x-ui, uuid `0cb6222e-…`, subId `b05e69a8902bf91b` |
| Pi → `177.3.221.161` через socks (тот же VLESS/Vision) | **2.6 МБ/с (21 Мбит/с)** на `dl.google.com` — в 14 раз быстрее VPS2 |
| `vpn0` после переключения (`curl --interface vpn0 dl.google.com`) | **5.04 МБ/с (40 Мбит/с)**, 60 МБ за 12 с |
| `vpn0` → `https://www.youtube.com/` | 200, **1.37 МБ/с** |
| `vpn0` → `i.ytimg.com` | 200, 0.54 с |
| exit IP через `vpn0` | `177.3.221.161` |

**Вывод:** узкое место — канал «домашний провайдер ↔ VPS2 (PLAY2GO AS219337)»: ~1 Мбит/с при
нулевых потерях ICMP (признак шейпинга/плохого пиринга, а не потерь). Второй слой проблемы —
PMTU-дыра: VPS2 шлёт пакеты по 1500 при MTU пути 1450, ICMP не доходит → download через tun
падает до 7–30 КБ/с и соединения рвутся (в логах `xray-vless-tun` шквал повторных `accepted tcp:…`).
После `tcp_mtu_probing=1` на VPS2 скорость tun выросла 7 → 30 КБ/с (мало, но подтверждает диагноз).

**Итоговый вывод:** на Берлине (тот же хостер PLAY2GO, тот же VLESS+REALITY+Vision, порт 443)
скорость 21–40 Мбит/с → дело не в порте 443, не в VLESS, не в малинке и не в конфиге, а именно
в конкретном сервере `13.143.175.34`. `speedtest` через `vpn0` не работает (`Cannot read from socket`,
его UDP/крупные потоки не проходят через tun MTU 1420) — скорость мерили `curl`.

**Что изменено на Pi:** `/usr/local/etc/xray/vless-tun.json` → outbound на `177.3.221.161:443`,
uuid `0cb6222e-3250-4695-aceb-efa6f6a1f4fd`, pbk `MW5lwQLuDo8V8rBOLfVWR7mlqklE-pcTx-NPgaXbHj0`,
sid `49e9528b`, SNI `cdn.jsdelivr.net`, `flow=xtls-rprx-vision`. Бэкап рядом: `*.bak.20261022-1746`.

**Побочный фикс (обязателен):** рестарт `xray-vless-tun` сносит `vpn0` вместе со всеми маршрутами через него
(`default dev vpn0 table 100` и 2591 маршрут доменов от гейтвея) → YouTube/Telegram шли напрямую и не работали.
Добавлен drop-in `/etc/systemd/system/xray-vless-tun.service.d/10-postroute.conf`: после старта ставит адрес
`10.99.0.1/30`, `default dev vpn0 table 100`, правило `fwmark 0x1 table 100` и вызывает `POST /api/vpn/resync`.
Проверено рестартом: маршруты восстанавливаются автоматически.

**Итоговая проверка после фикса:** `youtube.com` — 200, 1.54 МБ/с; `api.telegram.org` — 302 за 0.26 с;
`dl.google.com` через `vpn0` — 2.6–26 МБ/с; `ip route get 149.154.167.51 mark 0x1` → `dev vpn0 table 100`.

**Проверка после переключения:**
```bash
ip route show table 100 | head -1                  # default dev vpn0
ip route get 142.251.151.4                         # -> dev vpn0
curl -s --interface vpn0 https://api.ipify.org     # exit IP (должен быть IP нового VPS)
journalctl -u xray-vless-tun -n 20 --no-pager
```


## 26.12.2026: мульти-upstream failover (4 кандидата) — ВЫПОЛНЕНО
- [x] Task 1: config/compose/upstream-extra (`FAILOVER_UPSTREAMS=vpn0,vpn1,awg1,awg2`, interval 10, fail 2, ok 3, cooldown 180, timeout 3)
- [x] Task 2: `FailoverController` на N кандидатов (параллельные пробы, приоритеты, upgrade с cooldown+ok_threshold, уход с мёртвого без cooldown, recovery awg через start_iface, dry-run без side effects, status+candidates)
- [x] Task 3: `main.py` — candidates + фоновый initial refresh (веб-UI стартует ~6 с)
- [x] Task 4: шаблоны `vpn1/`, `awg2.conf.example`
- [x] Task 5: раскатка на Pi (клиенты `pi-vpn1`/`pi-awg2` в панели, `vpn1`/`awg2` интерфейсы, деплой шлюза, живые тесты переключений: `upgrade:vpn1`, `failover:awg1`, возврат на `vpn0`)
- Тесты: 101 passed. Подробности — `CONTINUE_PROMPT.md` (26.12.2026).
