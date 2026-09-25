import os
import shutil
import subprocess

from config import IFACE_DIR as WG_CONFIG_DIR, VPN_TYPE

# Где искать бинарники: AmneziaWG (amneziawg-tools) ставится в /usr/local/bin, WireGuard — в /usr/bin
AWG_BIN_DIRS = ["/usr/local/bin", "/usr/bin", "/usr/sbin"]
WG_BIN_DIRS = ["/usr/bin", "/usr/sbin", "/usr/local/bin"]

# Параметры, по которым в конфиге узнаётся AmneziaWG (обфускация)
AWG_KEYS = ("Jc", "Jmin", "Jmax", "S1", "S2", "S3", "S4", "H1", "H2", "H3", "H4",
            "I1", "I2", "I3", "I4", "I5", "ContentPaddingAddition")

WG_INTERFACE = None


def _has_key(content: str, key: str) -> bool:
    """Есть ли в конфиге строка-параметр с таким ключом (Table, AllowedIPs, …)."""
    for line in content.splitlines():
        if line.split("=", 1)[0].strip().lower() == key.lower():
            return True
    return False


def ensure_table_off(content: str) -> str:
    """Гарантировать `Table = off` в секции [Interface].

    Шлюз сам управляет маршрутизацией (точечные маршруты + ipset/mark + таблица 100),
    поэтому конфиг туннеля ОБЯЗАТЕЛЬНО должен быть с `Table = off`. Экспортированные
    конфиги Amnezia/WireGuard обычно содержат `AllowedIPs = 0.0.0.0/0` и без `Table` —
    тогда awg-quick сначала ставит full-tunnel правила (3998/3999 + таблица 51820,
    для IPv6 — 32764/32765), и ВЕСЬ трафик малинки уходит в VPN.
    """
    if _has_key(content, "Table"):
        return content
    lines = content.splitlines()
    out = []
    inserted = False
    for line in lines:
        out.append(line)
        if not inserted and line.strip().startswith("Address"):
            out.append("Table = off")
            inserted = True
    if not inserted:  # нет Address — вставляем сразу после [Interface]
        out = []
        for line in lines:
            out.append(line)
            if not inserted and line.strip() == "[Interface]":
                out.append("Table = off")
                inserted = True
    if not inserted:  # совсем нестандартный конфиг — пишем в начало
        out.insert(0, "Table = off")
    return "\n".join(out) + "\n"


