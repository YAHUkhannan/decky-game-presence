import asyncio
import json
import os
import pwd
import re
import shutil
import signal
import socket
import struct
import subprocess
import time
import urllib.request
import uuid

import decky
from settings import SettingsManager

FALLBACK_CLIENT_ID = "1055680235682672682"
OP_HANDSHAKE = 0
OP_FRAME = 1
OP_CLOSE = 2
DISPLAY_NUM = ":99"
MAX_START_FAILS = 2
DETECTABLE_URL = "https://discord.com/api/v10/applications/detectable"
FLATPAK_ID = "com.discordapp.Discord"
# Used only when a dummy X screen (Xvfb) exists. Do not pass --disable-gpu.
# Discord 1.0.161 turns that switch into --disable-software-rasterizer as
# well, and Electron then dies on Xvfb before the activity socket is usable.
# A normal Game Mode display only gets --start-minimized (SESSION_FLAGS).
HEADLESS_FLAGS = [
    "--start-minimized",
    "--no-sandbox",
    "--ozone-platform=x11",
]
SESSION_FLAGS = ["--start-minimized"]
# Discord Phoenix is the Rust client. It is not Electron, so it takes none of
# the Chromium flags above.
PHOENIX_FLAGS = ["--start-minimized"]
PHOENIX_BIN = "discord-phoenix"
PHOENIX_KEYCHAIN = "com.discord.libdiscord.storage.discord"
# Phoenix answers in a few seconds. A long wait only delays the old client.
PHOENIX_WAIT_SECONDS = 12
HOST_VERSION_RE = re.compile(r"\d+\.\d+\.\d+")

USER = os.environ.get("DECKY_USER") or pwd.getpwuid(int(os.environ.get("DECKY_USER_ID", "1000"))).pw_name
UID = int(os.environ.get("DECKY_USER_ID") or pwd.getpwnam(USER).pw_uid)
GID = pwd.getpwnam(USER).pw_gid
HOME = os.environ.get("DECKY_USER_HOME") or pwd.getpwnam(USER).pw_dir
RUNTIME = f"/run/user/{UID}"
STATE_DIR = os.environ.get("DECKY_PLUGIN_RUNTIME_DIR") or os.path.join(HOME, ".local/share/game-presence")
OWNED_FLAG = os.path.join(STATE_DIR, "owned")
XVFB_PID_FILE = os.path.join(STATE_DIR, "xvfb.pid")
DISCORD_PID_FILE = os.path.join(STATE_DIR, "discord.pid")
DETECTABLE_CACHE = os.path.join(STATE_DIR, "detectable.json")
INDEX_CACHE = os.path.join(STATE_DIR, "index.json")
STEAMAPPS = os.path.join(HOME, ".local/share/Steam/steamapps")
IGNORE_APPIDS = {"0", "7", "753", "228980", "1391110", "1493710", "1628350"}
APPID_RE = re.compile(r"(?:SteamLaunch\s+)?AppId[=:](\d+)", re.I)
STEAMAPP_RE = re.compile(r"Steam(?:App|Game)Id=(\d+)")

settings = SettingsManager(
    name="settings",
    settings_directory=decky.DECKY_PLUGIN_SETTINGS_DIR,
)
settings.read()


def log(msg, *args):
    decky.logger.info(msg, *args)


def _bin(*names):
    """Find a program even when Decky's service PATH does not include /usr/bin."""
    for name in names:
        found = shutil.which(name)
        if found:
            return found
        for root in ("/usr/bin", "/bin", "/usr/local/bin"):
            path = os.path.join(root, name)
            if os.access(path, os.X_OK):
                return path
    return None


def _session_display():
    """Return (wayland_name, x_display) for the running Game Mode or desktop session."""
    wayland = os.environ.get("WAYLAND_DISPLAY") or ""
    display = os.environ.get("DISPLAY") or ""
    if not wayland and os.path.isdir(RUNTIME):
        names = []
        try:
            names = os.listdir(RUNTIME)
        except OSError:
            names = []
        candidates = [name for name in names if name == "gamescope-0" or name.startswith("wayland")]
        if candidates:
            candidates.sort(key=lambda name: (name != "gamescope-0", name))
            wayland = candidates[0]
    if (not display or display == DISPLAY_NUM) and os.path.isdir("/tmp/.X11-unix"):
        numbers = []
        try:
            entries = os.listdir("/tmp/.X11-unix")
        except OSError:
            entries = []
        for name in entries:
            if name.startswith("X") and name[1:].isdigit() and name != "X99":
                numbers.append(int(name[1:]))
        if numbers:
            display = ":" + str(min(numbers))
    return wayland, display


