import json
import os
import subprocess
import shutil

from config import IFACE_DIR, VPN_TYPE, UPSTREAM_EXTRA_FILE

# Где искать бинарники: AmneziaWG (amneziawg-tools) ставится в /usr/local/bin, WireGuard — в /usr/bin.
# /opt/amneziawg — смонтированные с хоста (Pi, aarch64) бинарники amneziawg-go/awg/awg-quick.
AWG_BIN_DIRS = ["/opt/amneziawg", "/usr/local/bin", "/usr/bin", "/usr/sbin"]
WG_BIN_DIRS = ["/usr/bin", "/usr/sbin", "/usr/local/bin"]

# Параметры, по которым в конфиге узнаётся AmneziaWG (обфускация)
AWG_KEYS = ("Jc", "Jmin", "Jmax", "S1", "S2", "S3", "S4", "H1", "H2", "H3", "H4", "I1", "I2", "I3", "I4", "I5")


def _find_binary(name, dirs):
    for d in dirs:
        p = os.path.join(d, name)
        if os.path.isfile(p) and os.access(p, os.X_OK):
            return p
    return shutil.which(name)


def config_looks_like_awg(path: str) -> bool:
    """По конфигу определяем, AmneziaWG это или обычный WireGuard."""
    try:
        with open(path, "r") as f:
            for line in f:
                key = line.split("=", 1)[0].strip()
                if key in AWG_KEYS:
                    return True
    except (IOError, OSError):
        pass
    return False


def detect_tool(interface: str) -> str:
    """Возвращает "awg" или "wg" для данного интерфейса."""
    if VPN_TYPE in ("awg", "wg"):
        return VPN_TYPE
    if interface.lower().startswith(("awg", "amnezia")):
        return "awg"
    cfg = os.path.join(IFACE_DIR, f"{interface}.conf")
    if config_looks_like_awg(cfg):
        return "awg"
    # если интерфейс уже поднят как awg (виден awg show), тоже awg
    awg = _find_binary("awg", AWG_BIN_DIRS)
    if awg and interface:
        try:
            r = subprocess.run([awg, "show", interface], capture_output=True, text=True, timeout=5)
            if r.returncode == 0:
                return "awg"
        except Exception:
            pass
    return "wg"


