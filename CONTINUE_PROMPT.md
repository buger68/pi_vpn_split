# CONTINUE_PROMPT — pi_vpn_split (DNS-based VPN split tunnelling)

## 26.12.2026 (вечер): SNI-донор для 177 + фикс resync после рестарта tun

**Проблема:** у 177 inbound Reality был `target=cdn.jsdelivr.net:443`, `serverNames=['cdn.jsdelivr.net']` — с домашнего IP TLS-хендшейк к 177 с этим SNI висел (DPI/ТСПУ), `vpn0` не проходил пробы часами; у 13 `target=www.googletagmanager.com` — позже 13-й IP вообще попал в чёрный список DPI (все SNI таймаутят, UDP awg2 жив).

**Сделано (по мотивам статьи Habr 1021160 — SNI-донор в той же подсети):**
- RealiTLScanner (локально, т.к. на VPS segfault под Ubuntu 24/26) просканировал /24 вокруг 177 и 13 (+соседние /24). Найден донор для 177: `177.3.221.16` (`audi-quattro.xyz`, SAN `audi-quattro.xyz`, `my.audi-quattro.xyz`, DNS резолвится в тот же /24, TLS1.3+h2, LE).
- 177: в inbound 1 (in-443-tcp) обновлён `stream_settings.realitySettings`: `target=177.3.221.16:443`, `serverNames=['audi-quattro.xyz','my.audi-quattro.xyz','cdn.jsdelivr.net']` (старый оставлен для совместимости). Бэкап `/root/x-ui.db.bak.sni-<ts>` на 177. Проверено клиентом Xray с домашнего: exit `177.3.221.161`, 204/YouTube, ~12.8 Мбит/с (baseline был ~0.7 МБ/с).
- Pi: в `/usr/local/etc/xray/vless-tun.json` `realitySettings.serverName: cdn.jsdelivr.net → audi-quattro.xyz` (бэкап `.bak-20261226-sni`), сервис `xray-vless-tun` перезапущен; failover вернулся на `vpn0`; `vpn0` 3.4 МБ/с на Cloudflare, Telegram-прокси egress `177.3.221.161`, ChatGPT/Speedtest через vpn0 отвечают 200.
- ⚠️ Подписка 3x-ui теперь отдаёт `sni` случайно из `serverNames` (может дать `cdn.jsdelivr.net`); при импорте обновлять; старый SNI пока работает, но новые `audi-quattro.xyz`/`my.audi-quattro.xyz` предпочтительнее.
- **Фикс бага resync:** при рестарте `xray-vless-tun` ядро удаляет `default dev vpn0` из table 100, а `main.resync_routes()` не восстанавливал default-маршрут (был утечка egress в домашний WAN). Теперь `resync_routes()` вызывает `rm.setup_policy_routing()` (восстанавливает table 100 + mark + MSS). Плюс `ExecStartPost` в юнитах vpn0/vpn1 звал resync через сломанное systemd-экранирование — заменён на `/usr/local/bin/xray-tun-resync.sh <iface>` (лежит в репо `vpn0/xray-tun-resync.sh`, `vpn1/xray-tun-resync.sh`). Проверено: restart `xray-vless-tun` → `POST /api/vpn/resync 200`, table 100 `default dev vpn0`, egress `177.3.221.161`.
- **Для 13 (vpn1)** донор пока не меняли: его IP сейчас в DPI-блоке (TCP 443 с любого SNI таймаут; UDP 42535 awg2 жив). Кандидат на будущее из скана: `13.143.176.231` (`static01.getsrv.app`, SAN `media01.getsrv.app`, DNS в тот же /24). Проверить/применить, когда окно пройдёт.

## 26.12.2026: ✅ Мульти-upstream failover (4 кандидата) развёрнут на малинке

**Сделано по плану** `docs/superpowers/plans/2026-12-26-multi-upstream-failover.md` (спек `docs/superpowers/specs/2026-12-24-multi-upstream-failover-design.md`):
- Кандидаты по приоритету: **`vpn0` (VLESS→177) > `vpn1` (VLESS→13) > `awg1` (AWG→177) > `awg2` (AWG→13)**; env `FAILOVER_UPSTREAMS=vpn0,vpn1,awg1,awg2`, `FAILOVER_INTERVAL=10`, `FAILOVER_FAIL_THRESHOLD=2`, `FAILOVER_OK_THRESHOLD=3`, `FAILOVER_COOLDOWN=180`, `FAILOVER_PROBE_TIMEOUT=3`.
- `FailoverController` переписан на список кандидатов: параллельные пробы (ThreadPoolExecutor, SO_BINDTODEVICE/TLS), уход с мёртвого current на первый живой по приоритету (cooldown не мешает), upgrade на более приоритетный только после `ok_threshold` успешных проб и истечения cooldown, recovery через `start_iface` только для `awg*` (внешние tun не стартуем), dry-run без side effects, `status()` + `candidates[]`. `main.py`: candidates из `FAILOVER_UPSTREAMS`; ре-резолвинг 77 доменов вынесен в фоновый поток → веб-UI поднимается за ~6 с вместо ~2 мин.
- Клиенты в панели 177 (нода 13): **`pi-vpn1`** (inbound 3, VLESS) и **`pi-awg2`** (inbound 4, AWG 10.8.1.11/32).
- На малинке: `/usr/local/etc/xray/vless-tun-13.json` + `xray-vless-tun-13.service` (`vpn1`, 10.99.0.5/30), `/etc/wireguard/awg2.conf` + `awg2.service`; оба `enabled` и активны. `upstream-extra.json` с подписями vpn1/awg2.
- Деплой шлюза: файлы `failover.py config.py main.py docker-compose.yml upstream-extra.json` → `/home/buger68/dns_vpn_gateway/` (бэкапы `*.bak-20261226`), `docker build -f Dockerfile.incr ...`, recreate; проверить: `/api/vpn/upstreams` показывает 5 интерфейсов, `/api/vpn/failover` — `candidates` из 4.
- Тесты: **101 passed** (`python3 -m pytest tests -q`), коммиты в `pi_vpn_split` (на main, не запушено): `3d62325`, следующий fix dry-run.

