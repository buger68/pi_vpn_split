# Multi-Upstream Failover Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Шлюз на малинке выбирает живой upstream из 4 кандидатов (`vpn0`, `vpn1`, `awg1`, `awg2`) за ~20–30 с, предпочитая VLESS→177, VLESS→13, AWG→177, AWG→13, и возвращается на приоритетный путь только после стабилизации.

**Architecture:** `FailoverController` в `failover.py` обобщается с пары `primary/secondary` на упорядоченный список `candidates`; каждый тик все кандидаты пробуются параллельно (существующий `Prober`), выбор — по приоритету и состоянию счётчиков; cooldown ограничивает только upgrade на приоритетный кандидат, не блокируя уход с мёртвого. На малинке добавляются `vpn1` (Xray tun VLESS→13.143.175.34:443) и `awg2` (AmneziaWG→13.143.175.34:42535), а главный поток `main.py` перестаёт блокироваться на `_refresh_all_managed()` перед стартом Flask.

**Tech Stack:** Python 3.12, Flask/web_ui, Xray (tun inbound), AmneziaWG userspace (`/opt/amneziawg`), systemd, Docker compose, unittest/pytest.

**Spec:** `pi_vpn_split/docs/superpowers/specs/2026-12-24-multi-upstream-failover-design.md`

## Global Constraints

- Python 3.12, без новых внешних зависимостей; тесты запускаются `python3 -m pytest tests -q` (все зелёные).
- Cooldown НИКОГДА не блокирует уход с мёртвого текущего интерфейса; только upgrade на более приоритетный, пока текущий здоров.
- `FAILOVER_UPSTREAMS` — порядок = приоритет (`vpn0,vpn1,awg1,awg2`); при отсутствии env — фолбэк на `FAILOVER_PRIMARY,FAILOVER_SECONDARY`.
- Внешние tun `vpn0`/`vpn1` из контейнера не стартуем (`WireGuardManager.start()` для них возвращает `(False, "Нет конфигурации...")` — это нормальный «не могу стартовать», не ошибка).
- Значения по умолчанию/в compose: `FAILOVER_INTERVAL=10`, `FAILOVER_FAIL_THRESHOLD=2`, `FAILOVER_OK_THRESHOLD=3`, `FAILOVER_COOLDOWN=180`, `FAILOVER_PROBE_TIMEOUT=3`, `FAILOVER_STARTUP_GRACE=60`.
- Совместимость: `/api/vpn/failover`, `/api/status`, `/api/vpn/upstreams` сохраняют старые поля.

## Review Focus

- Реальная конфигурация с 4 кандидатами, у которых часть интерфейсов не поднята (`vpn1`/`awg2` до создания) — проба не должна падать с исключением, а `start_iface` для tun не должен ломать цикл.
- `/api/vpn/failover` при `current`, не входящем в candidates (например ручной `wg0` из `VPN_UPSTREAMS`) — счётчики не должны залипать, switch не происходит.
- Параллельные пробы: один зависший probe (до timeout) не должен блокировать обработку остальных дольше общего таймаута.
- Ручной switch из UI (`POST /api/vpn/switch`) при активном upgrade-цикле — `note_manual_switch` игнорируется внутри авто-переключения (существующее свойство `_switching`).
- Рестарт контейнера: `upstream.json` сохраняет выбранный upstream; после старта `failover` не должен немедленно дёргать switch в grace-период.

---

### Task 1: Config, compose и подписи upstream'ов

**Files:**
- Modify: `config.py` (~строки 54–62 — failover-настройки)
- Modify: `docker-compose.yml` (env сервиса `dns-vpn-gateway`)
- Modify: `upstream-extra.json`
- Modify: `tests/test_compose_failover.py`
- Create: `tests/test_config_failover.py`

**Interfaces:**
- Produces: `config.FAILOVER_UPSTREAMS: list[str]` — упорядоченный список кандидатов; `config.FAILOVER_PRIMARY`, `config.FAILOVER_SECONDARY` остаются; новые дефолты `FAILOVER_INTERVAL=10`, `FAILOVER_FAIL_THRESHOLD=2`, `FAILOVER_OK_THRESHOLD=3`, `FAILOVER_COOLDOWN=180`, `FAILOVER_PROBE_TIMEOUT=3`.

