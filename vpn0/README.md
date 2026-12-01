# vpn0 — VLESS (Xray + Reality) как внешний upstream шлюза малинки

Третий вариант upstream'а для `dns-vpn-gateway` (кроме `wg0` и `awg1`): tun-интерфейс
`vpn0`, который поднимает Xray (inbound `tun`, outbound `vless` + `reality`).
Шлюз им **не управляет** (нет `/etc/wireguard/vpn0.conf`) — только маршрутизирует
и позволяет переключаться на него из UI.

```
LAN-клиенты → ipset/mark → таблица 100 → vpn0 (tun) → Xray → VLESS+Reality → VPS → интернет
```

## Установка (на малинке, root)

```bash
cd /home/buger68/dns-vpn/vpn0
./install-vpn0.sh                          # ссылка из clients-local/pi-vless.txt
./install-vpn0.sh 'vless://UUID@HOST:443?...#name'
```
Скрипт рендерит `/usr/local/etc/xray/vless-tun.json`, ставит
`/etc/systemd/system/xray-vless-tun.service`, поднимает `vpn0` и проверяет трафик
(`ip route add 1.1.1.1/32 dev vpn0` → `curl https://1.1.1.1/cdn-cgi/trace` = IP VPS).

## Выбор upstream в шлюзе

* В `docker-compose.yml` у контейнера `dns-vpn-gateway`:
  `VPN_UPSTREAMS=wg0,awg1,vpn0` и монтирование `./upstream-extra.json:/app/upstream-extra.json`
  (подписи: `VLESS (tun)`, `177.3.221.161:443`).
* UI: `http://192.168.0.99:3001` → вкладка 🔐 WireGuard → блок 🔀 Upstream → «Переключить».
* API:
  ```bash
  curl -X POST -H 'Content-Type: application/json' -d '{"interface":"vpn0"}' \
       http://192.168.0.99:3001/api/vpn/switch     # переключить на VLESS
  curl -X POST -H 'Content-Type: application/json' -d '{"interface":"awg1"}' \
       http://192.168.0.99:3001/api/vpn/switch     # вернуться на AmneziaWG
  curl -X POST http://192.168.0.99:3001/api/vpn/resync   # пере-применить маршруты (тот же upstream)
  ```

## Грабли (проверено на живом стенде)

1. У Xray-tun **обязательно** поле `gateway` (`10.99.0.1/30`) — иначе интерфейс поднимается
   без IPv4-адреса, и трафик через него не идёт. Адрес всё равно ставится `ExecStartPost`
   (нужен для NAT/masquerade шлюза).
2. `autoSystemRoutingTable` **не задавать** — иначе Xray сам добавит маршруты и сломает split.
   Проверка: `ip route show | wc -l` до/после старта сервиса не должен меняться.
3. При рестарте сервиса tun пересоздаётся и маршруты в ядре исчезают → `ExecStartPost`
   дёргает `/api/vpn/resync`, если шлюз сейчас работает через `vpn0`.
4. Маршруты к самому VPS (`177.3.221.161`) должны идти напрямую (`eth0`) — интерфейс
   tun в ipset `vpn_domains` не попадает, петли нет.
5. Конфиг с реальным UUID/ключами — в `clients-local/` (в git не попадает).

## Split по IP (`static-cidrs.txt` + `install-static-split.sh`) — Telegram без прокси

Зачем: шлюз наполняет `vpn_domains` **из DNS-ответов**, а Telegram ходит в свои DC по «зашитому» IP
**без DNS** → в набор не попадает → идёт напрямую в домашний провайдер, а он DC режет.
Поэтому сети таких сервисов прописаны статически в `static-cidrs.txt` (сейчас — 8 агрегированных
префиксов Telegram по AS62041/AS59930/AS44907/AS62014/AS211157).

Механика (тот же путь, что у доменов, только набор отдельный):

```
dst ∈ ipset vpn_static → mangle PREROUTING/FORWARD/OUTPUT MARK 0x1
   → ip rule: fwmark 0x1 lookup 100 → таблица 100 → default dev vpn0 (Xray) → VPS
```

Установка/эксплуатация (на малинке, root):

```bash
cd /home/buger68/dns-vpn/vpn0
sudo ./install-static-split.sh install      # файл → /etc/vpn-static-cidrs.txt, скрипт → /usr/local/sbin, unit, apply
sudo ./install-static-split.sh status       # набор, правила со счётчиками, таблица 100, живой маршрут
sudo ./install-static-split.sh apply        # пере-применить (идемпотентно; то же делает unit при загрузке)
sudo ./install-static-split.sh off          # снять наши правила
sudo bash tgtest.sh                         # A/B-проверка: TCP 443 до DC Telegram + контроль 1.1.1.1
```

Добавить ещё сервис (WhatsApp/Signal/…): дописать CIDR в `static-cidrs.txt` → `sudo ./install-static-split.sh apply`.

Грабли (проверено):
1. Один элемент набора = префикс (`hash:net`), в `vpn_domains` шлюза элементы — хосты `/32`; наборы не пересекаются.
2. Переключение upstream в UI (`vpn0 ⇄ awg1`) переносит и наш трафик: меняется только `default` таблицы 100
   (`switch_interface()` делает `ip route replace default … table 100`).
3. `ip rule` печатает метку без ведущих нулей (`fwmark 0x1`), поэтому в скрипте грепаем обе формы
   (`0x01` и `0x1`) — иначе `ip rule add` падает с `RTNETLINK answers: File exists`.
4. `iptables`/`ipset` на малинке — это nft-бэкенд: правила видны и в `iptables -t mangle -S`, и в `nft list ruleset`.
5. `conntrack`-утилиты нет; для A/B-тестов соединения делаются с новым source-портом (`bash /dev/tcp`),
   иначе «застрявшая» сессия исказит результат.