**26.12 ~16:40 MSK — правка приоритета:** выяснилось, что TCP VLESS до 13 тоже флапает под DPI (пробы 1/5 ok, 0.4–4.3 с, потом таймауты), тогда как UDP-пути (`awg1` 5/5 ~18 Мбит/с, `awg2` 5/5) стабильны. Из-за приоритета `vpn1 > awg1` failover уходил на флапающий `vpn1` и рвал связь. Приоритет изменён на **`vpn0 > awg1 > awg2 > vpn1`** (`FAILOVER_UPSTREAMS=vpn0,awg1,awg2,vpn1` в docker-compose, задеплоено, recreate ~6 с) — VLESS-13 теперь последний резерв. Текущее состояние: `current=awg1`, egress `177.3.221.161`, аптайм/маршруты в норме.

**Живые проверки 26.12 ~16:12–16:20 MSK:**
- Все 4 интерфейса подняты, egress: `vpn0`/`awg1` → `177.3.221.161`, `vpn1`/`awg2` → `13.143.175.34`.
- `vpn0` в DPI-окне (проба False) → failover сам поднялся с `awg1` на `vpn1` через 3 тика после grace (`upgrade:vpn1`, table 100→vpn1, egress 13.143.175.34).
- `systemctl stop xray-vless-tun-13` (vpn1 мёртв при текущем vpn1) → за ~38 с (2 тика по ~10-13 с) `failover:awg1`, table 100→awg1, egress `177.3.221.161`; `systemctl start xray-vless-tun-13` → интерфейс вернулся; upgrade обратно на vpn1 после cooldown 180 с + 3 проб (если vpn0 всё ещё мёртв).
- ⚠️ Наблюдение: когда текущий tun умирает в момент до переключения, ядро удаляет маршрут в table 100 (он привязан к dev) → маркированный трафик на эти ~20–40 с уходит через main table (egress = домашний WAN IP). Не блокер, но если важна приватность — можно добавить blackhole-маршрут-заглушку в table 100 (отдельной задачей).
- Заметка: на `vpn1`/13 бывают высокие задержки/флапы пробы (google 204 от 0.3 до 7 с) — на переключения влияет через `ok_threshold`.

## 24.12.2026: 🔴 «ВПН на малинке сломался» = failover залипал на мёртвом `vpn0` (cooldown) + DPI-окно на :443 → ФИКС ЗАДЕПЛОЕН

**Симптом:** трафик через шлюз (Telegram через `tg-ws-proxy-public`, маршруты table 100) не работает; в логе `tg-ws-proxy-public` пачки `CF proxy failed: TimeoutError()`, WS pool connect TimeoutError.

**Диагноз:**
- `ip route show table 100` → `default dev vpn0`; `curl --interface vpn0 https://www.google.com/generate_204` → 000/таймаут; `curl --interface awg1 ...` → 204. Панель `:8868` с Pi отвечает `404` за 0.09с (TCP-путь жив) ⇒ снова **DPI-окно на REALITY :443 к 177** (как 13.12 и 18.12).
- Failover-лог: `primary vpn0 недоступен 3/3` → `переключено на awg1, cooldown 1798134399` → затем `primary vpn0` на 3 пробах ожил → `переключено на vpn0` (auto) → vpn0 тут же снова умер (`probe vpn0: TLS ... timed out`, `4/3`) → и **`action=cooldown`, шлюз залип на мёртвом vpn0** до конца 300-секундного cooldown. Это тот самый баг, что был описан 18.12 («cooldown защищает от возврата, а не запрещает уходить с мёртвого»).
- Дополнительно обнаружено, что `vpn0` probe иногда флапает: `secondary_down` в статусе — проба TLS до 1.1.1.1:443 через интерфейс иногда таймаутится.

**Сделано (24.12 ~20:52–21:05 MSK):**
1. Немедленно восстановлен доступ: `POST /api/vpn/switch {"interface":"awg1"}` → `migrated 1605, failed 0`; table 100 = `default dev awg1`; egress контейнера прокси = `177.3.221.161`; tgproxy снова коннектится (WS pool 4 ready).
2. **Фикс failover (код + тесты, `pi_vpn_split/failover.py`):**
   - `_check_primary`: убран `if self._in_cooldown(): return cooldown` перед уходом на secondary — с мёртвого primary уходим всегда (dry_run по-прежнему до side effects);
   - `_check_secondary` (ветка «secondary мёртв»): убрана проверка cooldown перед возвратом на здоровый primary;
   - cooldown оставлен только в ветке «secondary жив → возврат на primary» (защита от флаппинга).
   - Тесты: добавлены 2 регрессионных в `tests/test_failover.py`; обновлён `tests/test_failover_extra.py` (кодировал старое поведение); **82 passed**.
3. **Деплой на Pi:** `failover.py` → `/home/buger68/dns_vpn_gateway/failover.py` (бэкап `failover.py.bak-20261224`), инкрементальная сборка `docker build -f Dockerfile.incr -t dns_vpn_gateway-dns-vpn-gateway:latest .`, `docker compose up -d --no-deps --force-recreate dns-vpn-gateway`. ⚠️ После рестарта контейнера приложение ~1.5–2 мин не слушает 3001 — это нормально: оно сначала делает `dns._refresh_all_managed()` по 77 доменам, потом поднимает Flask (вывод python буферизуется, в `docker logs` сначала тишина).
4. Проверено после деплоя: контейнер Up, `/api/status` 200 (`upstream: awg1`), `/api/vpn/failover` 200 (enabled, primary vpn0 / secondary awg1), table 100 = awg1, egress `177.3.221.161`, tgproxy WS pool коннектится. Когда DPI-окно закрылось (~21:00 MSK), `vpn0` снова отдаёт 204 — failover вернётся на primary через ok_threshold+cooldown (by design).

**Коммит:** см. `git status`/`git log` в `pi_vpn_split` (правка `failover.py` + тесты; не запушено).

## 18.12.2026: 🔄 «видео лагает» = потеря UDP до VPS (awg1) → upstream → `vpn0` + деплой auto-failover

**Симптом:** YouTube и Telegram-видео сильно лагают. При этом малинка и VPS здоровы (Pi load 0.27,
50 °C; VPS load 0.2, x-ui 5% CPU, наружу 30–250 МБ/с).

