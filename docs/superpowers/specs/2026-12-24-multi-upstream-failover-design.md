# Мульти-upstream failover для VPN-шлюза на малинке (vpn0, vpn1, awg1, awg2)

Дата: 2026-12-24

## Зачем

Домашний аплинк (Ростелеком) периодически «чёрной дырой» режет TCP-payload к отдельным
зарубежным IP (наблюдалось для `177.3.221.161`: 23.10, 01.12, 13.12, 18.12, 24.12) на
минуты–десятки минут; UDP при этом проходит, но AmneziaWG бывает с потерями 60–95% и
скорость падает до 0.1–1.4 МБ/с. Сейчас шлюз умеет переключаться только в паре
`vpn0 (VLESS→177) ↔ awg1 (AWG→177)`, а при окне на 177 остаётся один медленный путь.

С 24.12.2026 есть второй VPS `13.143.175.34` (Франкфурт), подключённый нодой к 3x-ui
на 177. На нём подняты VLESS+REALITY :443 и AmneziaWG :42535 — это второй независимый
IP/путь. Цель — использовать оба VPS и оба транспорта, чтобы переживать DPI-окна и
деградацию UDP без ручного вмешательства.

## Цели / не-цели

**Цели**
- 4 независимых upstream'а на шлюзе: `vpn0` (VLESS→177), `vpn1` (VLESS→13),
  `awg1` (AWG→177), `awg2` (AWG→13), в порядке приоритета `vpn0 > vpn1 > awg1 > awg2`.
- Переключение с мёртвого текущего пути на первый живой по приоритету за ~20–30 с
  (сейчас до ~90 с).
- Возврат на более приоритетный путь только после стабильности (N успешных проб
  подряд) и по истечении cooldown — без флаппинга.
- Cooldown не блокирует уход с мёртвого текущего интерфейса (уже исправлено 24.12).
- Сохранить текущий API `/api/vpn/failover`, `/api/status`, `/api/vpn/upstreams` и
  веб-интерфейс (старые поля дополняются, не ломаются).

**Не-цели**
- CDN / RU-entry / xhttp+TLS через домен (вариант 2 — отдельным решением позже).
- Изменение DNS-split логики, списков доменов, статических маршрутов, AdGuard.
- Изменение VPS-панели, кроме создания двух клиентов для Pi.

## Архитектура (как есть и что добавляем)

```
                 ┌─ vpn0  Xray tun VLESS→177.3.221.161:443  (xray-vless-tun.service)
LAN/DNS-шлюз ────┼─ vpn1  Xray tun VLESS→13.143.175.34:443 (xray-vless-tun-13.service)  [новый]
(dns-vpn-gateway)├─ awg1  AmneziaWG →177.3.221.161:46915   (awg1.service)
                 └─ awg2  AmneziaWG →13.143.175.34:42535    (awg2.service)              [новый]
```

### 1. VPS / панель (177 = master, 13 = node id=1)

Создать в панели двух клиентов для малинки:
- на node inbound 3 (`vps13-vless-443`): клиент `pi-vpn1`, flow `xtls-rprx-vision` — UUID
  для `vpn1`;
- на node inbound 4 (`vps13-awg-42535`): клиент `pi-awg2`, `allowedIPs 10.8.1.11/32` —
  ключи/PSK для `awg2`.

Ключи/параметры берутся из панели (как для существующих `py-pi`/`pi-awg` на 177).

### 2. Малинка: интерфейсы

- `/usr/local/etc/xray/vless-tun-13.json` — копия `vless-tun.json` с outbound на
  `13.143.175.34:443` (REALITY: SNI `www.googletagmanager.com`, pbk/sid из inbound 3) и
  tun `vpn1`, gateway `10.99.0.5/30`.
- `/etc/systemd/system/xray-vless-tun-13.service` (`enabled`): `xray run -c ...`;
  ExecStartPost ждёт `vpn1`, ставит `10.99.0.5/30`, поднимает; ресинк только если
  текущий upstream = `vpn1`; ExecStop удаляет `vpn1`.