- [ ] **Step 1: Failing tests**

`tests/test_config_failover.py`:
```python
import importlib, os, unittest

def load_config(env):
    saved = {k: os.environ.get(k) for k in env}
    os.environ.update(env)
    try:
        import config
        return importlib.reload(config)
    finally:
        for k, v in saved.items():
            if v is None: os.environ.pop(k, None)
            else: os.environ[k] = v

class TestFailoverUpstreamsConfig(unittest.TestCase):
    def test_default_from_primary_secondary(self):
        cfg = load_config({"FAILOVER_UPSTREAMS": None}) if False else None
        # без переменной: собрать через очистку FAILOVER_UPSTREAMS
        os.environ.pop("FAILOVER_UPSTREAMS", None)
        import config, importlib
        cfg = importlib.reload(config)
        self.assertEqual(cfg.FAILOVER_UPSTREAMS, ["vpn0", "awg1"])

    def test_explicit_list(self):
        cfg = load_config({"FAILOVER_UPSTREAMS": "vpn0, vpn1 ,awg1,awg2"})
        self.assertEqual(cfg.FAILOVER_UPSTREAMS, ["vpn0", "vpn1", "awg1", "awg2"])
        self.assertEqual(cfg.FAILOVER_INTERVAL, 10)
        self.assertEqual(cfg.FAILOVER_FAIL_THRESHOLD, 2)
        self.assertEqual(cfg.FAILOVER_OK_THRESHOLD, 3)
        self.assertEqual(cfg.FAILOVER_COOLDOWN, 180)
        self.assertEqual(cfg.FAILOVER_PROBE_TIMEOUT, 3)
```
(прим.: `load_config` с `None` достаточно заменить на `os.environ.pop` — в финальном тесте без `if False`).

`tests/test_compose_failover.py`: обновить `EXPECTED_ENV`:
```python
EXPECTED_ENV = {
    "FAILOVER_ENABLED": "1",
    "FAILOVER_PRIMARY": "vpn0",
    "FAILOVER_SECONDARY": "awg1",
    "FAILOVER_UPSTREAMS": "vpn0,vpn1,awg1,awg2",
    "FAILOVER_INTERVAL": "10",
    "FAILOVER_FAIL_THRESHOLD": "2",
    "FAILOVER_OK_THRESHOLD": "3",
    "FAILOVER_COOLDOWN": "180",
    "FAILOVER_PROBE_IP": "1.1.1.1",
    "FAILOVER_PROBE_PORT": "443",
    "FAILOVER_PROBE_TIMEOUT": "3",
    "FAILOVER_PROBE_TLS": "1",
    "FAILOVER_PROBE_MODE": "bind",
    "FAILOVER_STARTUP_GRACE": "60",
    "FAILOVER_DRY_RUN": "0",
}
```
и добавить тест `test_upstream_extra_has_vpn1_and_awg2`: `json.load` файла `upstream-extra.json`, проверить ключи `vpn1` и `awg2` и что у `vpn1.endpoint == "13.143.175.34:443"`, `awg2.endpoint == "13.143.175.34:42535"`.

- [ ] **Step 2: Run tests — fail**

Run: `cd /home/buger68/pythelm/pi_vpn_split && python3 -m pytest tests/test_config_failover.py tests/test_compose_failover.py -q`
Expected: FAIL (нет `FAILOVER_UPSTREAMS`, старые значения в compose).

- [ ] **Step 3: Implement**