**Диагноз (замеры):**
- `awg1` (AmneziaWG UDP `177.3.221.161:46915`): пачки UDP 40–400Б с Pi (10–200 pps) доходят до VPS
  на **6–55 из 300** (`tcpdump -w` на VPS, 0 drops by kernel) — потеря 60–95% на пути. Скорость туннеля
  0.2–1.4 МБ/с с провалами; в логе `tg-ws-proxy-public` 1400–1800 `TimeoutError`/`CF proxy failed` в час.
- UdpRcvbufErrors на VPS НЕ растут (источник потерь — сеть, не сокет).
- **TCP до того же VPS — 8.2 МБ/с** (темп-http-сервер на VPS, 50 МБ); панель `:8868` → 404 за 0.15с.
- UDP DNS на 8.8.8.8/1.1.1.1/9.9.9.9 на 200 pps — 200/200 (UDP как протокол не сломан, режется путь к VPS).
- **VLESS `vpn0` (TCP 443, REALITY) — работал 5–17 МБ/с** (на 16:54: exit 177.3.221.161, CF 5.9 МБ/с).
- ⇒ Похоже на DPI/шейпер Ростелекома на UDP-поток AmneziaWG к `177.3.221.161` (13.12 там же резали TCP).

**Сделано 18.12 ~16:57:** `POST /api/vpn/switch {"interface":"vpn0"}` → migrated 1426, failed 0;
`ip route show table 100` = `default dev vpn0`; nft `oifname vpn0 masquerade` + `maxseg 1360` на месте;
tgproxy egress = 177.3.221.161; YouTube 204 за 0.8 с; marked-скорость 5–17 МБ/с.
⚠️ В 16:58 `vpn0` снова ушёл в DPI-окно: `https://177.3.221.161/` → timeout, VLESS socks timeout,
YouTube 000, но HTTP-панель `:8868` → 404 (значит TCP-путь жив, режется REALITY/443 — как 13.12).
При этом `tcpdump` на VPS: доходит SYN/ACK + первый сегмент ClientHello (1:1401), второй сегмент
(1401:1791) теряется — тот же паттерн, что 23.10.

**Деплой auto-failover на Pi (18.12 ~17:10–17:35):**
- Бэкап прод: `/home/buger68/dns_vpn_gateway.bak-20261218.tar.gz`. Синк репо→prod (9 файлов + template).
- ⚠️ Полный `docker compose build` не пошёл: тянет `python:3-slim` с Docker Hub ~3 КБ/с (прямой путь зарезан).
  Собран инкрементально `Dockerfile.incr` («FROM прежнего образа + COPY нового кода») за ~10 с. В репо
  `Dockerfile.incr` не коммитим — артефакт деплоя.
- ⚠️ **Фикс compose:** `awg show awg1` в контейнере падал `Unable to access interface: Protocol not supported` —
  userspace `amneziawg-go` на хосте слушает unix-сокет `/run/amneziawg/awg1.sock`, а он не был смонтирован.
  Добавлен volume `/run/amneziawg:/run/amneziawg` (в репо `docker-compose.yml`). Без него failover не может
  переключиться: `switch_upstream` → `WireGuardManager.start()` падал на `config_applied()`.
- `docker compose up -d --no-deps dns-vpn-gateway` → в логе `[FAILOVER] контроллер запущен: vpn0 -> awg1,
  интервал 30s, dry_run=False`. API: `GET /api/vpn/failover`, `POST /api/vpn/failover` ({enabled,dry_run}),
  `POST /api/vpn/failover/check`.
- **Живой тест:** 17:10 `SIGSTOP` xray-vless-tun → 3 неудачных пробы (`probe vpn0: ... timed out`) →
  17:15 авто-переключение `vpn0 -> awg1` (cooldown 300 с), YouTube 204 через awg1, egress 177.3.221.161.
  17:16 `SIGCONT` → 17:26 автопереключение `awg1 -> vpn0` (после cooldown). Через минуту DPI-окно
  повторилось (17:28) и после cooldown (17:32) failover снова ушёл на awg1. **Оба направления работают.**

**⚠️ Наблюдение по тюнингу (кандидат на доработку):** cooldown 300 с проверяется ДО переключения и
при текущем мёртвом upstream'е — т.е. после возврата на primary, если он тут же снова упал, шлюз сидит
на мёртвом до 5 минут (наблюдали 17:28→17:32). Логика: cooldown должен защищать от возврата на
недавно упавший, а не запрещать уходить с мёртвого. Пороги: interval 30, fail_threshold 3 (~90 с),
ok_threshold 3 (~90 с), cooldown 300 — в `docker-compose.yml`.

## 13.12.2026: 🔴 DPI-окно на TCP к VPS + upstream переведён на `awg1`

**Симптом:** «прокси ТГ не работает», Telegram/YouTube через шлюз — тоже. На Pi 582 ESTAB + 421 SYN-SENT к `177.3.221.161:443`, на VPS 4097 сокетов `FIN-WAIT-1` от домашнего IP.

**Диагноз (полный, с двух сторон):** провайдер (Ростелеком) **блэкхолит TCP-payload к `177.3.221.161` на любом порту** (443/22/8868), при этом SYN/SYN-ACK/ACK и ICMP проходят, UDP 46915 — работает. Доказательство: `tcpdump` на VPS не видит payload после ACK; панель `:8868` отвечает `404` с 4 внешних нод check-host; через `SO_MARK=1`-сокет в awg1 SSH-banner приходит за 0.32 с. Через ~10–15 минут окно закрылось, `vpn0` снова заработал (301 от Cloudflare), но с флапом.
⇒ Это не REALITY/SNI/fp/порт и не конфиг сервера. Повторялось 23.10 (`fp=chrome`), 01.12 (окно ~30 мин), 13.12.

**Решение (по согласованию с пользователем):** primary → `awg1` (AmneziaWG UDP 46915, `awg1.service` на Pi), `vpn0` оставлен как резерв (юнит enabled). Детали — `../dns_vpn_gateway/CONTINUE_PROMPT.md`, раздел 13.12.2026. `tgproxy-via-vpn.sh` тоже переведён на `awg1`.

**Управление VPS, когда TCP-блок активен:** `ssh -o "ProxyCommand=ssh raspberry-pi sudo python3 /usr/local/bin/vps-tunnel-proxy.py %h %p" root@177.3.221.161` (python-прокси ставит `SO_MARK=1` → `ip rule fwmark 0x1 → table 100 → awg1`).