- `/etc/wireguard/awg2.conf` + `/etc/systemd/system/awg2.service` (`enabled`) — по
  образцу `awg1` (userspace `/opt/amneziawg`, `Table = off`), Endpoint
  `13.143.175.34:42535`, параметры обфускации и ключ из node inbound 4.
- `/home/buger68/dns_vpn_gateway/upstream-extra.json`: добавить описания `vpn1`, `awg2`.

### 3. Конфиг шлюза (docker-compose env)

- `VPN_UPSTREAMS=wg0,awg1,vpn0,vpn1,awg2`
- `FAILOVER_UPSTREAMS=vpn0,vpn1,awg1,awg2` (новый; порядок = приоритет)
- `FAILOVER_INTERVAL=10`, `FAILOVER_FAIL_THRESHOLD=2`, `FAILOVER_OK_THRESHOLD=3`,
  `FAILOVER_COOLDOWN=180`, `FAILOVER_PROBE_TIMEOUT=3`
- обратная совместимость: если `FAILOVER_UPSTREAMS` не задан — список собирается из
  `FAILOVER_PRIMARY,FAILOVER_SECONDARY` (старые env продолжают работать).

### 4. Логика `failover.py` (обобщение пары до списка кандидатов)

`FailoverController` принимает `candidates: list[str]` (вместо primary/secondary;
старые параметры `primary/secondary` мапятся в `candidates` для совместимости).

Каждые `interval` секунд:
1. **Проба всех кандидатов параллельно** (существующий `Prober`: TLS-handshake в
   сокете с `SO_BINDTODEVICE`, timeout 3 с). Хранить по каждому: `last_ok`, счётчики
   `ok_count` (подряд успешных) и `fail_count` (подряд неудачных).
2. Определить `current = get_current()`.
3. **Если current здоров**:
   - `fail_count[current]=0`, `ok_count` растёт;
   - ищем кандидата с более высоким приоритетом (левее в списке), у которого
     `ok_count >= ok_threshold`; если найден и cooldown истёк — переключаемся на него
     (upgrade). Иначе остаёмся.
4. **Если current мёртв**:
   - `fail_count[current]++`, `ok_count[current]=0`;
   - если `fail_count >= fail_threshold`: выбираем первого здорового по приоритету среди
     остальных; **здоровый здесь = последняя проба ok** (ok_threshold и cooldown на уходе с
     мёртвого не требуются: быстрый уход важнее антифлаппинга; от флаппинга защищает
     fail_threshold=2 и последующий cooldown на возврат);
   - если здоровых нет: для кандидатов, у которых есть конфиг (`/etc/wireguard/<iface>.conf`,
     т.е. `awg1`/`awg2`, а не внешние tun `vpn0`/`vpn1`) вызываем `start_iface` по порядку и
     перепроверяем пробой; внешние tun не стартуем из контейнера — их поднимают свои
     systemd-юниты (`Restart=always`), для них кандидат считается здоровым только по пробе;
     если и это не помогло — `all_down`, остаёмся, ретрай на следующем тике;
     если current сам `awg*` и все альтернативы мертвы — также пробуем `start_iface(current)`
     и перепроверяем;
   - если нашли здорового — switch (cooldown НЕ блокирует); если нет — `all_down`, остаёмся
     (ретрай на следующем тике);
   - если `fail_count < fail_threshold` — ждём.
5. Cooldown (`cooldown_until` в `upstream.json`) ставится при каждом switch; блокирует
   только **upgrade** на более приоритетный кандидат, пока текущий здоров.
6. `dry_run`: пробы и выбор выполняются, side effects (`start_iface`, `switch_fn`) — нет.