- `config.py`: после `FAILOVER_PRIMARY/SECONDARY`:
```python
FAILOVER_UPSTREAMS = [x.strip() for x in os.getenv(
    "FAILOVER_UPSTREAMS", f"{FAILOVER_PRIMARY},{FAILOVER_SECONDARY}").split(",") if x.strip()]
```
новые дефолты `_env_int`: INTERVAL 10, FAIL_THRESHOLD 2, OK_THRESHOLD 3, COOLDOWN 180, PROBE_TIMEOUT 3.
- `docker-compose.yml`: `VPN_UPSTREAMS=wg0,awg1,vpn0,vpn1,awg2`; добавить `FAILOVER_UPSTREAMS=vpn0,vpn1,awg1,awg2`; выставить `FAILOVER_INTERVAL=10`, `FAILOVER_FAIL_THRESHOLD=2`, `FAILOVER_COOLDOWN=180`, `FAILOVER_PROBE_TIMEOUT=3` (OK_THRESHOLD и остальные оставить/проверить по EXPECTED_ENV).
- `upstream-extra.json`: добавить
```json
"vpn1": {"tool_label": "VLESS (tun)", "endpoint": "13.143.175.34:443",
  "note": "Xray VLESS+Reality (SNI www.googletagmanager.com, flow xtls-rprx-vision); tun vpn1 поднимает systemd-сервис xray-vless-tun-13",
  "hint": "sudo systemctl status xray-vless-tun-13"},
"awg2": {"tool_label": "AmneziaWG", "endpoint": "13.143.175.34:42535",
  "note": "AmneziaWG 3.1 до VPS 13.143.175.34:42535, конфиг /etc/wireguard/awg2.conf",
  "hint": "sudo systemctl status awg2"}
```

- [ ] **Step 4: Run tests — pass**

Run: `python3 -m pytest tests/test_config_failover.py tests/test_compose_failover.py -q` → PASS.

- [ ] **Step 5: Commit**

```bash
git add config.py docker-compose.yml upstream-extra.json tests/test_compose_failover.py tests/test_config_failover.py
git commit -m "feat(failover): config for 4 upstream candidates + vpn1/awg2 labels"
```

---

### Task 2: `FailoverController` на N кандидатов

**Files:**
- Modify: `failover.py` (класс `FailoverController`, `status()`)
- Modify: `tests/test_failover.py`
- Modify: `tests/test_failover_extra.py`

**Interfaces:**
- Consumes: `config.FAILOVER_UPSTREAMS` (default при `candidates=None` — `[primary, secondary]`), существующий `Prober`.
- Produces:
  - `FailoverController(..., candidates=None, primary=FAILOVER_PRIMARY, secondary=FAILOVER_SECONDARY, ...)`; `self.candidates: list[str]`, `self.primary = candidates[0]`, `self.secondary = candidates[1] if len>1 else None`.
  - `check_once() -> dict` с `action` ∈ {`candidate_ok`, `candidate_fail`, `failover:<name>`, `upgrade:<name>`, `cooldown`, `all_down`, `dry_run`, `switch_error`, `other`, `disabled`, `grace`, `busy`}, `switched: bool`; при switch — `target`, `cooldown_until`.
  - `status()` — старые ключи + `candidates`: список `{"name", "priority", "healthy", "ok_count", "fail_count", "last_probe": {"ok", "at"} | None}`.

- [ ] **Step 1: Failing tests (новые сценарии)**