**Если снова «VPN не работает» — порядок проверки (5 минут):**
1. `ip route show table 100` (= `default dev awg1`), `awg show awg1 | grep handshake`.
2. С Pi: `curl -s -m 5 -o /dev/null -w '%{http_code}' http://177.3.221.161:8868/` — пусто/таймаут = TCP-блок, `404` = путь жив.
3. `ip route add 1.1.1.1/32 dev vpn0 table 100` + marked-запрос → проверить `vpn0` (потом `ip route del`).
4. `docker exec tg-ws-proxy-public python -c "import urllib.request;print(urllib.request.urlopen('https://ifconfig.me/ip',timeout=10).read().decode())"` — egress.

## Задача 8 (01.12.2026): 🔄 AmneziaWG-резерв + auto-failover + реконсиляция репо (в работе)

**Состояние:**
- Репо реконсилирован с боевым prod (`/home/buger68/dns_vpn_gateway`): база = prod
  (static-routes/LAN/MSS/vpn_manager), портирован `resync_routes` + `/api/vpn/resync`.
  Коммиты на `main` (ahead, **без push**): `5a30885` (prod baseline), `830e4a8` (resync),
  `0f902d7` (failover), `60252d9` (awg mount), `3adb314` (docs).
- AWG-резерв работает: на Pi собраны aarch64 `amneziawg-go/awg/awg-quick` → `/opt/amneziawg`;
  клиент `pi-awg` (`10.8.1.7/32`) добавлен в VPS `awg-46915`; `awg1.conf` (`Table = off`,
  Endpoint `177.3.221.161:46915`). Проверено: `vpn0→awg1` → handshake/YouTube 204, назад `vpn0` → 204.
- Auto-failover: `failover.py` (probe = TLS через `SO_BINDTODEVICE`), API `/api/vpn/failover`,
  UI-карточка, тесты `tests/` (**80 OK**), ревью пройдено (P1 — возврат с мёртвого secondary — исправлен).
  HydraRoute — design-only заметка.
- `CONTINUE_PROMPT`/`PLAN` в репо обновлены; `PLAN.md` ведёт задачу 8.

**Статус 01.12:** tester+reviewer пройдены, правки закоммичены, **репо запушен в GitHub** (`origin/main`).
**Деплой на Pi отложен по решению пользователя** — прод НЕ менялся (работает старый код).
Текущий прод: VLESS `vpn0` активен; AmneziaWG-резерв `awg1` настроен и проверен вручную
(switch `vpn0→awg1`/назад — YouTube 204), сейчас `awg1` опущен; бинарники AWG в контейнере через
`docker cp`; клиент `pi-awg` на VPS; `awg1.conf` на Pi (старый — `.bak`). Пробу валидировали:
`vpn0` up → True, `awg1` down/nonexistent → False.

**Включить auto-failover позже:** `bash /tmp/opencode/deploy_pi.sh --apply` (backup → copy →
`docker compose build` → `up -d --no-deps dns-vpn-gateway`, короткий рестарт) → dry-run →
боевой `vpn0→awg1→vpn0`. ⚠️ `/home/buger68/dns_vpn_gateway` — не git; перед деплоем backup.
⚠️ после recreate бинарники AWG даёт volume `/opt/amneziawg`.

## Обновление 01.12.2026: ⚠️ «Ютуб не грузит» = временное DPI-окно на :443 (сейчас работает; применён fast-fail `tcp_retries2=6`)

**Симптом:** «пай впн барахлит, ютуб не грузит» с ПК. ПК и вся сеть ходят через малинку
(default gw и DNS = `192.168.0.99`), канал — Ростелеком, Мурманск.

**Не проблема (проверено):** `xray-vless-tun` active (uptime 29 дн), `vpn0` up `10.99.0.1/30`,
конфиг `fp=firefox` / SNI `cdn.jsdelivr.net` / Vision корректен; шлюз `dns-vpn-gateway` up,
74 домена, 897 маршрутов + 9 статических, DoH-ошибок в логах 0 (фикс 25.11 держится).
YouTube-IP маршрутизируются правильно: `ip route get 142.251.155.4` → `dev vpn0`.

**Что сломано:** egress через `vpn0` не проходит (`1.1.1.1` через vpn0 — нет ответа). На малинке
**1179 зависших ESTABLISHED-соединений** к `177.3.221.161:443`, у всех ClientHello ~1891 б висит
в Send-Q неподтверждённым, retrans 11–12×, RTO 120 с (`ss -tni`). Сервер жив: ping 44 мс,
TCP `:443`/`:22` открыты, на «чужой» SNI отвечает `alert 40`; но браузерный (крупный,
многосегментный) ClientHello с SNI `cdn.jsdelivr.net` до сервера не доходит — маленький openssl
иногда проходит. Прямой YouTube с малинки — `000` (блок провайдера), google — `200`.

**Вывод:** аплинк Pi VPN мёртв → всё, что идёт в `vpn0` (YouTube/Telegram/TikTok/ChatGPT),
висело; Google и остальное напрямую — работало. Похоже на возобновление DPI-блока REALITY
(ср. 23.10 — `fp=chrome`, 24.10 — `ru-guard`); текущий `fp=firefox` больше не спасает.
DPI провайдера vs серверный `ru-guard` не различали — для этого нужен вход `root@VPS`.

**Решение:** по просьбе пользователя — **только диагностика, ничего не меняли**. Варианты фикса
при следующем заходе:
1. `ssh root@177.3.221.161` → `journalctl -k --since '-30 min' | grep ru-guard | grep -c 'SPT=443'`
   (если > 0 — снова гард рубит ответы сервера клиентам);
2. перевесить inbound на другой порт (например `8443`, сейчас закрыт) либо сменить SNI/transport;
3. увести upstream на AmneziaWG UDP:46915 (в панели x-ui уже есть inbound `awg-46915`).