class WireGuardManager:
    """Управление туннелем: конфиг, старт/стоп, статус (WireGuard ИЛИ AmneziaWG).

    Имя класса оставлено для совместимости с web_ui/main.
    """

    def __init__(self, interface="wg0", tool=None):
        self.interface = interface
        self.tool = (tool or detect_tool(interface)).lower()
        self.config_path = os.path.join(IFACE_DIR, f"{interface}.conf")
        if self.tool == "awg":
            self.show_bin = _find_binary("awg", AWG_BIN_DIRS) or "awg"
            self.quick_bin = _find_binary("awg-quick", AWG_BIN_DIRS) or "awg-quick"
            self.userspace_bin = _find_binary("amneziawg-go", AWG_BIN_DIRS) or "amneziawg-go"
        else:
            self.show_bin = _find_binary("wg", WG_BIN_DIRS) or "wg"
            self.quick_bin = _find_binary("wg-quick", WG_BIN_DIRS) or "wg-quick"
            self.userspace_bin = _find_binary("wireguard-go", WG_BIN_DIRS) or "wireguard-go"

    # ---------- служебное ----------
    def _run(self, cmd: list, timeout=20, check=True) -> tuple:
        """Выполнить команду. `check` принимается для совместимости (rc возвращается всегда)."""
        env = dict(os.environ)
        # awg-quick (userspace) ищет реализацию в PATH; /opt/amneziawg — монтирование с хоста
        env["PATH"] = "/opt/amneziawg:/usr/local/bin:" + env.get("PATH", "/usr/bin:/bin")
        try:
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env)
            return result.stdout, result.stderr, result.returncode
        except subprocess.TimeoutExpired:
            return "", "Timeout", -1
        except FileNotFoundError:
            return "", "Command not found", -2

    @property
    def tool_label(self) -> str:
        return "AmneziaWG" if self.tool == "awg" else "WireGuard"

    # ---------- конфиг ----------
    def has_config(self) -> bool:
        return os.path.exists(self.config_path)

    def get_config(self) -> str:
        if self.has_config():
            try:
                with open(self.config_path, "r") as f:
                    return f.read()
            except IOError as e:
                return f"# Ошибка чтения: {e}"
        return "# Конфиг не найден"

    def save_config(self, content: str) -> tuple:
        os.makedirs(IFACE_DIR, exist_ok=True)
        if "[Interface]" not in content:
            return False, "Конфиг должен содержать секцию [Interface]"
        if "PrivateKey" not in content:
            return False, "В секции [Interface] должен быть PrivateKey"
        try:
            with open(self.config_path, "w") as f:
                f.write(content)
            os.chmod(self.config_path, 0o600)
            # тип мог измениться (прислали AWG-конфиг) — пере-определяем
            self.tool = detect_tool(self.interface)
            return True, None
        except IOError as e:
            return False, f"Ошибка записи: {e}"

    # ---------- статус ----------
    def get_status(self) -> dict:
        stdout, stderr, rc = self._run(["ip", "link", "show", self.interface])
        if rc != 0:
            return {"up": False, "has_config": self.has_config(), "interface": self.interface,
                    "tool": self.tool, "tool_label": self.tool_label,
                    "error": "Интерфейс не найден", "detail": {}, "routes": [], "routes_count": 0}
        is_up = "state UP" in stdout or "state UNKNOWN" in stdout
        detail = {}
        wg_out, wg_err, wg_rc = self._run([self.show_bin, "show", self.interface])
        if wg_rc == 0:
            for line in wg_out.splitlines():
                if ":" in line:
                    key, val = line.split(":", 1)
                    detail[key.strip()] = val.strip()
                elif "peer" in line.lower():
                    peer = line.split()[-1] if line.split() else ""
                    detail.setdefault("peers", []).append({"public_key": peer})
        route_out, _, _ = self._run(["ip", "route", "show", "dev", self.interface])
        routes = []
        default_via_wg = False
        for line in route_out.splitlines():
            routes.append(line)
            if line.startswith("default"):
                default_via_wg = True
        return {
            "up": is_up,
            "has_config": self.has_config(),
            "interface": self.interface,
            "tool": self.tool,
            "tool_label": self.tool_label,
            "detail": detail,
            "routes": routes,
            "default_via_wg": default_via_wg,
            "routes_count": len(routes)
        }

    # ---------- запуск/остановка ----------
    def start(self) -> tuple:
        if not self.has_config():
            return False, f"Нет конфигурации ({self.config_path})"
        status = self.get_status()
        if status["up"]:
            if not self.has_config() or self.config_applied():
                return True, f"{self.interface} уже запущен"
            # link поднят, но peer'ы не сконфигурированы — идём настраивать заново
        # 1) штатный quick (для awg — awg-quick с userspace amneziawg-go)
        stdout, stderr, rc = self._run([self.quick_bin, "up", self.config_path], timeout=30)
        if rc == 0:
            return True, f"{self.interface} запущен ({self.tool_label} quick)"
        # quick мог упасть на маршрутах/NAT уже после применения конфига: проверяем,
        # что peer'ы реально сконфигурированы (`awg/wg show` rc==0), а не только link up
        if self.config_applied():
            return True, (f"{self.interface} поднят ({self.tool_label} quick вернул ошибку, "
                          f"но конфиг применён)")
        # 2) фоллбэк: userspace-реализация + setconf (частичный подъём после quick)
        ok, msg = self._start_userspace()
        if ok:
            return True, msg
        return False, f"Ошибка запуска: {msg or stderr}"

    def config_applied(self) -> bool:
        """Конфиг реально применён: show-инструмент видит интерфейс (rc==0)."""
        _, _, rc = self._run([self.show_bin, "show", self.interface])
        return rc == 0

    def _start_userspace(self) -> tuple:
        ustdout, ustderr, urc = self._run([self.userspace_bin, self.interface])
        if urc != 0:
            return False, f"userspace: {ustderr}"
        self._run([self.show_bin, "setconf", self.interface, self.config_path])
        self._run(["ip", "link", "set", self.interface, "up"])
        addr = self._addr_from_config()
        if addr:
            # адрес мог остаться от частичного подъёма quick — «File exists» не ошибка
            self._run(["ip", "address", "add", addr, "dev", self.interface], timeout=10)
        if not self.config_applied():
            return False, f"userspace: конфиг не применился ({os.path.basename(self.userspace_bin)})"
        return True, f"{self.interface} запущен (userspace: {os.path.basename(self.userspace_bin)})"

    def _addr_from_config(self) -> str:
        try:
            with open(self.config_path) as f:
                for line in f:
                    if line.strip().startswith("Address"):
                        return line.split("=", 1)[1].strip().split(",")[0].strip()
        except (IOError, OSError):
            pass
        return ""

    def stop(self) -> tuple:
        stdout, stderr, rc = self._run([self.quick_bin, "down", self.config_path], timeout=30)
        if rc == 0:
            return True, f"{self.interface} остановлен"
        self._run(["ip", "link", "set", self.interface, "down"])
        self._run(["ip", "link", "delete", self.interface])
        return True, f"{self.interface} остановлен (ручной метод)"

    def restart(self) -> tuple:
        self.stop()
        return self.start()

    def get_configured_allowed_ips(self) -> list:
        if not self.has_config():
            return []
        try:
            with open(self.config_path, "r") as f:
                content = f.read()
        except IOError:
            return []
        ips = []
        for line in content.splitlines():
            line_stripped = line.strip()
            if line_stripped.startswith("AllowedIPs"):
                value = line_stripped.split("=", 1)[1].strip()
                for cidr in value.split(","):
                    cidr = cidr.strip()
                    if cidr and cidr != "0.0.0.0/0" and cidr != "::/0":
                        ips.append(cidr)
        return ips

    def get_public_key(self) -> str:
        stdout, _, rc = self._run([self.show_bin, "show", self.interface, "public-key"])
        if rc == 0:
            return stdout.strip()
        return ""

    def disable_full_tunnel(self):
        """Убрать правила «весь трафик в туннель», которые добавляет quick-инструмент
        (wg-quick/awg-quick при AllowedIPs=0.0.0.0/0: правила 3998/3999 → таблица 51820).
        Если в конфиге стоит `Table = off`, правил нет и функция ничего не делает."""
        removed = 0
        try:
            out, _, rc = self._run(["ip", "rule", "show"])
            if rc == 0:
                for line in out.splitlines():
                    if "51820" in line or "suppress_prefixlength" in line:
                        parts = line.split()
                        if parts and parts[0].endswith(":"):
                            prio = parts[0].rstrip(":")
                            if self._run(["ip", "rule", "del", "priority", prio], check=False)[2] == 0:
                                removed += 1
        except Exception as e:
            print(f"[WG] Ошибка отключения full-tunnel: {e}")
        self._run(["ip", "route", "flush", "table", "51820"], check=False)
        self._run(["ip", "route", "del", "default", "dev", self.interface], check=False)
        if removed:
            print(f"[WG] Full-tunnel правила убраны: {removed}")