В `tests/test_failover.py` (хелперы Env/Clock/make уже есть; `make` пробрасывает `candidates=[...]`):
```python
def test_dead_current_falls_to_first_healthy_by_priority(self):
    env = Env(current="vpn0"); clock = Clock()
    fo = make(env, clock, candidates=["vpn0", "vpn1", "awg1", "awg2"])
    env.probe_result.update({"vpn0": False, "vpn1": True, "awg1": True, "awg2": True})
    res = None
    for _ in range(2):  # fail_threshold=2
        res = fo.check_once()
    self.assertEqual(res["action"], "failover:vpn1")
    self.assertTrue(res["switched"]); self.assertEqual(env.current, "vpn1")

def test_falls_to_awg1_when_both_vless_dead(self):
    env = Env(current="vpn0"); clock = Clock()
    fo = make(env, clock, candidates=["vpn0", "vpn1", "awg1", "awg2"])
    env.probe_result.update({"vpn0": False, "vpn1": False, "awg1": True, "awg2": True})
    for _ in range(2): res = fo.check_once()
    self.assertEqual(env.current, "awg1")

def test_all_down_no_switch(self):
    env = Env(current="vpn0"); clock = Clock()
    fo = make(env, clock, candidates=["vpn0", "vpn1", "awg1", "awg2"])
    env.probe_result = {k: False for k in fo.candidates}
    for _ in range(4): res = fo.check_once()
    self.assertEqual(res["action"], "all_down")
    self.assertEqual(env.switch_calls, [])

def test_all_candidates_probed_each_tick(self):
    env = Env(current="vpn0"); clock = Clock()
    fo = make(env, clock, candidates=["vpn0", "vpn1", "awg1", "awg2"])
    fo.check_once()
    self.assertEqual(set(env.probe_calls), {"vpn0", "vpn1", "awg1", "awg2"})

def test_upgrade_after_ok_threshold_and_cooldown(self):
    env = Env(current="vpn1"); clock = Clock()
    env.state[COOLDOWN_KEY] = clock.t + 1000
    fo = make(env, clock, candidates=["vpn0", "vpn1", "awg1", "awg2"])
    env.probe_result.update({"vpn0": True, "vpn1": True})
    for _ in range(3):  # ok_threshold=3
        res = fo.check_once()
    self.assertEqual(res["action"], "cooldown")  # cooldown не пускает upgrade
    clock.advance(1001)
    res = fo.check_once()
    self.assertEqual(res["action"], "upgrade:vpn0")
    self.assertEqual(env.current, "vpn0")
```
Плюс: `env.probe_result` по умолчанию должен содержать True для всех кандидатов (обновить `Env.__init__`/`make`).

- [ ] **Step 2: Run — fail**

Run: `python3 -m pytest tests/test_failover.py -q -k "priority or both_vless_dead or all_down or probed_each or upgrade"` → FAIL.

- [ ] **Step 3: Implement `FailoverController` в `failover.py`**

- `__init__`: добавить `candidates=None`; `self.candidates = [c for c in (candidates or [primary, secondary]) if c]`; `self.primary/secondary` как в Interfaces; `self._cand_state = {n: {"ok_count": 0, "fail_count": 0, "last_ok": None, "last_at": 0.0} for n in self.candidates}`.
- `_probe_all()`: `ThreadPoolExecutor(max_workers=len(candidates))`, вызывать `self._safe_probe(n)` (try/except → False, log warning как сейчас), вернуть `{name: bool}` и текущее время.
- `check_once()`:
  1. `enabled`/`grace` → как сейчас.
  2. `current = get_current()`; если `current not in self.candidates` → `_reset_counters()`, `last_action="other"`, вернуть `{"action":"other","current":current,"switched":False}`.
  3. `now = clock(); results = _probe_all()`; для каждого кандидата: `ok` → `ok_count+=1, fail_count=0`, иначе `fail_count+=1, ok_count=0`; записать `last_ok`, `last_at=now`; `self._last_probe = {"interface": current, "ok": results.get(current, False), "at": now}`.
  4. Если `results[current]` истинно:
     - `idx = self.candidates.index(current)`;
     - `target = next((c for c in self.candidates[:idx] if state[c]["ok_count"] >= self.ok_threshold), None)`;
     - если `target`: `in_cooldown` → `last_action="cooldown"`, `{"action":"cooldown","switched":False}`; `dry_run` → `_do_switch(target, "dry_run")`; иначе `_do_switch(target, f"upgrade:{target}")`.
     - иначе `last_action="candidate_ok"`, `{"action":"candidate_ok","switched":False}`.
  5. Если `results[current]` ложно:
     - `state[current]["fail_count"] < fail_threshold` → `last_action="candidate_fail"`, `{"action":"candidate_fail","fail_count":..., "switched":False}`;
     - иначе выбрать `target` = первый кандидат в `self.candidates` кроме current с `results[c]` True;
     - если нет: recovery — для `name` в `[*alt_candidates, *( [current] if current.startswith("awg") else [] )]` вызвать `start_iface(name)` (если задан), игнорируя `(False, msg)` и исключения; если результат не False — повторно пробовать `_safe_probe(name)`; при ok выбрать этот `name` и обновить state (`last_ok=True`); stop on first success.
     - если `target` найден: если `dry_run` → `_do_switch(target, "dry_run")`, иначе `_do_switch(target, f"failover:{target}")` (cooldown НЕ проверяется);
     - иначе `last_action="all_down"`, `{"action":"all_down","switched":False}`.