**Дополнение (после входа root@VPS, 01.12 ~12:00 MSK):** зашли на VPS, проверили — **сервер здоров**:
`x-ui` active, `xray` на `177.3.221.161:443` (inbound 1, vless/reality, 7 клиентов), server-side
google/youtube — `200`; `ru-guard` входящие НЕ режет (forward-счётчики 0), conntrack 1009/65536,
load ~0. Inbound 1 не трогали: serverNames `cdn.jsdelivr.net`, fp `firefox`, `config.json` mtime 02.11.
Малинка тоже здорова: RAM 5.4Gi free, load 0.18, OOM нет, `xray-vless-tun` NRestarts=0.
**Итог:** провал был **временным DPI-окном** (~11:27–11:55 MSK: ClientHello до VPS не доходил,
1179 stuck-сокетов), затем туннель сам восстановился: `youtube` = 204 (Pi), 200 (WSL/Windows ПК).
Проверяли альтернативу `:8443` (temp-клон REALITY, потом удалён): то 204, то 000 — **не стабильнее**,
порт менять смысла нет. Решено оставить production как есть и добавить **fast-fail**, чтобы DPI-окна
не вешали соединения на 15+ минут: `net.ipv4.tcp_retries2=6` (+ `/etc/sysctl.d/99-vpn-fastfail.conf`).
Эффект: stuck-сокеты 1179→603→…, браузер быстро ретраит и ловит рабочее окно.
**Выданные конфиги не сломаны** (inbound 1 и `config.json` не менялись). Креды root@VPS —
в `~/.config/opencode/secrets/vps-177.3.221.161.{pass,txt}` (chmod 600).
Если DPI-окна станут частыми/долгими: fallback на AmneziaWG (новый конфиг из x-ui `awg-46915`)
или второй endpoint/порт + xray balancer/observatory.

## Обновление 25.11.2026: ✅ «VPN не работает» = DoH молча падал в UDP (dnspython 2.9 без extra `[doh]`)

**Симптом:** «что-то VPN на малинке не работает».
**Что реально было:** туннель здоров (`xray-vless-tun` active, `vpn0` up, exit 13 МБ/с ≈ прямая скорость,
~900 маршрутов, youtube/chatgpt/tiktok/telegram/whatsapp — 200). Сломан был **DoH в шлюзе**: в логах
10 000+ строк `[DNS] DoH ошибка, fallback к UDP: DNS-over-HTTP3 is not available.`
Причина: dnspython **2.9.2** вынес DoH в опциональные зависимости (`httpx2`, `httpcore2`, `h2`), а в
`requirements.txt` стояло `dnspython>=2.4.0` без extra → `dns.query.https()` всегда падал, DNS уходил
незашифрованным UDP на 9.9.9.9, и провайдер подменял ответы (`deb.debian.org` → `178.67.251.199`,
`SSL certificate verify failed` — на этом же падала и `docker compose build`).

**Фикс (репо + каталог деплоя на Pi `/home/buger68/dns_vpn_gateway`):**
- `requirements.txt` → `dnspython[doh]>=2.4.0` (было `dnspython>=2.3` + лишний `httpx`)
- `Dockerfile` → apt переведён на `https://deb.debian.org` (порт 80 режется провайдером)
- на Pi: `docker compose build && docker compose up -d`

**Проверка:** DoH-ошибок в логах 0, DoH-проба в контейнере отдаёт A-записи, `dig @192.168.0.99` чистый,
`https://deb.debian.org/debian/dists/trixie/InRelease` — 200, домены через `vpn0` — 200.

**Осталось (по желанию):** `instagram.com`, `discord.com`, `rutracker.org` не входят в 71 управляемый домен
→ идут напрямую и не открываются. Добавляются через UI http://192.168.0.99:3001 (`POST /api/domains`).

## Обновление 24.10.2026: телефоны — та же блокировка `chrome`, фикс теперь на сервере

Жалоба «влес не работает с телефонов» (VDS `177.3.221.161`, 3x-ui). Проверка ядром Xray с малинки
на клиентах `Аленушка`/`артем`/`варя`: `fp=chrome` → 000 ×3, `fp=firefox` → 200 ×3. То есть ровно
та же причина, что 23.10 (DPI режет REALITY-ClientHello с chrome на :443), только теперь она приходила
из подписки. Исправлено на сервере: `realitySettings.settings.fingerprint` → `firefox`, подписки отдают
`fp=firefox`. Малинку не трогали (`xray-vless-tun` active, `vpn0` → exit IP `177.3.221.161`).
Детали — `../x3ui-vds/CONTINUE_PROMPT.md`.

## Обновление 23.10.2026 (утро): ✅ РЕШЕНО — «VPN сломался» = блокировка REALITY с отпечатком `chrome` на :443

**Симптом:** с 23.10 весь туннель перестал работать (`youtube`/`telegram`/`exit IP` = 000), хотя
`xray-vless-tun` active, `vpn0` up, 2599 маршрутов на месте. Сервер Берлин жив (`x-ui` active, :443 LISTEN,
`openssl s_client` отдаёт сертификат `*.jsdelivr.net`), с самого сервера self-тест через `127.0.0.1`/`177.3.221.161:443`
даёт 200 — т.е. ключи, shortId, uuid, flow на сервере корректны (сверено с `/root/x-ui.db.bak.pypi`: `stream_settings` SAME).

**Диагноз (tcpdump с двух сторон):** клиент отправляет ClientHello 1790 байт двумя сегментами
(`1:1401` + `1401:1791`), на сервер приходит **только первый** → сервер ждёт остаток и молчит, соединение висит.
Провайдер/РКН режет REALITY ClientHello с отпечатком **chrome** именно на порту 443 (обычный TLS `openssl` с тем же SNI проходит — там ClientHello ~300 б в одном сегменте).

**Матрица проверок (порт 443, тот же сервер/ключи):**

| `fingerprint` | результат |
|---|---|
| `chrome` | 000, зависает |
| `randomized` | 000 |
| `firefox` | **200 ×3, 26.5 МБ/с** |
| `safari` | **200 ×3, 28.5 МБ/с** |
| любой, но порт **8443** (тестовый инстанс) | 200 (обход по порту тоже работает) |

**Что сделано на Pi:** `chrome` → `firefox` в `/usr/local/etc/xray/vless-tun.json` и в профилях
`upstreams/{berlin,vps1}.json` (бэкапы рядом `*.bak.fp<YYYYMMDD-HHMMSS>`), `systemctl restart xray-vless-tun`.
Проверка: exit IP `177.3.221.161`, `youtube.com` 200 за 0.54 с, `api.telegram.org` 302, `vpn0` →
`speed.cloudflare.com` **16.9 МБ/с**, маршрутов 2599. Порт 443 оставлен (менять на 8443 не потребовалось).