`status()` сохраняет прежние ключи (`primary`, `secondary`, `current`, `state`,
`fail_count`, `ok_count`, `last_action`, `last_probe`, `last_switch`, ...) + добавляет
`candidates: [{name, priority, healthy, ok_count, fail_count, last_probe}]`.
Точная карта старых полей (для UI/тестов):
- `primary = candidates[0]`, `secondary = candidates[1]` (если кандидатов меньше — `None`);
- `state`: `"primary"` если current == candidates[0], `"secondary"` если current ==
  candidates[1], иначе `"other"` (для `awg2` и любых не первых двух);
- `fail_count` / `ok_count` / `primary_ok_count` — зеркало счётчиков текущего кандидата
  (для `current`, не входящего в список — нули);
- `last_probe` — `{interface, ok, at}` последней пробы **текущего** кандидата (или
  последней выполненной пробы, если current не из списка); у `candidates[].last_probe` —
  `{ok, at}`.
- `last_action` — строка действия последнего тика (`candidate_ok`/`failover:<name>`/
  `upgrade:<name>`/`all_down`/`cooldown`/`dry_run`/...); старые значения для пары
  сохраняем по смыслу (`switch:<target>` для фактического переключения).

### 5. Тесты

- Обновить существующие unit-тесты `pi_vpn_split/tests/test_failover*.py` под
  candidates (сценарии пар сохраняются как частный случай списка из 2).
- Новые тесты:
  - current (vpn0) мёртв, cooldown активен → уход на vpn1 (первый здоровый по приоритету);
  - vpn0 мёртв и vpn1 мёртв → уход на awg1;
  - vpn0 умер, vpn1 здоров, awg1 здоров → выбирается vpn1 (приоритет VLESS);
  - текущий vpn1 здоров, vpn0 восстановился: пока cooldown — остаёмся на vpn1; после
    cooldown и ok_threshold — upgrade на vpn0;
  - все мертвы → `all_down`, без switch;
  - `dry_run` не вызывает `start_iface`/`switch_fn`;
  - обратная совместимость env `FAILOVER_PRIMARY/SECONDARY`.
- `pytest tests -q` — всё зелёное.

### 6. Проверка на Pi (приёмка)

1. Все 4 интерфейса подняты: `vpn0`, `vpn1`, `awg1`, `awg2`; egress через каждый =
   `177.3.221.161` / `13.143.175.34` соответственно.
2. Живой тест переключений (кратковременно, с возвратом):
   - `systemctl stop xray-vless-tun` → в течение ≤30 с upstream = `vpn1` (egress 13);
   - `systemctl stop xray-vless-tun-13` (оба VLESS мертвы) → ≤30 с upstream = `awg1`;
   - вернуть сервисы → через ok_threshold+cooldown возврат на `vpn0`.
3. `upstream.json`, table 100, nft NAT/MSS, tgproxy egress, `/api/status`,
   `/api/vpn/failover` корректны на каждом шаге.
4. `dns._refresh_all_managed()` после рестарта — как раньше (первый ответ веб-UI ~1.5–2 мин).

### 7. Откат

- Бэкапы: `/home/buger68/dns_vpn_gateway/{failover.py,config.py,docker-compose.yml,upstream-extra.json}.bak-20261224`.
- Выключить/удалить `xray-vless-tun-13.service`, `awg2.service`, `/etc/wireguard/awg2.conf`,
  `/usr/local/etc/xray/vless-tun-13.json`; вернуть env `VPN_UPSTREAMS`/`FAILOVER_*` и
  код из бэкапов; пересобрать `Dockerfile.incr` и пересоздать контейнер.
- Клиенты `pi-vpn1`/`pi-awg2` на 13 (панель) — опционально оставить/удалить.

## Остаётся на реализацию

- Точные значения cooldown/порогов (180 с, 2×10 с, 3×10 с) — стартовые, можно подстроить
  по логам после первых суток.
- Если обе VLESS-ветки и оба AWG одновременно деградируют — это уже к варианту 2
  (RU-entry / TLS-домен), вне этого документа.