def _user_env(hidden=True):
    env = os.environ.copy()
    path = env.get("PATH") or ""
    env["PATH"] = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:" + path
    env.update(
        {
            "HOME": HOME,
            "USER": USER,
            "LOGNAME": USER,
            "XDG_RUNTIME_DIR": RUNTIME,
            "XDG_CONFIG_HOME": os.path.join(HOME, ".config"),
            "XDG_CACHE_HOME": os.path.join(HOME, ".cache"),
            "XDG_DATA_HOME": os.path.join(HOME, ".local/share"),
        }
    )
    if hidden:
        env["DISPLAY"] = DISPLAY_NUM
        env["GDK_BACKEND"] = "x11"
        env["OZONE_PLATFORM"] = "x11"
        env.pop("WAYLAND_DISPLAY", None)
        env.pop("SWAYSOCK", None)
        return env
    wayland, display = _session_display()
    env.pop("GDK_BACKEND", None)
    env.pop("OZONE_PLATFORM", None)
    if wayland:
        env["WAYLAND_DISPLAY"] = wayland
        env.pop("DISPLAY", None)
    elif display:
        env["DISPLAY"] = display
        env["GDK_BACKEND"] = "x11"
        env["OZONE_PLATFORM"] = "x11"
        env.pop("WAYLAND_DISPLAY", None)
    return env


def _drop_privs():
    os.nice(15)
    os.setgid(GID)
    os.setuid(UID)
    os.chdir(HOME)


def _spawn(cmd, hidden=True):
    os.makedirs(STATE_DIR, exist_ok=True)
    return subprocess.Popen(
        cmd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=_user_env(hidden=hidden),
        start_new_session=True,
        preexec_fn=_drop_privs,
    )