**Что осталось у пользователя:** в клиентах (телефон, Happ/v2rayNG) тоже поставить отпечаток **firefox**
(в ссылке `fp=firefox`) — со `chrome` там будет то же зависание. Ссылка клиента:
`vless://0cb6222e-3250-4695-aceb-efa6f6a1f4fd@177.3.221.161:443?type=tcp&security=reality&pbk=MW5lwQLuDo8V8rBOLfVWR7mlqklE-pcTx-NPgaXbHj0&fp=firefox&sni=cdn.jsdelivr.net&sid=49e9528b&flow=xtls-rprx-vision#berlin-py-pi`

**Если повторится:** сначала проверить отпечаток (`vpn-upstream test berlin` с `--fingerprint`-вариантом),
потом порт (8443), и только затем трогать сервер — сервер тут ни при чём.

## Обновление 22.10.2026 (вечер): ✅ РЕШЕНО — `vpn0` переведён на Берлин `177.3.221.161`

**Итог:** создан новый клиент `py-pi` в 3x-ui на VDS `177.3.221.161` (PLAY2GO, Берлин, тот же хостер,
тот же VLESS+REALITY+Vision, порт 443, SNI `cdn.jsdelivr.net`), `vless-tun.json` на Pi переведён на него.

| Замер | Было (VPS2 `13.143.175.34`) | Стало (Берлин `177.3.221.161`) |
|---|---|---|
| Pi → socks → `dl.google.com` | 165–181 КБ/с | **2.6 МБ/с (21 Мбит/с)** |
| `vpn0` → `dl.google.com` | 181 КБ/с | **5.04 МБ/с (40 Мбит/с)** |
| `vpn0` → `youtube.com` | — | **1.37 МБ/с**, 200 |
| exit IP | 13.143.175.34 | 177.3.221.161 |

⇒ Окончательный диагноз: **дефектный/зашейпленный канал именно у сервера `13.143.175.34`**
(не порт 443, не VLESS, не малинка, не конфиг — Берлин на идентичном стеке работает в 20+ раз быстрее).

Бэкап конфига на Pi: `/usr/local/etc/xray/vless-tun.json.bak.20261022-1746`
(вернуть: `sudo cp ...bak.20261022-1746 /usr/local/etc/xray/vless-tun.json && sudo systemctl restart xray-vless-tun`).
Параметры клиента: uuid `0cb6222e-3250-4695-aceb-efa6f6a1f4fd`, pbk `MW5lwQLuDo8V8rBOLfVWR7mlqklE-pcTx-NPgaXbHj0`,
sid `49e9528b`, sni `cdn.jsdelivr.net`, flow `xtls-rprx-vision`. Детали сервера — `x3ui-vds/CONTINUE_PROMPT.md`.

**Грабли (важно, исправлено):** рестарт `xray-vless-tun` удаляет `vpn0` → ядро сносит **все** маршруты через него,
включая `default dev vpn0 table 100` (Telegram/fwmark) и 2591 маршрут доменов (их ставит гейтвей по `/api/vpn/resync`).
Итог: YouTube шёл напрямую (не работал), Telegram тоже. Лечится drop-in'ом
`/etc/systemd/system/xray-vless-tun.service.d/10-postroute.conf`, который после старта ставит адрес, `default dev vpn0 table 100`,
правило `fwmark 0x1 table 100` и дёргает `POST http://127.0.0.1:3001/api/vpn/resync`.
Проверено: после `systemctl restart xray-vless-tun` маршруты и YouTube восстанавливаются сами.
Если правите/пересоздаёте юнит — drop-in сохранять обязательно.

**Как мерить:** `speedtest` через `vpn0` падает (`Cannot read from socket`) — его потоки не проходят tun с MTU 1420;
скорость мерить `curl -o /dev/null --interface vpn0 https://dl.google.com/go/go1.22.0.linux-amd64.tar.gz`.

**Выбор сервера (добавлено 22.10.2026):** `/usr/local/sbin/vpn-upstream` (симлинк `/usr/local/bin/vpn-upstream`),
профили в `/usr/local/etc/xray/upstreams/*.json` (+`.desc`): `berlin` (активен), `vps2`, `vps1`.
```bash
vpn-upstream list          # список профилей, * — активный
vpn-upstream status        # профиль, маршруты, exit IP, скорость
vpn-upstream test vps2     # проверка БЕЗ переключения (временный socks :19080, нужен sudo -n)
sudo vpn-upstream use vps2 # переключить vpn0 (бэкап + рестарт + проверка)
```
Новый сервер = положить пару файлов `имя.json`/`имя.desc` в `upstreams/`. Подписку (несколько серверов автоматом) — отдельной задачей.
Состояние на 22.10.2026 18:10: активен **berlin**, `vless-tun.json` → `177.3.221.161:443` (uuid `0cb6222e-…`),
exit IP `177.3.221.161`, скорость через `vpn0` 5–25 МБ/с. VPS2 перезагружен — после ребута 85 КБ/с (был 21–165 КБ/с), т.е. канал не лечится.

## Диагностика 22.10.2026 (история): «YouTube тормозит» — виноват канал до VPS2

**Симптом:** видео на YouTube через малинку тормозит.

**Найденная причина (замеры):**
1. Весь YouTube завёрнут в `vpn0` (`ip route get 142.251.151.4` → `dev vpn0`).
2. Канал до **VPS2 `13.143.175.34` (PLAY2GO, AS219337)** из домашней сети = **~1 Мбит/с**:
   прямой HTTP (`:18080`) и `scp` (`:22`) дают 96–137 КБ/с, при этом ICMP 0 % потерь, RTT 48 мс,
   `cwnd:10`. С самого VPS2 в Европу — 39 МБ/с. Значит дело не в малинке и не в xray, а в канале/шейпинге
   на маршруте к этому хостеру.
3. Второй слой: **PMTU-дыра**. До VPS2 MTU пути **1450**, ICMP «frag needed» не доходит, а на VPS2
   `tcp_mtu_probing=0` и MTU 1500 → сервер шлёт пакеты, которые дропаются; download через tun падал
   до 7 КБ/с (100 МБ за 22 с = 156 КБ), в логе `xray-vless-tun` — шквал повторных `accepted tcp:…`
   (соединения рвутся). После `echo 1 > /proc/sys/net/ipv4/tcp_mtu_probing` на VPS2 — 30 КБ/с.