- `_do_switch(target, action)`: как сейчас, но `action` параметр; в dry_run возвращает `{"action":"dry_run","target":target,"switched":False,"would_switch":True}`; при успехе `self._last_action = action`, `_last_switch`, cooldown, `_reset_counters()`; логи: для `upgrade:` — `возврат на %s (приоритетнее), cooldown до %.0f`, для `failover:` — `переключено на %s, cooldown до %.0f`.
- `note_manual_switch`: `_reset_counters()` по всем кандидатам; остальное как сейчас.
- `status()`: `cs = self._cand_state.get(current, {})`; `fail_count/ok_count` из `cs`; `primary_ok_count = self._cand_state.get(self.primary, {}).get("ok_count", 0)`; `state` = `primary`/`secondary`/`other` по позиции current; `candidates` = `[{"name": n, "priority": i, "healthy": s["last_ok"], "ok_count": s["ok_count"], "fail_count": s["fail_count"], "last_probe": ({"ok": s["last_ok"], "at": s["last_at"]} if s["last_ok"] is not None else None)} ...]`.
- Удалить `_check_primary/_check_secondary/_start_secondary`; существующие тесты обновить под новую семантику (действия `candidate_ok/candidate_fail/failover:<name>/upgrade:<name>/all_down`, `make(..., candidates=...)`; проверки `status()` — `primary/secondary` оставить).
- Параллельные пробы: тесты не должны полагаться на порядок `probe_calls`.

- [ ] **Step 4: Run — pass**

Run: `python3 -m pytest tests/test_failover.py tests/test_failover_extra.py -q` → PASS (все старые, адаптированные, + новые). Затем `python3 -m pytest tests -q` → PASS.

- [ ] **Step 5: Commit**

```bash
git add failover.py tests/test_failover.py tests/test_failover_extra.py
git commit -m "feat(failover): N-candidate failover with parallel probes and priority upgrades"
```

---

### Task 3: `main.py`: candidates в контроллер + быстрый старт веб-UI

**Files:**
- Modify: `main.py` (импорт `FAILOVER_UPSTREAMS`, создание `FailoverController`, блок `_refresh_all_managed`)

**Interfaces:**
- Consumes: `config.FAILOVER_UPSTREAMS`; `FailoverController(candidates=...)` из Task 2.
- Produces: при старте `main()` failover получает `candidates=[c for c in FAILOVER_UPSTREAMS if c in VPN_UPSTREAMS]` (если <2 — failover отключён с сообщением в лог); веб-интерфейс на 3001 поднимается сразу, ре-резолвинг 77 доменов идёт фоновым daemon-потоком.

- [ ] **Step 1: Реализовать (без новых unit-тестов; проверка — существующий `pytest tests -q` + импорт)**

- В `main.py` импортировать `FAILOVER_UPSTREAMS`.
- Заменить три `if/elif` проверки `FAILOVER_PRIMARY/SECONDARY` на:
```python
failover_candidates = [c for c in FAILOVER_UPSTREAMS if c in VPN_UPSTREAMS]
if FAILOVER_ENABLED and len(failover_candidates) >= 2:
    ...
    failover = FailoverController(candidates=failover_candidates, primary=failover_candidates[0],
                                  secondary=failover_candidates[1], ...остальные аргументы как сейчас...)
    _failover = failover
else:
    print(f"[MAIN] Failover выключен: кандидатов < 2 ({failover_candidates})")
```
- Блок первого ре-резолвинга:
```python
dns_thread = threading.Thread(target=dns.start, daemon=True)
dns_thread.start()

def initial_refresh():
    time.sleep(2)
    print("[MAIN] Первоначальный ре-резолвинг доменов...")
    try:
        dns._refresh_all_managed()
    except Exception as e:
        print(f"[MAIN] Ошибка при первом ре-резолвинге: {e}")

threading.Thread(target=initial_refresh, daemon=True, name="initial-refresh").start()
```
убрать `time.sleep(2)` из основного потока; `web_app.run(...)` должен вызываться сразу после запуска потока.