def _pid_alive(pid):
    if not pid:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _read_pid(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return int(f.read().strip())
    except (OSError, ValueError):
        return None


def _write_pid(path, pid):
    os.makedirs(STATE_DIR, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(str(pid))


def _kill_pid(pid, sig=signal.SIGTERM):
    if not _pid_alive(pid):
        return
    try:
        os.killpg(pid, sig)
    except OSError:
        try:
            os.kill(pid, sig)
        except OSError:
            pass


def ipc_paths():
    roots = [
        os.path.join(RUNTIME, "app/com.discordapp.Discord"),
        RUNTIME,
        "/tmp",
    ]
    paths = []
    for root in roots:
        for i in range(10):
            paths.append(os.path.join(root, f"discord-ipc-{i}"))
    return paths


def _pid_uid(pid):
    try:
        with open(f"/proc/{pid}/status", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                if line.startswith("Uid:"):
                    return int(line.split()[1])
    except (OSError, IndexError, ValueError):
        return None
    return None


def _proc_cmdline(pid):
    try:
        raw = open(f"/proc/{pid}/cmdline", "rb").read()
    except OSError:
        return ""
    return raw.replace(b"\x00", b" ").decode("utf-8", "replace")


def _proc_environ(pid):
    try:
        raw = open(f"/proc/{pid}/environ", "rb").read()
    except OSError:
        return ""
    return raw.decode("utf-8", "replace")


def _discord_mains(kind=None):
    """Main Discord processes for this user. Helpers are ignored.

    kind is "native" (distro / AUR install, old client or Phoenix) or "flatpak".
    """
    found = []
    try:
        entries = os.listdir("/proc")
    except OSError:
        return found
    for name in entries:
        if not name.isdigit():
            continue
        pid = int(name)
        if _pid_uid(pid) != UID:
            continue
        cmd = _proc_cmdline(pid)
        # Phoenix renames its helpers, e.g. "Discord Helper (Crash Handler)".
        if not cmd or "--type=" in cmd or cmd.startswith("Discord Helper"):
            continue
        low = cmd.lower()
        base = os.path.basename(cmd.split(" ", 1)[0])
        flatpak = "com.discordapp.discord" in low or "/.var/app/com.discordapp.discord" in low
        native = base in ("Discord", PHOENIX_BIN) and not flatpak
        if flatpak:
            got = "flatpak"
        elif native:
            got = "native"
        else:
            continue
        if kind and got != kind:
            continue
        found.append(pid)
    return found


def we_own_stack():
    return os.path.exists(OWNED_FLAG)


def _run_as_user(cmd):
    try:
        result = subprocess.run(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            env=_user_env(hidden=False),
            preexec_fn=_drop_privs,
            text=True,
            timeout=20,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        log("Command failed to start (%s): %s", cmd[0], exc)
        return 1
    if result.returncode != 0 and result.stderr:
        log("%s exited %s: %s", os.path.basename(cmd[0]), result.returncode, result.stderr.strip()[:300])
    return result.returncode


def _discord_flags(hidden):
    return list(HEADLESS_FLAGS if hidden else SESSION_FLAGS)


def _toml_root_string(path, key):
    """Read one top-level string from the small TOML files Discord writes."""
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            lines = handle.read(65536).splitlines()
    except OSError:
        return None
    pattern = re.compile(r'\s*' + re.escape(key) + r'\s*=\s*"([^"]*)"\s*(?:#.*)?$')
    for line in lines:
        if line.lstrip().startswith("["):
            return None
        match = pattern.match(line)
        if match:
            return match.group(1)
    return None


def phoenix_cmd():
    """Command for Discord Phoenix, or None unless the user switched to it.

    Discord downloads Phoenix before anyone opts in, so an installed copy alone
    does not mean this account uses it.
    """
    cfg = _config_dir("native")
    if _toml_root_string(os.path.join(cfg, "launcher_settings.toml"), "distribution") != "phoenix":
        return None
    version = _toml_root_string(os.path.join(cfg, "install-state", "phoenix.toml"), "next")
    if not version or not HOST_VERSION_RE.fullmatch(version):
        return None
    binary = os.path.join(cfg, f"phoenix-{version}", "bin", PHOENIX_BIN)
    if not os.access(binary, os.X_OK):
        return None
    return [binary, *PHOENIX_FLAGS]


def phoenix_login_locked():
    """True when Phoenix's login sits in a system keyring that is still locked.

    Game Mode signs in without a password, so the keyring can stay locked after
    a reboot. Phoenix would then have no login, and could ask for the keyring
    password on top of a game. Searching does not open that prompt. Anything
    unclear counts as unlocked, because the old client is the fallback anyway.
    """
    binary = _bin("busctl")
    if not binary:
        return False
    env = _user_env(hidden=False)
    env.pop("LD_LIBRARY_PATH", None)
    cmd = [
        binary, "--user", "--json=short", "--timeout=5", "call",
        "org.freedesktop.secrets", "/org/freedesktop/secrets",
        "org.freedesktop.Secret.Service", "SearchItems", "a{ss}", "1",
        "service", PHOENIX_KEYCHAIN,
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, env=env, preexec_fn=_drop_privs, text=True, timeout=10)
        unlocked, locked = json.loads(result.stdout)["data"]
    except (OSError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError):
        return False
    return bool(locked) and not unlocked


def _client_cmd(kind, hidden):
    if kind == "phoenix":
        return phoenix_cmd()
    return native_cmd(hidden) if kind == "native" else flatpak_cmd(hidden)


def native_cmd(hidden=True):
    binary = os.path.join(HOME, ".config/discord/Discord")
    if not os.access(binary, os.X_OK):
        binary = _bin("discord")
    if not binary or not os.access(binary, os.X_OK):
        return None
    return [binary, *_discord_flags(hidden)]


def flatpak_cmd(hidden=True):
    binary = _bin("flatpak")
    if not binary:
        log("The flatpak program was not found")
        return None
    if _run_as_user([binary, "info", "--user", FLATPAK_ID]) == 0:
        prefix = [binary, "run", "--user"]
    elif _run_as_user([binary, "info", FLATPAK_ID]) == 0:
        prefix = [binary, "run"]
    else:
        log("Flatpak Discord (%s) is not installed for this user", FLATPAK_ID)
        return None
    if hidden:
        return prefix + [
            "--nosocket=wayland",
            "--socket=x11",
            "--env=DISPLAY=:99",
            "--env=GDK_BACKEND=x11",
            "--env=OZONE_PLATFORM=x11",
            FLATPAK_ID,
            *_discord_flags(True),
        ]
    return prefix + [FLATPAK_ID, *_discord_flags(False)]


def _config_dir(kind):
    if kind == "flatpak":
        return os.path.join(HOME, ".var/app", FLATPAK_ID, "config/discord")
    return os.path.join(HOME, ".config/discord")


def clear_stale_singleton(kind):
    if _discord_mains(kind):
        return
    cfg = _config_dir(kind)
    for name in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
        path = os.path.join(cfg, name)
        try:
            if os.path.lexists(path):
                os.remove(path)
        except OSError:
            pass


def clear_dead_ipc():
    """Remove activity sockets that do not complete a handshake.

    Flatpak leaves its socket at app/com.discordapp.Discord/, and that path is
    checked first. A leftover file there used to hide a working native socket.
    """
    for path in ipc_paths():
        if not os.path.lexists(path):
            continue
        if _path_ready(path):
            continue
        try:
            os.remove(path)
        except OSError:
            pass


def ensure_xvfb():
    binary = _bin("Xvfb")
    if not binary:
        return False
    pid = _read_pid(XVFB_PID_FILE)
    socket_path = "/tmp/.X11-unix/X99"
    if pid and os.path.exists(f"/proc/{pid}") and os.path.exists(socket_path):
        return True
    if os.path.exists(socket_path):
        try:
            os.remove(socket_path)
        except OSError:
            pass
    os.makedirs(STATE_DIR, exist_ok=True)
    xvfb = _spawn([binary, DISPLAY_NUM, "-screen", "0", "800x480x24", "-nolisten", "tcp"], hidden=True)
    _write_pid(XVFB_PID_FILE, xvfb.pid)
    time.sleep(1.0)
    return True


def start_hidden_discord(kind="native", hidden=None):
    """Start kind. Return False when there is nothing to start.

    A native client that is already running is left alone. A second copy cannot
    take the same profile, so the caller falls through to the other install.
    When Xvfb is missing, Discord is started minimized on the current screen
    instead of failing. That is the usual case on a stock Steam Deck.
    """
    if hidden is None:
        hidden = _bin("Xvfb") is not None
    cmd = _client_cmd(kind, hidden)
    if not cmd:
        log("No %s Discord install to start", kind)
        return False
    if kind in ("native", "phoenix") and _discord_mains("native"):
        log("Native Discord is running but its activity socket is not answering")
        return False
    if kind == "flatpak":
        for pid in _discord_mains("flatpak"):
            log("Stopping leftover Flatpak Discord %s", pid)
            _kill_pid(pid)
        time.sleep(0.4)
    os.makedirs(STATE_DIR, exist_ok=True)
    clear_dead_ipc()
    if ipc_ready():
        log("Activity socket appeared before %s Discord was started", kind)
        return True
    if kind != "phoenix":
        clear_stale_singleton(kind)
    if hidden:
        hidden = ensure_xvfb()
    if not hidden:
        wayland, display = _session_display()
        log(
            "Starting %s Discord on the current screen (%s)",
            kind,
            wayland or display or "no display found",
        )
        cmd = _client_cmd(kind, False)
        if not cmd:
            log("No %s Discord install to start", kind)
            return False
    with open(OWNED_FLAG, "w", encoding="utf-8") as handle:
        handle.write(kind)
    try:
        os.remove(DISCORD_PID_FILE)
    except OSError:
        pass
    try:
        proc = _spawn(cmd, hidden=hidden)
    except Exception:
        stop_hidden_discord()
        raise
    _write_pid(DISCORD_PID_FILE, proc.pid)
    log("Started %s Discord", kind)
    return True


def stop_hidden_discord():
    if not we_own_stack():
        return
    for pid in _discord_mains():
        if "DISPLAY=:99" in _proc_environ(pid):
            _kill_pid(pid)
    for path in (DISCORD_PID_FILE, XVFB_PID_FILE):
        _kill_pid(_read_pid(path))
    for path in (OWNED_FLAG, XVFB_PID_FILE, DISCORD_PID_FILE):
        try:
            os.remove(path)
        except OSError:
            pass


class Rpc:
    def __init__(self, app_id):
        self.app_id = app_id
        self.sock = None

    def connect(self):
        last = "Discord IPC socket not found"
        saw = False
        for path in ipc_paths():
            if not os.path.exists(path):
                continue
            saw = True
            try:
                self._open(path)
                return
            except Exception as exc:
                last = str(exc)
                self._drop_sock()
        raise RuntimeError(last if saw else "Discord IPC socket not found")

    def _open(self, path):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(2)
        self.sock.connect(path)
        self._send({"v": 1, "client_id": self.app_id}, OP_HANDSHAKE)
        data = self._recv()
        if not data or data.get("evt") != "READY":
            raise RuntimeError(f"Discord handshake failed: {data}")

    def _drop_sock(self):
        if not self.sock:
            return
        try:
            self.sock.close()
        except OSError:
            pass
        self.sock = None

    def set_activity(self, activity):
        payload = {
            "cmd": "SET_ACTIVITY",
            "args": {"pid": os.getpid(), "activity": activity},
            "nonce": str(uuid.uuid4()),
        }
        self._send(payload, OP_FRAME)
        data = self._recv()
        if data.get("evt") == "ERROR":
            raise RuntimeError(data.get("data") or data)
        return data

    def clear(self):
        payload = {
            "cmd": "SET_ACTIVITY",
            "args": {"pid": os.getpid()},
            "nonce": str(uuid.uuid4()),
        }
        self._send(payload, OP_FRAME)
        try:
            self._recv()
        except Exception:
            pass

    def close(self, clear=False):
        if not self.sock:
            return
        if clear:
            try:
                self.clear()
            except Exception:
                pass
            try:
                self._send({}, OP_CLOSE)
            except Exception:
                pass
        try:
            self.sock.close()
        except OSError:
            pass
        self.sock = None

    def alive(self):
        if not self.sock:
            return False
        try:
            self._send({}, OP_PING)
            self._recv()
            return True
        except Exception:
            return False

    def _send(self, payload, op):
        raw = json.dumps(payload).encode("utf-8")
        self.sock.sendall(struct.pack("<ii", op, len(raw)) + raw)

    def _recv(self):
        header = self._read_exact(8)
        _op, length = struct.unpack("<ii", header)
        body = self._read_exact(length)
        return json.loads(body.decode("utf-8"))

    def _read_exact(self, n):
        buf = b""
        while len(buf) < n:
            chunk = self.sock.recv(n - len(buf))
            if not chunk:
                raise TimeoutError("Discord IPC closed")
            buf += chunk
        return buf


def _path_ready(path):
    if not os.path.exists(path):
        return False
    rpc = Rpc(FALLBACK_CLIENT_ID)
    try:
        rpc._open(path)
        return True
    except Exception:
        return False
    finally:
        rpc.close()


def ipc_connectable():
    for path in ipc_paths():
        if not os.path.exists(path):
            continue
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(1.0)
        try:
            sock.connect(path)
            return True
        except OSError:
            continue
        finally:
            try:
                sock.close()
            except OSError:
                pass
    return False


def ipc_ready():
    rpc = Rpc(FALLBACK_CLIENT_ID)
    try:
        rpc.connect()
        return True
    except Exception:
        return False
    finally:
        rpc.close()


_INDEX = None


def _compact_app(app):
    return {
        "id": str(app.get("id") or ""),
        "name": app.get("name") or "",
        "icon_hash": app.get("icon_hash") or app.get("cover_image_hash") or "",
    }


def _build_index(apps):
    by_steam = {}
    by_name = {}
    by_exe = {}
    for app in apps:
        rec = _compact_app(app)
        if not rec["id"]:
            continue
        for sku in app.get("third_party_skus") or []:
            if sku.get("distributor") == "steam" and sku.get("id"):
                by_steam[str(sku.get("id"))] = rec
        n = _norm(rec["name"])
        if n:
            by_name[n] = rec
        for exe in app.get("executables") or []:
            base = os.path.basename(str(exe.get("name") or "")).lower()
            if base.endswith(".exe") or base.endswith(".so") or "." not in base:
                if len(base) >= 4:
                    by_exe[base] = rec
    return {"by_steam": by_steam, "by_name": by_name, "by_exe": by_exe}


def load_detectable():
    global _INDEX
    if _INDEX is not None:
        return _INDEX
    os.makedirs(STATE_DIR, exist_ok=True)
    now = time.time()
    try:
        with open(INDEX_CACHE, "r", encoding="utf-8") as f:
            cached = json.load(f)
        if now - float(cached.get("fetched", 0)) < 86400 and cached.get("by_steam"):
            _INDEX = cached
            return _INDEX
    except Exception:
        pass
    apps = None
    try:
        with open(DETECTABLE_CACHE, "r", encoding="utf-8") as f:
            blob = json.load(f)
        apps = blob.get("apps") if isinstance(blob, dict) else blob
    except Exception:
        apps = None
    if not apps:
        req = urllib.request.Request(
            DETECTABLE_URL,
            headers={"User-Agent": "GamePresence/1.0"},
        )
        with urllib.request.urlopen(req, timeout=20) as resp:
            apps = json.loads(resp.read().decode("utf-8"))
        with open(DETECTABLE_CACHE, "w", encoding="utf-8") as f:
            json.dump({"fetched": now, "apps": apps}, f)
    index = _build_index(apps)
    index["fetched"] = now
    with open(INDEX_CACHE, "w", encoding="utf-8") as f:
        json.dump(index, f)
    _INDEX = index
    return _INDEX


def _norm(text):
    return "".join(ch.lower() for ch in (text or "") if ch.isalnum())


def match_discord_app(name, steam_appid):
    index = load_detectable()
    steam_id = str(steam_appid or "").strip()
    if steam_id and steam_id.isdigit() and steam_id not in IGNORE_APPIDS:
        hit = (index.get("by_steam") or {}).get(steam_id)
        if hit:
            return hit
    needle = _norm(name)
    if needle and len(needle) >= 6:
        hit = (index.get("by_name") or {}).get(needle)
        if hit:
            return hit
    return None


def steamapps_roots():
    roots = [STEAMAPPS]
    vdf = os.path.join(os.path.dirname(STEAMAPPS), "steamapps", "libraryfolders.vdf")
    alt = os.path.join(HOME, ".local/share/Steam/steamapps/libraryfolders.vdf")
    for path in (vdf, alt):
        if not os.path.isfile(path):
            continue
        try:
            text = open(path, encoding="utf-8", errors="replace").read()
        except OSError:
            continue
        for m in re.finditer(r'"path"\s+"([^"]+)"', text):
            roots.append(os.path.join(m.group(1), "steamapps"))
    seen = []
    for root in roots:
        if root not in seen and os.path.isdir(root):
            seen.append(root)
    return seen


def name_for_appid(appid):
    appid = str(appid)
    index = load_detectable()
    hit = (index.get("by_steam") or {}).get(appid)
    if hit and hit.get("name"):
        return hit["name"]
    for root in steamapps_roots():
        acf = os.path.join(root, f"appmanifest_{appid}.acf")
        if not os.path.isfile(acf):
            continue
        try:
            text = open(acf, encoding="utf-8", errors="replace").read()
        except OSError:
            continue
        m = re.search(r'"name"\s+"([^"]+)"', text)
        if m:
            return m.group(1)
    return None


def scan_running_appid():
    found = []
    try:
        pids = os.listdir("/proc")
    except OSError:
        return None
    for pid in pids:
        if not pid.isdigit():
            continue
        text = ""
        try:
            raw = open(f"/proc/{pid}/cmdline", "rb").read()
            text += raw.replace(b"\x00", b" ").decode("utf-8", "replace")
        except OSError:
            continue
        try:
            env = open(f"/proc/{pid}/environ", "rb").read().decode("utf-8", "replace")
            text += " " + env
        except OSError:
            pass
        for rx in (APPID_RE, STEAMAPP_RE):
            for m in rx.finditer(text):
                appid = m.group(1)
                if appid not in IGNORE_APPIDS and appid not in found:
                    found.append(appid)
    for appid in found:
        if name_for_appid(appid):
            return appid
    return found[0] if found else None


def public_error(err):
    if not err:
        return ""
    return "Couldn't update Discord. Try Reconnect."


def steam_header_url(steam_appid):
    steam_id = str(steam_appid or "").strip()
    if steam_id.isdigit() and steam_id not in IGNORE_APPIDS:
        return f"https://cdn.cloudflare.steamstatic.com/steam/apps/{steam_id}/header.jpg"
    return None


def build_activity(name, steam_appid, start, discord_app):
    activity = {
        "type": 0,
        "name": name,
        "timestamps": {"start": start},
    }
    if discord_app:
        icon = discord_app.get("icon_hash") or discord_app.get("cover_image_hash")
        if icon:
            activity["assets"] = {
                "large_image": f"https://cdn.discordapp.com/app-icons/{discord_app['id']}/{icon}.png",
                "large_text": discord_app.get("name") or name,
            }
        return activity, str(discord_app["id"])

    image = steam_header_url(steam_appid)
    if image:
        activity["assets"] = {"large_image": image, "large_text": name}
    activity["details"] = name
    activity["state"] = "on Steam Deck"
    return activity, FALLBACK_CLIENT_ID


class Plugin:
    def __init__(self):
        self._fails = 0
        self._last_error = ""
        self._current_game = ""
        self._desired = None
        self._loop_task = None
        self._rpc = None
        self._rpc_client_id = None
        self._misses = 0
        self._from_scan = False

    async def _main(self):
        self._fails = 0
        self._last_error = ""
        self._current_game = ""
        self._desired = None
        self._rpc = None
        self._rpc_client_id = None
        self._misses = 0
        self._from_scan = False
        os.makedirs(STATE_DIR, exist_ok=True)
        log("Game Presence started")
        asyncio.create_task(asyncio.to_thread(load_detectable))
        self._loop_task = asyncio.create_task(self._keepalive())

    async def _unload(self):
        self._desired = None
        if self._loop_task:
            self._loop_task.cancel()
        await self._drop_rpc(clear=True)
        await asyncio.to_thread(stop_hidden_discord)

    async def _drop_rpc(self, clear=False):
        rpc = self._rpc
        self._rpc = None
        self._rpc_client_id = None
        if rpc:
            await asyncio.to_thread(rpc.close, clear)

    async def _keepalive(self):
        while True:
            try:
                await asyncio.sleep(8)
                if not bool(settings.getSetting("enabled", True)):
                    continue
                scanned = await asyncio.to_thread(scan_running_appid)
                if scanned:
                    self._misses = 0
                    if self._desired and not self._from_scan:
                        pass
                    else:
                        name = await asyncio.to_thread(name_for_appid, scanned) or self._current_game
                        if name and (not self._desired or str(self._desired.get("appId")) != str(scanned)):
                            self._from_scan = True
                            self._desired = {
                                "name": name,
                                "appId": str(scanned),
                                "start": int(time.time()),
                            }
                            self._fails = 0
                            await self._apply(self._desired)
                elif self._desired and self._from_scan:
                    self._misses += 1
                    if self._misses >= 3:
                        await self.clear_activity()
                if self._desired and not (self._rpc and self._rpc.sock):
                    await self._apply(self._desired, quiet=True)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log("keepalive error: %s", exc)

    async def get_status(self):
        # Do not open the socket here. A connect that never sends a handshake
        # makes Discord close it after 10 seconds and can crowd out a real one.
        socket_up = any(os.path.exists(path) for path in ipc_paths())
        connected = bool(self._rpc and self._rpc.sock) or socket_up
        return {
            "enabled": bool(settings.getSetting("enabled", True)),
            "connected": connected,
            "playing": self._current_game,
            "error": public_error(self._last_error),
        }

    async def set_enabled(self, enabled: bool):
        settings.setSetting("enabled", bool(enabled))
        try:
            settings.commit()
        except Exception:
            pass
        if not enabled:
            self._fails = 0
            self._desired = None
            self._current_game = ""
            await self._drop_rpc(clear=True)
            await asyncio.to_thread(stop_hidden_discord)
            return await self.get_status()
        self._fails = 0
        self._last_error = ""
        if self._desired:
            await self._apply(self._desired)
        else:
            await self.ensure_discord()
        return await self.get_status()

    async def reconnect(self):
        """Drop the failure lock and try the activity socket again.

        The Quick Access button used to call set_enabled(true) only. After two
        failed starts that returned immediately, so the button did nothing.
        """
        self._fails = 0
        self._last_error = ""
        await self._drop_rpc(clear=False)
        if self._desired:
            await self._apply(self._desired)
        else:
            await self.ensure_discord()
        return await self.get_status()

    async def _launch_once(self, kind, hidden):
        try:
            started = await asyncio.to_thread(start_hidden_discord, kind, hidden)
        except Exception as exc:
            log("Failed to start %s Discord: %s", kind, exc)
            await asyncio.to_thread(stop_hidden_discord)
            return False
        if not started:
            return False
        for _ in range(PHOENIX_WAIT_SECONDS if kind == "phoenix" else 30):
            if await asyncio.to_thread(ipc_ready):
                log("Discord IPC is live via %s", kind)
                self._fails = 0
                self._last_error = ""
                return True
            if not _pid_alive(_read_pid(DISCORD_PID_FILE)):
                log("%s Discord exited before its activity socket answered", kind)
                break
            await asyncio.sleep(1)
        log("%s Discord did not open an activity socket", kind)
        await asyncio.to_thread(stop_hidden_discord)
        return False

    async def _launch(self, kind):
        hidden_first = _bin("Xvfb") is not None
        if await self._launch_once(kind, hidden_first):
            return True
        if not hidden_first:
            return False
        log("Retrying %s Discord on the current screen", kind)
        return await self._launch_once(kind, False)

    async def ensure_discord(self):
        if not bool(settings.getSetting("enabled", True)):
            return False
        if self._rpc and self._rpc.sock:
            self._fails = 0
            return True
        if await asyncio.to_thread(ipc_ready):
            self._fails = 0
            self._last_error = ""
            return True
        if self._fails >= MAX_START_FAILS:
            self._last_error = "Couldn't connect. Use Reconnect."
            return False
        if _discord_mains("native") or _discord_mains("flatpak"):
            log("Discord is already running. Waiting for its activity socket.")
            for _ in range(20):
                if await asyncio.to_thread(ipc_ready):
                    self._fails = 0
                    self._last_error = ""
                    return True
                await asyncio.sleep(1)
            self._fails += 1
            self._last_error = "Couldn't connect. Use Reconnect."
            log("Running Discord did not answer. Not starting a second copy.")
            return False
        log("No Discord activity socket is answering. Starting a background client.")
        # Phoenix uses far less memory than the old client, so it goes first when
        # the user has switched to it. It only runs on the hidden screen. If it
        # fails there, the old client still gets its normal attempts.
        if _bin("Xvfb") and await asyncio.to_thread(phoenix_cmd):
            if await asyncio.to_thread(phoenix_login_locked):
                log("Phoenix's login is in a locked keyring. Using the old client.")
            elif await self._launch_once("phoenix", True):
                return True
            else:
                log("Phoenix did not work in the background. Trying the old client.")
        # Flatpak is the Game Mode client for people who also keep an AUR
        # install (often with Equicord) for desktop mode. Try it first.
        if await self._launch("flatpak"):
            return True
        if await self._launch("native"):
            return True
        self._fails += 1
        self._last_error = "Couldn't connect. Use Reconnect."
        log(self._last_error)
        return False

    async def _apply(self, desired, quiet=False):
        name = desired["name"]
        steam_appid = desired.get("appId")
        start = desired.get("start") or int(time.time())
        self._current_game = name

        if not await self.ensure_discord():
            return False

        try:
            discord_app = await asyncio.to_thread(match_discord_app, name, steam_appid)
        except Exception as exc:
            log("detectable lookup failed: %s", exc)
            discord_app = None

        activity, client_id = build_activity(name, steam_appid, start, discord_app)
        try:
            rpc = self._rpc
            if rpc is None or self._rpc_client_id != client_id or not rpc.sock:
                if rpc:
                    await asyncio.to_thread(rpc.close, False)
                rpc = Rpc(client_id)
                await asyncio.to_thread(rpc.connect)
                self._rpc = rpc
                self._rpc_client_id = client_id
            data = await asyncio.to_thread(rpc.set_activity, activity)
            shown = (data.get("data") or {}).get("name") or name
            self._last_error = ""
            if not quiet:
                log("Set presence as %s (%s)", shown, client_id)
            return True
        except Exception as exc:
            self._last_error = str(exc)
            await self._drop_rpc(clear=False)
            if not quiet:
                log("Failed to set presence: %s", exc)
            return False

    async def update_activity(self, activity=None, **kwargs):
        if not isinstance(activity, dict):
            activity = {}
        if kwargs:
            activity = {**activity, **kwargs}
        details = activity.get("details") or {}
        if isinstance(details, dict):
            name = details.get("name") or activity.get("name") or ""
        else:
            name = str(details) if details else (activity.get("name") or "")
        name = (name or "").strip()
        if not name:
            return False

        start = activity.get("startTime")
        try:
            start = int(start)
            if start > 10_000_000_000:
                start = start // 1000
        except (TypeError, ValueError):
            start = int(time.time())

        desired = {
            "name": name,
            "appId": str(activity.get("appId") or activity.get("appid") or ""),
            "start": start,
        }
        self._desired = desired
        self._from_scan = False
        self._fails = 0

        ok = False
        for attempt in range(15):
            ok = await self._apply(desired)
            if ok:
                break
            await asyncio.sleep(2)
        return ok

    async def test_presence(self):
        if self._desired:
            return await self._apply(self._desired)
        return await self.update_activity({"details": {"name": "Steam Deck"}, "appId": "0"})

    async def clear_activity(self):
        self._desired = None
        self._current_game = ""
        await self._drop_rpc(clear=True)
        if we_own_stack():
            await asyncio.to_thread(stop_hidden_discord)
        return True