4. Для сравнения: **VPS1 `31.77.132.132`** напрямую даёт 494–625 КБ/с (~4–5 Мбит/с), через xray socks
   `:10808` — 443–510 КБ/с (xray почти не мешает).
5. **Где именно узко (контрольный замер):** с VPS2 до Google CDN (`dl.google.com`) — **113 МБ/с**
   (69 МБ скачались мгновенно), `i.ytimg.com` отвечает за 0.1 с. То есть «VPS ↔ YouTube/Google» — отлично.
   А с малинки напрямую (`--interface eth0`, без VPN) `i.ytimg.com` **вообще не открывается** (таймаут 14 с),
   `dl.google.com` — 30 МБ/с. ⇒ узкое место — **канал «дом ↔ VPS2»**, а не VPS ↔ YouTube;
   и YouTube из дома без VPN недоступен, поэтому он и завёрнут в туннель.

**Что уже сделано:** на VPS2 включён и закреплён MTU-probing:
```bash
cat /etc/sysctl.d/99-mtu-probing.conf     # net.ipv4.tcp_mtu_probing=1, net.ipv4.tcp_base_mss=1024
sysctl -p /etc/sysctl.d/99-mtu-probing.conf
```
Временные тестовые HTTP-серверы (`:18080`) на обоих VPS и файлы `/tmp/st.bin` удалены.

**Важно:** нагрузка на VPS2 — 1 vCPU, load average 1.5, **steal ~20 %**, так что даже после починки канала
запас по CPU там небольшой.

**Что осталось (не блокирует работу):**
- Решить судьбу VPS2 `13.143.175.34` — канал дефектный, платить смысла нет (проверить, что на нём нет
  нужных сервисов: `amnezia-xray`, `amnezia-awg2`, reverse-tunnel).
- `awg0` на Pi без handshake — нужен ли как резерв (см. задачу 6 в `PLAN.md`).
- Проверить через сутки, что YouTube стабилен (нет обрывов) — при жалобах смотреть `journalctl -u xray-vless-tun`.
- Опционально: закрыть на Берлине панель `8868`/подписку `2096` наружу (сейчас открыты, нужны телефону).

**Архивный план (уже не актуален):**
- ~~A: перевести `vpn0` на VPS1 `31.77.132.132` (4–5 Мбит/с) — не понадобилось, Берлин даёт 40 Мбит/с.~~
- ~~B: брать новый VPS — не понадобилось, использован уже оплаченный Берлин.~~

**Проверка:** `curl -s --interface vpn0 https://api.ipify.org`, `ip route get 142.251.151.4`,
замер `curl -o /dev/null --interface vpn0 http://cachefly.cachefly.net/10mb.test` (ожидаем >300 КБ/с).


## Обновление 03.10.2026 (вечер): Telegram работает через малинку без прокси ✅

**Задача:** «хочу, чтобы тг работал через малинку без прокси».
**Причина (найдена и доказана):** ipset `vpn_domains` наполняется **из DNS-ответов**, а Telegram ходит
в свои DC по «зашитым» IP без DNS → в список не попадал → шёл напрямую в домашний провайдер, а тот
DC режет. `ipset test vpn_domains 149.154.167.51` → **NOT in set** (то же для `91.108.56.130`,
`91.108.4.1`, `95.161.76.100`) — обычный список доменов тут бессилен.

**Что сделано (малинка):**
1. `vpn0/static-cidrs.txt` — 8 агрегированных префиксов Telegram (AS62041/AS59930/AS44907/AS62014/AS211157):
   `91.105.192.0/23, 91.108.4.0/22, 91.108.8.0/21, 91.108.16.0/21, 91.108.56.0/22, 95.161.64.0/20,
   149.154.160.0/20, 185.76.151.0/24`.
2. `vpn0/install-static-split.sh` (+ `tgtest.sh`) — ipset `vpn_static` + MARK `0x1` в mangle
   PREROUTING/FORWARD/OUTPUT → `ip rule fwmark 0x1 lookup 100` (priority 4000) → `table 100 default dev vpn0`.
   Шлюз не трогаем: набор и правила отдельные, его `cleanup_policy_routing()` удаляет только `vpn_domains`.
3. Развёрнуто: `/etc/vpn-static-cidrs.txt`, `/usr/local/sbin/vpn-static-split.sh`,
   `/etc/systemd/system/vpn-static-split.service` (**enabled**, oneshot, `ExecStart=apply` / `ExecStop=off`).
   Копии исходников на малинке — `/home/buger68/dns-vpn/vpn0/`.
4. **Проверка A/B** (`sudo bash /home/buger68/dns-vpn/vpn0/tgtest.sh`, TCP/443 с малинки):
   метка вкл → 4/4 DC OK; метка выкл → 4/4 FAIL, контроль `1.1.1.1` OK; метка вкл снова → 4/4 OK.
   Счётчики `FORWARD/PREROUTING` растут (246 → 430 пакетов за 10 с) ⇒ клиентский трафик к DC уже идёт
   через малинку и метится (путь клиента рабочий).
5. **Устойчивость:** `systemctl stop` + `ipset destroy vpn_static` + `systemctl start` → набор (8) и правила
   восстанавливаются из `/etc/vpn-static-cidrs.txt` (отдельный ребут-тест не нужен).

**Эксплуатация:**
```bash
sudo /usr/local/sbin/vpn-static-split.sh status|apply|off
cd /home/buger68/dns-vpn/vpn0 && sudo ./install-static-split.sh install   # обновить файлы/юнит
journalctl -u vpn-static-split.service -n 10 --no-pager
```
Добавить ещё сервис: CIDR в `static-cidrs.txt` → `apply`. UDP (MTProto) закрывается тем же правилом (матч по dst).

**Грабли (проверено):**
- `ip rule` печатает метку как `fwmark 0x1` → сравнение с `0x01` не срабатывает (был
  `RTNETLINK answers: File exists` при каждом apply); в скрипте теперь нормализация `printf '0x%x'`.
- `iptables`/`ipset` на малинке — nft-бэкенд (правила видны и в `nft list ruleset`).
- Утилиты `conntrack` нет; для A/B всегда новое соединение (свой source-порт), иначе старая сессия исказит вывод.
- `ipset`/`iptables` отсутствуют в PATH у не-root ssh-сессий (`command -v` пусто) — смотреть абсолютные пути.