def load_upstream_extra() -> dict:
    """Подписи для внешних upstream'ов (интерфейсов, которыми шлюз не управляет).

    Читается из UPSTREAM_EXTRA_FILE (JSON). Пример:
      {"vpn0": {"tool_label": "VLESS (tun)", "endpoint": "177.3.221.161:443",
                "note": "Xray VLESS+Reality, интерфейс поднимает systemd",
                "hint": "systemctl status xray-vless-tun"}}
    Файла нет / битый JSON — пустой словарь (ничего не ломается).
    """
    try:
        with open(UPSTREAM_EXTRA_FILE, "r") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def available_upstreams(extra=()) -> list:
    """Список доступных upstream'ов: из каталога конфигов + явно перечисленные.

    Возвращает список словарей: interface, tool, tool_label, has_config, up, endpoint, handshake,
    external (интерфейсом управляет внешний сервис, напр. tun vpn0 от Xray/VLESS), note.
    """
    names = set()
    for fn in sorted(os.listdir(IFACE_DIR)) if os.path.isdir(IFACE_DIR) else []:
        if fn.endswith(".conf"):
            names.add(fn[:-5])
    names.update(extra)

    extras = load_upstream_extra()
    result = []
    for name in sorted(names):
        mgr = WireGuardManager(name)
        st = mgr.get_status()
        endpoint = ""
        handshake = ""
        # у пиров есть endpoint/latest handshake — берём первый
        cfg = mgr.get_config()
        for line in cfg.splitlines():
            if line.strip().startswith("Endpoint"):
                endpoint = line.split("=", 1)[1].strip()
                break
        hs_out, _, rc = mgr._run([mgr.show_bin, "show", mgr.interface])
        if rc == 0:
            for line in hs_out.splitlines():
                if "latest handshake" in line:
                    handshake = line.split(":", 1)[1].strip()
                    break
        item = {
            "interface": name,
            "tool": mgr.tool,
            "tool_label": mgr.tool_label,
            "has_config": st.get("has_config", False),
            "up": st.get("up", False),
            "endpoint": endpoint,
            "handshake": handshake,
        }
        # external: конфига /etc/wireguard/<iface>.conf нет — интерфейс поднимает
        # внешний сервис (например tun vpn0 от Xray/VLESS), шлюз только маршрутизирует
        item["external"] = not item["has_config"]
        ext = extras.get(name)
        if isinstance(ext, dict):
            for key in ("tool_label", "endpoint", "note", "hint"):
                if ext.get(key):
                    item[key] = ext[key]
        result.append(item)
    return result