- [ ] **Step 2: Проверить**

Run: `python3 -m pytest tests -q` (должно быть зелёное) и
`python3 -c "import ast; ast.parse(open('main.py').read()); print('ok')"`.

- [ ] **Step 3: Commit**

```bash
git add main.py
git commit -m "feat(gateway): multi-candidates failover wiring + non-blocking startup refresh"
```

---

### Task 4: Артефакты vpn1/awg2 в репозитории

**Files:**
- Create: `vpn1/xray-vless-tun-13.json.template`
- Create: `vpn1/xray-vless-tun-13.service`
- Create: `awg2.conf.example`
- Modify: `vpn0/README.md` (или `README.md`) — раздел про vpn1/awg2 (коротко)

**Interfaces:**
- Produces: шаблоны для ручного развёртывания на Pi (используются в Task 5); секреты (id/privateKey/PresharedKey) в шаблоне — плейсхолдеры `__CLIENT_ID__`, `__AWG2_PRIVATE_KEY__`, `__AWG2_PSK__`.

- [ ] **Step 1: Создать файлы**

`vpn1/xray-vless-tun-13.json.template`: как `vpn0/xray-vless-tun.json.template`, tun `name: "vpn1"`, `gateway: ["10.99.0.5/30"]`, outbound `address: "13.143.175.34"`, `port: 443`, `realitySettings`: `serverName: "www.googletagmanager.com"`, `publicKey: "Wk5AUdNVchwEhGD6wMW0tvXbwz4G2EkctvIfZOjgqS8"`, `shortId: "5b52825915d734ac"`, `fingerprint: "firefox"`, `id: "__CLIENT_ID__"`, `flow: "xtls-rprx-vision"`.

`vpn1/xray-vless-tun-13.service`: копия `vpn0/xray-vless-tun.service`, заменено: `vpn0`→`vpn1`, `10.99.0.1/30`→`10.99.0.5/30`, `vless-tun.json`→`vless-tun-13.json`, `"interface":"vpn0"`→`"interface":"vpn1"`, описание/документация пути.

`awg2.conf.example`: параметры как `awg1.conf.example`, но `Address = 10.8.1.11/32`, `MTU = 1408`, `Endpoint = 13.143.175.34:42535`, `PublicKey = ZOOh8/OULPB1pqiOkgosC2ydy7ZGma4LFIYfV1gJe2E=`, `PrivateKey = __AWG2_PRIVATE_KEY__`, `PresharedKey = __AWG2_PSK__`, `Table = off`; обфускация из inbound 4 (Jc=4, Jmin=10, Jmax=50, S1–S4=12, H1–H4=1..4, HeaderProtectionKey `R5A8h3yONkgrIagPvGkhL5Ckt8oal+lC640jP3Z2994=`, RekeyAfterTime=100-120, RekeyTimeout=3-7, RejectAfterTime=150-180, KeepaliveTimeout=5-15, MaxHandshakeAttempts=15-20, RandomTrailers=on, DisableCookies=on).

- [ ] **Step 2: Проверить**

Run: `python3 -m json.tool vpn1/xray-vless-tun-13.json.template >/dev/null` (после подстановки-заглушки `__CLIENT_ID__` → любой uuid; или просто проверить, что файл валидный JSON) и `python3 -m pytest tests -q`.

- [ ] **Step 3: Commit**

```bash
git add vpn1 awg2.conf.example
git commit -m "docs(vpn): templates for vpn1 (VLESS→13) and awg2 (AWG→13)"
```

---

### Task 5: Раскатка на малинке и приёмка (ops)