def _find_binary(name, dirs):
    for d in dirs:
        p = os.path.join(d, name)
        if os.path.exists(p):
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
    """Возвращает "awg" (AmneziaWG) или "wg" (WireGuard) для интерфейса."""
    if VPN_TYPE in ("awg", "wg"):
        return VPN_TYPE
    if interface.lower().startswith(("awg", "amnezia")):
        return "awg"
    if config_looks_like_awg(os.path.join(WG_CONFIG_DIR, f"{interface}.conf")):
        return "awg"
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
    """Управление туннелем: конфиг, старт/стоп, статус — WireGuard ИЛИ AmneziaWG."""

    def __init__(self, interface="wg0", tool=None):
        self.interface = interface
        self.tool = (tool or detect_tool(interface)).lower()
        self.config_path = os.path.join(WG_CONFIG_DIR, f"{interface}.conf")
        if self.tool == "awg":
            self.show_bin = _find_binary("awg", AWG_BIN_DIRS) or "awg"
            self.quick_bin = _find_binary("awg-quick", AWG_BIN_DIRS) or "awg-quick"
            self.userspace_bin = _find_binary("amneziawg-go", AWG_BIN_DIRS) or "amneziawg-go"
        else:
            self.show_bin = _find_binary("wg", WG_BIN_DIRS) or "wg"
            self.quick_bin = _find_binary("wg-quick", WG_BIN_DIRS) or "wg-quick"
            self.userspace_bin = _find_binary("wireguard-go", WG_BIN_DIRS) or "wireguard-go"

    @property
    def tool_label(self) -> str:
        return "AmneziaWG" if self.tool == "awg" else "WireGuard"

    def _run(self, cmd: list, timeout=20) -> tuple:
        env = dict(os.environ)
        env["PATH"] = "/usr/local/bin:" + env.get("PATH", "/usr/bin:/bin")
        try:
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env)
            return result.stdout, result.stderr, result.returncode
        except subprocess.TimeoutExpired:
            return "", "Timeout", -1
        except FileNotFoundError:
            return "", "Command not found", -2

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
        os.makedirs(WG_CONFIG_DIR, exist_ok=True)
        if "[Interface]" not in content:
            return False, "Конфиг должен содержать секцию [Interface]"
        if "PrivateKey" not in content:
            return False, "В секции [Interface] должен быть PrivateKey"
        # Конфиг для шлюза всегда с Table = off (иначе quick-инструмент уводит весь трафик в VPN)
        content = ensure_table_off(content)
        try:
            with open(self.config_path, "w") as f:
                f.write(content)
            os.chmod(self.config_path, 0o600)
            # конфиг мог стать AWG-конфигом — пере-определяем тип
            self.tool = detect_tool(self.interface)
            return True, None
        except IOError as e:
            return False, f"Ошибка записи: {e}"

    def get_status(self) -> dict:
        stdout, stderr, rc = self._run(["ip", "link", "show", self.interface])
        if rc != 0:
            return {"up": False, "has_config": self.has_config(), "interface": self.interface,
                    "tool": self.tool, "tool_label": self.tool_label,
                    "error": "Интерфейс не найден", "detail": {},
                    "routes": [], "routes_count": 0, "default_via_wg": False}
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

    def _addr_from_config(self) -> str:
        try:
            with open(self.config_path) as f:
                for line in f:
                    if line.strip().startswith("Address"):
                        return line.split("=", 1)[1].strip().split(",")[0].strip()
        except (IOError, OSError):
            pass
        return ""

    def start(self) -> tuple:
        """Поднять туннель (quick-инструмент, при неудаче — userspace-реализация)."""
        if not self.has_config():
            return False, f"Нет конфигурации ({self.config_path})"
        if self.get_status()["up"]:
            return True, f"{self.interface} уже запущен"
        stdout, stderr, rc = self._run([self.quick_bin, "up", self.config_path], timeout=30)
        if rc == 0:
            return True, f"{self.interface} запущен ({self.tool_label})"
        # фоллбэк: userspace (amneziawg-go / wireguard-go) + setconf
        ustdout, ustderr, urc = self._run([self.userspace_bin, self.interface])
        if urc == 0:
            self._run([self.show_bin, "setconf", self.interface, self.config_path])
            self._run(["ip", "link", "set", self.interface, "up"])
            addr = self._addr_from_config()
            if addr:
                self._run(["ip", "address", "add", addr, "dev", self.interface])
            return True, f"{self.interface} запущен (userspace {os.path.basename(self.userspace_bin)})"
        return False, f"Ошибка запуска: {stderr or ustderr}"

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


def available_upstreams(extra=()) -> list:
    """Доступные upstream'ы: конфиги из IFACE_DIR + явно перечисленные в VPN_UPSTREAMS."""
    names = set()
    if os.path.isdir(WG_CONFIG_DIR):
        for fn in os.listdir(WG_CONFIG_DIR):
            if fn.endswith(".conf"):
                names.add(fn[:-5])
    names.update(extra)

    result = []
    for name in sorted(names):
        mgr = WireGuardManager(name)
        st = mgr.get_status()
        endpoint = ""
        for line in mgr.get_config().splitlines():
            if line.strip().startswith("Endpoint"):
                endpoint = line.split("=", 1)[1].strip()
                break
        handshake = ""
        hs_out, _, rc = mgr._run([mgr.show_bin, "show", mgr.interface])
        if rc == 0:
            for line in hs_out.splitlines():
                if "latest handshake" in line:
                    handshake = line.split(":", 1)[1].strip()
                    break
        result.append({
            "interface": name,
            "tool": mgr.tool,
            "tool_label": mgr.tool_label,
            "has_config": st.get("has_config", False),
            "up": st.get("up", False),
            "endpoint": endpoint,
            "handshake": handshake,
        })
    return result