**Следующие шаги:**
1. Проверка с телефона (пользователь): Telegram (чат/медиа/звонки) через профиль AmneziaWG на малинку — без прокси.
2. При необходимости дописать в `static-cidrs.txt` другие сервисы, работающие «по IP» (WhatsApp/Signal/Meta).
3. Отложено: RU-egress VPS в РФ (Xray `geoip:ru → RU-VPS` + его IP в `/var/lib/ru-guard/allow4.txt`) — см. `ru-segment-guard/`.

## Обновление 03.10.2026: upstream переведён на VLESS (интерфейс `vpn0`) ✅
Пользователь: «надо переводить малинку, с возможностью выбора; UDP работает, но больше ничего;
купил новый VPS с VLESS».

### Что выяснилось про старый AWG-сервер `64.188.66.2`
* Ему **нельзя верить по handshake**: туннель поднимается (`latest handshake` свежий),
  но данные не ходят — `transfer: 21.9 KiB received, 12.67 GiB sent`, ICMP к `10.8.1.1`
  100 % потерь, `curl` через awg1 молчит. Это ровно то, что видел пользователь («UDP работает,
  а больше ничего»). TCP-часть IP с РФ при этом режется (22/443 filtered), с внешних узлов 443 открыт.
* Поэтому AWG оставлен как **вариант в списке** (для отката/когда сервер починят), а рабочим
  upstream'ом стал VLESS.

### Что сделано (малинка)
1. Новый VPS `13.143.175.34:443` (Frankfurt, AS219337 PLAY2GO - FZCO): VLESS + Reality,
   SNI `www.googletagmanager.com`, fp firefox, flow xtls-rprx-vision. TCP 443 с дома открыт,
   check-host OK (в т.ч. узел `ru1`). Ссылка — `vpn0/clients-local/pi-vless.txt`.
2. Поднят **внешний upstream** — tun-интерфейс **`vpn0`** (Xray: inbound `tun` → outbound `vless+reality`):
   * конфиг `/usr/local/etc/xray/vless-tun.json`, сервис `xray-vless-tun.service` (enabled, Restart=always);
   * установщик: `vpn0/install-vpn0.sh` (рендерит конфиг из `vless://`-ссылки, ставит сервис);
   * ключевое: в Xray-tun обязателен `gateway: ["10.99.0.1/30"]` (иначе нет IPv4-адреса и трафик
     не идёт) и **нельзя** задавать `autoSystemRoutingTable` (иначе Xray сам добавит маршруты);
     адрес `10.99.0.1/30` дополнительно ставится `ExecStartPost` (нужен для masquerade шлюза).
3. Шлюз научился работать с внешними upstream'ами (без `/etc/wireguard/<iface>.conf`):
   * `main.py`: если конфига нет, но интерфейс up — переключаемся без попытки «поднять» его как WG;
   * `wg_manager.available_upstreams()`: помечает такие интерфейсы `external: true` и берёт подписи
     из `UPSTREAM_EXTRA_FILE` (`/app/upstream-extra.json`: `VLESS (tun)`, `13.143.175.34:443`);
   * добавлен `POST /api/vpn/resync` + `resync_routes()` — пере-применение точечных маршрутов, когда
     внешний tun пересоздался (сервис Xray рестартовал) — это же дёргает `ExecStartPost` юнита;
   * `docker-compose.yml` (и на малинке, и в репо): `VPN_UPSTREAMS=wg0,awg1,vpn0`,
     `UPSTREAM_EXTRA_FILE`, монтирование `upstream-extra.json`.
4. Развёрнуто на малинке: файлы закопированы в контейнер (`docker cp` + `docker commit dns-vpn-gateway:awg`),
   бэкапы: образ `dns-vpn-gateway:pre-vpn0`, файлы/`compose` — `/home/buger68/dns-vpn.backup-vpn0-20261003-204344/`.
5. **Проверено сквозным тестом**: LAN-клиент → `1.1.1.1/cdn-cgi/trace` = `ip=13.143.175.34, loc=DE`;
   обычный трафик — по-прежнему домашний (`178.70.248.133`); DNS-гейтвей :5354 отвечает;
   `awg1` при этом не тронут. Переключение в обе стороны (`awg1 ⇄ vpn0`) мигрирует 1991–1995 маршрутов
   с 0 ошибок, `upstream.json` сохраняет выбор.

### Как переключать (выбор upstream)
```bash
# UI: http://192.168.0.99:3001 → вкладка 🔐 WireGuard → блок 🔀 Upstream → «Переключить»
# API:
curl -X POST -H 'Content-Type: application/json' -d '{"interface":"vpn0"}' http://192.168.0.99:3001/api/vpn/switch  # VLESS
curl -X POST -H 'Content-Type: application/json' -d '{"interface":"awg1"}' http://192.168.0.99:3001/api/vpn/switch  # AmneziaWG
curl -X POST http://192.168.0.99:3001/api/vpn/resync                                                              # пере-применить маршруты
ip route show table 100 | head -1      # куда смотрит default таблицы 100
ip route get 142.250.154.91            # управляемый IP -> dev vpn0 (или awg1)
```
**Сейчас upstream = `vpn0`** (`upstream.json` = `{"interface":"vpn0"}`).

### Откат (если что-то не так)
```bash
curl -X POST -H 'Content-Type: application/json' -d '{"interface":"awg1"}' http://192.168.0.99:3001/api/vpn/switch
# полностью убрать эксперимент: systemctl disable --now xray-vless-tun (интерфейс и маршруты уйдут),
# вернуть прежний образ/файлы: docker tag dns-vpn-gateway:pre-vpn0 ... см. docker-compose.yml и бэкап-каталог
```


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

### Актуальные факты (обновлено 03.10.2026)
- **Upstream сейчас: `vpn0` — VLESS+Reality `13.143.175.34:443`** (туннель поднимает
  `xray-vless-tun.service`, конфиг `/usr/local/etc/xray/vless-tun.json`, см. `vpn0/README.md`).
  Переключается в UI/API; альтернативы: `awg1` (AmneziaWG, `64.188.66.2:46914` — handshake есть,
  **данные не ходят**) и `wg0` (мёртвый, `77.110.107.208:63320`).
- **Домашний белый IP сменился: `178.70.248.133`** (был `92.100.102.161`) — записи в DNS на старый
  адрес мертвы (последствие для `dia/dia2.vezdenet.ru` и планов по `ha/nc`).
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