**Files (на Pi):**
- Create: `/usr/local/etc/xray/vless-tun-13.json`, `/etc/systemd/system/xray-vless-tun-13.service`, `/etc/wireguard/awg2.conf`, `/etc/systemd/system/awg2.service`
- Modify: `/home/buger68/dns_vpn_gateway/{failover.py,config.py,main.py,docker-compose.yml,upstream-extra.json}`
- Backup: `/home/buger68/dns_vpn_gateway/*.bak-20261226`

**Interfaces:**
- Consumes: шаблоны Task 4, панель 177 (master, node id=1: inbound 3 VLESS на 13, inbound 4 AWG на 13), `Dockerfile.incr`.

- [ ] **Step 1: Клиенты в панели 177** (API с токеном `/root/.xui-api-token.opencode-nodes`):
  - создать на inbound 3 (node) клиента `pi-vpn1` (flow `xtls-rprx-vision`, enable) → получить UUID;
  - создать на inbound 4 (node) клиента `pi-awg2`: сгенерировать ключи локально (`/tmp/awgtools/.../awg genkey/pubkey`), `allowedIPs: ["10.8.1.11/32"]`, `preSharedKey` random base64(32), enable;
  - проверить, что клиенты появились в настройках inbound'ов на 13.

- [ ] **Step 2: Интерфейсы на Pi**:
  - `vless-tun-13.json` (из шаблона, подставить UUID `pi-vpn1`), unit `xray-vless-tun-13.service` → `systemctl daemon-reload && systemctl enable --now xray-vless-tun-13`; проверить `ip link show vpn1`, `curl --interface vpn1 https://ifconfig.me/ip` = `13.143.175.34`.
  - `awg2.conf` (из шаблона, подставить ключ/PSK `pi-awg2`), unit `awg2.service` → `enable --now`; `sudo awg show awg2` handshake ok, `curl --interface awg2 https://ifconfig.me/ip` = `13.143.175.34`.

- [ ] **Step 3: Деплой шлюза**: бэкапы → синк файлов из репо (`pi_vpn_split`) в `/home/buger68/dns_vpn_gateway/` → `docker build -f Dockerfile.incr -t dns_vpn_gateway-dns-vpn-gateway:latest .` → `docker compose up -d --no-deps --force-recreate dns-vpn-gateway` → дождаться 3001 (должен подняться быстро, без 2-мин задержки) → `/api/status` показывает `upstreams` с 4+ интерфейсами, `/api/vpn/failover` содержит `candidates` из 4.

- [ ] **Step 4: Живые тесты переключения (с возвратом)**:
  1. `systemctl stop xray-vless-tun` (vpn0 мёртв) → в течение ≤30 с `current = vpn1`, `table 100 → vpn1`, egress через контейнер прокси = `13.143.175.34`; `systemctl start xray-vless-tun` → вернуть vpn0 (после ok_threshold+cooldown).
  2. Остановить оба tun (`vpn0` и `vpn1`) → ≤30 с `current = awg1` (или `awg2` — egress `177.3.221.161`), поднять обратно.
  3. Убедиться: `vpn0` приоритетнее `vpn1` (при обоих живых и истёкшем cooldown возвращается на `vpn0`).
  4. Проверить, что `tg-ws-proxy-public` egress / `/api/status` / DNS-резолвинг не сломаны; состояние вернуть как в начале (`vpn0` если жив).
- [ ] **Step 5: Документация**: обновить `pi_vpn_split/CONTINUE_PROMPT.md` и `PLAN.md` (что развёрнуто, значения env, как откатить), коммит.

---

## Self-review (заполняется после написания)

- Spec coverage: config/compose (Task 1), N-кандидатный контроллер+status (Task 2), main/быстрый старт (Task 3), артефакты vpn1/awg2 (Task 4), раскатка/приёмка (Task 5) — все разделы дизайна покрыты.
- Action-имена унифицированы: `candidate_ok`, `candidate_fail`, `failover:<name>`, `upgrade:<name>`, `all_down`, `cooldown`, `dry_run`, `switch_error`, `other`, `disabled`, `grace`.
- `primary_ok_count` определён как `ok_count` первого кандидата — фиксировано в Task 2.
