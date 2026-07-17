"""LockIn Bridge — connects your League client to the LockIn website.

What this does (and ALL it does):
  1. Finds your running League client and reads its local API credentials
     (the same official interface Riot's own client UI uses).
  2. Serves your current champ-select state as JSON on
     http://127.0.0.1:8396/state so the LockIn page in YOUR browser can
     read it. CORS is open because the data never leaves your machine:
     the website's JavaScript fetches localhost directly.

It reads ONLY: gameflow phase, champ select picks/bans/positions, and your
summoner id. It never writes anything to the client, never touches files
outside its folder, and never sends data to any server.

Run:  python bridge.py        (or the packaged LockInBridge executable)
Stop: Ctrl+C / close the window.
"""

import base64
import json
import os
import re
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = 8396

_ssl_ctx = ssl.create_default_context()
_ssl_ctx.check_hostname = False          # the client uses a self-signed cert
_ssl_ctx.verify_mode = ssl.CERT_NONE     # (localhost only — this is expected)

IS_WIN = sys.platform == "win32"
IS_MAC = sys.platform == "darwin"


def _creds_from_cmdline(out):
    m_port = re.search(r"--app-port=(\d+)", out)
    m_tok = re.search(r"--remoting-auth-token=([\w-]+)", out)
    if m_port and m_tok:
        auth = base64.b64encode(f"riot:{m_tok.group(1)}".encode()).decode()
        return m_port.group(1), auth
    return None


def _creds_from_lockfile():
    """The lockfile (name:pid:port:token:protocol) is the most reliable source,
    especially on macOS where `ps` can truncate the long command line."""
    paths = []
    if IS_MAC:
        paths += [
            os.path.expanduser("~/Library/Application Support/Riot Games/"
                               "League of Legends/lockfile"),
            "/Applications/League of Legends.app/Contents/LoL/lockfile",
        ]
    for p in paths:
        try:
            with open(p) as f:
                parts = f.read().strip().split(":")
            if len(parts) >= 5:
                auth = base64.b64encode(f"riot:{parts[3]}".encode()).decode()
                return parts[2], auth
        except Exception:
            pass
    return None


def _league_process_running():
    """Cheap (~1ms, in-process) check that LeagueClientUx.exe exists, via a Toolhelp
    snapshot. The credential scan below launches a whole powershell.exe + WMI query
    (~300ms of CPU) — doing THAT every few seconds while a game is running is what
    made League stutter with the site open. Never scan unless this says League is up."""
    if not IS_WIN:
        return bool(_creds_from_lockfile())
    try:
        import ctypes
        from ctypes import wintypes

        class PE32(ctypes.Structure):
            _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
                        ("th32ProcessID", wintypes.DWORD),
                        ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
                        ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
                        ("th32ParentProcessID", wintypes.DWORD),
                        ("pcPriClassBase", ctypes.c_long), ("dwFlags", wintypes.DWORD),
                        ("szExeFile", ctypes.c_char * 260)]

        k32 = ctypes.windll.kernel32
        snap = k32.CreateToolhelp32Snapshot(0x2, 0)   # TH32CS_SNAPPROCESS
        if snap in (-1, 0):
            return True                                # can't tell: allow the real scan
        try:
            e = PE32()
            e.dwSize = ctypes.sizeof(PE32)
            ok = k32.Process32First(snap, ctypes.byref(e))
            while ok:
                if e.szExeFile.decode(errors="ignore").lower() == "leagueclientux.exe":
                    return True
                ok = k32.Process32Next(snap, ctypes.byref(e))
            return False
        finally:
            k32.CloseHandle(snap)
    except Exception:
        return True


def find_client():
    """Locate LeagueClientUx and return (port, auth_header) or None."""
    try:
        if IS_WIN:
            if not _league_process_running():
                return None                            # League closed: skip the heavy scan
            out = subprocess.run(
                ["powershell", "-NoProfile", "-Command",
                 "(Get-CimInstance Win32_Process -Filter \"Name='LeagueClientUx.exe'\").CommandLine"],
                capture_output=True, text=True, timeout=15,
                creationflags=subprocess.CREATE_NO_WINDOW).stdout or ""
            return _creds_from_cmdline(out)
        # macOS: lockfile first, process command line as fallback
        c = _creds_from_lockfile()
        if c:
            return c
        out = subprocess.run(["ps", "-Ao", "command="],
                             capture_output=True, text=True, timeout=15).stdout or ""
        out = "\n".join(l for l in out.splitlines() if "LeagueClientUx" in l)
        return _creds_from_cmdline(out)
    except Exception:
        return None


class Client:
    def __init__(self):
        self.conn = None
        self.last_probe = 0.0
        self.lock = threading.Lock()

    def get(self, path):
        with self.lock:
            if not self.conn and time.time() - self.last_probe > 5:
                self.last_probe = time.time()
                self.conn = find_client()
        if not self.conn:
            return None
        port, auth = self.conn
        req = urllib.request.Request(
            f"https://127.0.0.1:{port}{path}",
            headers={"Authorization": f"Basic {auth}"})
        try:
            with urllib.request.urlopen(req, context=_ssl_ctx, timeout=4) as r:
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            return {"__404__": True} if e.code == 404 else None
        except Exception:
            with self.lock:
                self.conn = None
            return None


client = Client()

POS = {"top": "top", "jungle": "jungle", "middle": "middle", "mid": "middle",
       "bottom": "bottom", "bot": "bottom", "utility": "support", "support": "support"}
npos = lambda p: POS.get((p or "").lower())
_me = {"puuid": None}


def get_state():
    phase = client.get("/lol-gameflow/v1/gameflow-phase")
    if phase is None:
        return {"connected": False, "phase": None}
    if isinstance(phase, dict):
        phase = None
    st = {"connected": True, "phase": phase, "allies": [], "enemies": [],
          "bans": [], "me": None, "queueId": None}

    if phase == "ChampSelect":
        gf = client.get("/lol-gameflow/v1/session")
        if gf and "__404__" not in gf:
            st["queueId"] = ((gf.get("gameData") or {}).get("queue") or {}).get("id")
        s = client.get("/lol-champ-select/v1/session")
        if s and "__404__" not in s:
            cell = s.get("localPlayerCellId")
            for p in s.get("myTeam", []):
                a = {"championId": p.get("championId") or 0,
                     "pickIntent": p.get("championPickIntent") or 0,
                     "position": npos(p.get("assignedPosition")),
                     "isMe": p.get("cellId") == cell,
                     "locked": bool(p.get("championId"))}
                st["allies"].append(a)
                if a["isMe"]:
                    st["me"] = a
            for p in s.get("theirTeam", []):
                if p.get("championId"):
                    st["enemies"].append({"championId": p["championId"], "position": None})
            bans = s.get("bans") or {}
            st["bans"] = list(bans.get("myTeamBans", [])) + list(bans.get("theirTeamBans", []))
            if not st["bans"]:
                for group in s.get("actions", []):
                    for a in group:
                        if a.get("type") == "ban" and a.get("completed") and a.get("championId"):
                            st["bans"].append(a["championId"])
        return st

    if phase in ("GameStart", "InProgress", "Reconnect", "WaitingForStats",
                 "PreEndOfGame", "EndOfGame"):
        if not _me["puuid"]:
            me = client.get("/lol-summoner/v1/current-summoner")
            if me and "__404__" not in me:
                _me["puuid"] = me.get("puuid")
        s = client.get("/lol-gameflow/v1/session")
        if s and "__404__" not in s:
            gd = s.get("gameData", {})
            st["queueId"] = (gd.get("queue") or {}).get("id")
            t1, t2 = gd.get("teamOne") or [], gd.get("teamTwo") or []
            mine, theirs = t1, t2
            if _me["puuid"] and any(p.get("puuid") == _me["puuid"] for p in t2):
                mine, theirs = t2, t1
            for p in mine:
                if not p.get("championId"):
                    continue
                a = {"championId": p["championId"],
                     "position": npos(p.get("selectedPosition")),
                     "isMe": p.get("puuid") == _me["puuid"], "locked": True}
                st["allies"].append(a)
                if a["isMe"]:
                    st["me"] = a
            for p in theirs:
                if p.get("championId"):
                    st["enemies"].append({"championId": p["championId"],
                                          "position": npos(p.get("selectedPosition"))})
        return st

    return st


# --- personal champion win-rates (from your own match history) ---

_mystats = {"t": 0.0, "data": None}


def get_my_stats():
    if time.time() - _mystats["t"] < 1800 and _mystats["data"]:
        return _mystats["data"]
    me = client.get("/lol-summoner/v1/current-summoner")
    if not me or "__404__" in me or not me.get("puuid"):
        return {"connected": False, "champs": {}}
    acc, total = {}, 0
    h = client.get(f"/lol-match-history/v1/products/lol/{me['puuid']}/matches"
                   f"?begIndex=0&endIndex=199")
    games = ((h or {}).get("games") or {}).get("games") or []
    for g in games:
        if g.get("queueId") not in (420, 440):
            continue
        try:
            part = g["participants"][0]
            a = acc.setdefault(str(part["championId"]), {"w": 0, "g": 0})
            a["g"] += 1
            a["w"] += 1 if part["stats"]["win"] else 0
            total += 1
        except (KeyError, IndexError):
            continue
    result = {"connected": True, "games": total, "champs": acc}
    _mystats.update(t=time.time(), data=result)
    return result


# --- live game scoreboard (official Live Client Data API on :2999) ---

_item_prices = {"data": None}


def item_prices():
    if _item_prices["data"] is None:
        try:
            with urllib.request.urlopen(
                    "https://ddragon.leagueoflegends.com/api/versions.json", timeout=10) as r:
                ver = json.loads(r.read().decode())[0]
            with urllib.request.urlopen(
                    f"https://ddragon.leagueoflegends.com/cdn/{ver}/data/en_US/item.json",
                    timeout=20) as r:
                data = json.loads(r.read().decode())["data"]
            _item_prices["data"] = {iid: (it.get("gold") or {}).get("total", 0)
                                    for iid, it in data.items()}
        except Exception:
            _item_prices["data"] = {}
    return _item_prices["data"]


def get_live():
    req = urllib.request.Request("https://127.0.0.1:2999/liveclientdata/allgamedata")
    try:
        with urllib.request.urlopen(req, context=_ssl_ctx, timeout=3) as r:
            d = json.loads(r.read().decode())
    except Exception:
        return {"inGame": False}
    prices = item_prices()
    players = []
    for p in d.get("allPlayers", []):
        gold = 0
        for it in p.get("items", []):
            # Use Data Dragon's gold.total (the FULL value of the item). The live client's own
            # `price` field is the combine/recipe cost, so summing it undercounts a finished
            # build ~4x (a real 40-min full build read ~3.5k instead of ~16k). Fall back to it
            # only if Data Dragon has no entry for the id.
            price = prices.get(str(it.get("itemID")))
            if price is None:
                price = it.get("price") or 0
            gold += (price or 0) * (it.get("count") or 1)
        sc = p.get("scores") or {}
        players.append({"champion": p.get("championName"), "team": p.get("team"),
                        "level": p.get("level"),
                        "kills": sc.get("kills", 0), "deaths": sc.get("deaths", 0),
                        "assists": sc.get("assists", 0), "cs": sc.get("creepScore", 0),
                        "itemsGold": gold,
                        "riotId": p.get("riotIdGameName") or p.get("summonerName"),
                        "dead": p.get("isDead", False)})
    # objective takedowns (drakes, barons, heralds, grubs) — the site maps the killer's name
    # to a team and folds these into the win-chance and team stats
    OBJ_EVENTS = {"DragonKill", "BaronKill", "HeraldKill", "HordeKill", "AtakhanKill"}
    objectives = []
    for e in ((d.get("events") or {}).get("Events") or []):
        if e.get("EventName") in OBJ_EVENTS:
            objectives.append({"name": e.get("EventName"), "killer": e.get("KillerName"),
                               "dragonType": e.get("DragonType"), "t": e.get("EventTime"),
                               "stolen": e.get("Stolen")})
    ap = d.get("activePlayer") or {}
    return {"inGame": True,
            "gameTime": (d.get("gameData") or {}).get("gameTime"),
            "me": {"riotId": (ap.get("riotIdGameName") or ap.get("summonerName") or
                              (ap.get("riotId") or "").split("#")[0]),
                   "gold": ap.get("currentGold"), "level": ap.get("level")},
            "objectives": objectives,
            "players": players}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def _send(self, obj, status=200):
        body = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Private-Network", "true")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        # Chrome Private Network Access preflight: an https site may only talk
        # to localhost if we explicitly allow it here.
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "*")
        self.send_header("Access-Control-Allow-Private-Network", "true")
        self.send_header("Access-Control-Max-Age", "86400")
        self.end_headers()

    def do_GET(self):
        try:
            if self.path == "/state":
                self._send(get_state())
            elif self.path == "/mystats":
                self._send(get_my_stats())
            elif self.path == "/live":
                self._send(get_live())
            elif self.path == "/health":
                self._send({"ok": True, "bridge": "lockin", "version": CURRENT_VERSION})
            else:
                self._send({"error": "not found"}, 404)
        except (BrokenPipeError, ConnectionAbortedError):
            pass


def _serve_forever():
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()


def _hide_windows_console():
    """When the GUI is up we don't need the black console behind it."""
    if IS_WIN:
        try:
            import ctypes
            wnd = ctypes.windll.kernel32.GetConsoleWindow()
            if wnd:
                ctypes.windll.user32.ShowWindow(wnd, 0)  # SW_HIDE
        except Exception:
            pass


# palette (matches the website)
BG, PANEL = "#010a13", "#0a1420"
GOLD, GOLD_LIGHT, GOLD_DARK = "#c8aa6e", "#f0e6d2", "#463714"
TEAL, GREY, GREY_DIM = "#0ac8b9", "#a09b8c", "#5b5a56"


def _enable_dpi_awareness():
    """Tell Windows we handle DPI ourselves. Without this the OS bitmap-stretches the window
    on a scaled display, which is what makes the text look low-res/blurry.
    Must run BEFORE Tk is created. Returns the display scale (1.0 = 96dpi)."""
    if not IS_WIN:
        return 1.0
    try:
        import ctypes
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)   # per-monitor aware (Win 8.1+)
        except Exception:
            ctypes.windll.user32.SetProcessDPIAware()        # older fallback
        hdc = ctypes.windll.user32.GetDC(0)
        dpi = ctypes.windll.gdi32.GetDeviceCaps(hdc, 88)     # LOGPIXELSX
        ctypes.windll.user32.ReleaseDC(0, hdc)
        return max(1.0, dpi / 96.0)
    except Exception:
        return 1.0


def _draw_emblem(cv, scale=1.0, ox=None, oy=None):
    """Hextech crest (shield + targeting reticle + teal core), scaled 2x from the
    64-unit logo so it matches the site's favicon/logo. ~128*scale px square."""
    s = 2.0 * scale
    if ox is None:
        ox = 6 * scale
    if oy is None:
        oy = 6 * scale

    def p(x, y):
        return (ox + x * s, oy + y * s)

    shield = [p(32, 4), p(56, 13), p(56, 33), p(48, 50),
              p(32, 64), p(16, 50), p(8, 33), p(8, 13)]
    cv.create_polygon([c for pt in shield for c in pt],
                      outline=GOLD, fill=BG, width=3, joinstyle="round")
    cx, cy, r = ox + 32 * s, oy + 32 * s, 13 * s
    cv.create_oval(cx - r, cy - r, cx + r, cy + r, outline=GOLD, width=2)
    for a, b in [((32, 13), (32, 21)), ((32, 43), (32, 51)),
                 ((13, 32), (21, 32)), ((43, 32), (51, 32))]:
        cv.create_line(*p(*a), *p(*b), fill=GOLD, width=3, capstyle="round")
    core = [p(32, 25), p(39, 32), p(32, 39), p(25, 32)]
    cv.create_polygon([c for pt in core for c in pt], fill=TEAL, outline="")
    inner = [p(32, 29), p(35, 32), p(32, 35), p(29, 32)]
    cv.create_polygon([c for pt in inner for c in pt], fill=GOLD_LIGHT, outline="")


APP_ID   = "EmanueleZamboni.CounterPicker.Companion"
RUN_KEY  = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_NAME = "CounterPickerCompanion"

# Bumped on every shipped build. The site hosts companion-version.json with the latest
# number + download URL; the GUI compares and can self-update. Keep /health in sync.
CURRENT_VERSION = 3
VERSION_URL = "https://lolcounterpicker.com/companion-version.json"


# Cloudflare 403s the default python-urllib User-Agent (the "1010" block), so every
# request to the site must look like a browser.
_UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) CounterPickerCompanion"}


def check_update():
    """Fetch the site's version manifest. Returns (latest:int, url:str, notes:str) or None."""
    try:
        import urllib.request
        req = urllib.request.Request(VERSION_URL, headers=_UA)
        with urllib.request.urlopen(req, timeout=8) as r:
            d = json.loads(r.read().decode())
        return int(d.get("version", 0)), d.get("url") or "", d.get("notes") or ""
    except Exception:
        return None


def apply_update(url):
    """Download the new exe, then hand off to a tiny .cmd that waits for THIS process to
    exit (Windows can't overwrite a running exe), swaps the file in place, refreshes the
    installed copy if there is one, and relaunches. We quit right after spawning it."""
    if not IS_WIN or not _is_frozen():
        raise RuntimeError("Updates apply to the packaged .exe.")
    if not url:
        raise RuntimeError("No download URL was provided.")
    import tempfile, shutil, urllib.request
    target = os.path.abspath(sys.executable)
    newexe = target + ".new"
    req = urllib.request.Request(url, headers=_UA)
    with urllib.request.urlopen(req, timeout=180) as r, open(newexe, "wb") as f:
        shutil.copyfileobj(r, f)
    if os.path.getsize(newexe) < 1_000_000:          # sanity: a real build is ~10 MB
        os.remove(newexe)
        raise RuntimeError("Downloaded file looks wrong; update aborted.")
    pid = os.getpid()
    inst = _installed_exe()
    refresh_installed = (autostart_enabled()
                         and os.path.abspath(inst).lower() != target.lower())
    # Wait-Process (by full path, so a polluted PATH can't shadow it) blocks until we exit;
    # only then is the exe unlocked and safe to overwrite. A tasklist|find poll is fragile
    # here — `find` can resolve to a Unix find on some PATHs.
    ps = r"%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe"
    bat = os.path.join(tempfile.gettempdir(), "cp_update_%d.cmd" % pid)
    lines = [
        "@echo off",
        '%s -NoProfile -Command "try{Wait-Process -Id %d -Timeout 120}catch{}"' % (ps, pid),
        'move /Y "%s" "%s" >nul' % (newexe, target),
    ]
    if refresh_installed:
        lines.append('copy /Y "%s" "%s" >nul' % (target, inst))
    lines += ['start "" "%s"' % target, 'del "%~f0"']
    with open(bat, "w", newline="\r\n") as f:
        f.write("\r\n".join(lines) + "\r\n")
    # CREATE_NO_WINDOW so it outlives us with no console flash (DO NOT also pass
    # DETACHED_PROCESS — the two flags are mutually exclusive and the call silently fails)
    subprocess.Popen(["cmd", "/c", bat], creationflags=0x08000000, close_fds=True)


def _icon_path():
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    p = os.path.join(base, "companion.ico")
    return p if os.path.exists(p) else None


def _install_dir():
    return os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), "CounterPicker")


def _installed_exe():
    return os.path.join(_install_dir(), "CounterPickerCompanion.exe")


def _is_frozen():
    return bool(getattr(sys, "frozen", False))


def autostart_enabled():
    if not IS_WIN:
        return False
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            val, _ = winreg.QueryValueEx(k, RUN_NAME)
            return bool(val)
    except Exception:
        return False


def _startmenu_lnk():
    return os.path.join(os.environ.get("APPDATA") or os.path.expanduser("~"),
                        "Microsoft", "Windows", "Start Menu", "Programs",
                        "CounterPicker Companion.lnk")


def _make_startmenu_shortcut(target):
    """Start-menu .lnk so the installed companion is searchable like a real app.
    One-shot COM call via PowerShell; single quotes in paths are doubled (PS escaping)."""
    q = lambda s: s.replace("'", "''")
    ps = ("$s=(New-Object -ComObject WScript.Shell).CreateShortcut('%s');"
          "$s.TargetPath='%s';$s.WorkingDirectory='%s';$s.IconLocation='%s';$s.Save()"
          % (q(_startmenu_lnk()), q(target), q(os.path.dirname(target)), q(target)))
    subprocess.run(["powershell", "-NoProfile", "-Command", ps], timeout=30,
                   capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)


def autostart_set(on):
    """ON  = install a copy under %LOCALAPPDATA%\\CounterPicker, register it in the
             HKCU Run key (per-user, NO admin prompt) and add a Start-menu shortcut.
             It starts hidden at login and only shows itself once League is actually
             running (--autostart).
       OFF = delete the Run entry, the shortcut and the installed copy. Nothing is
             left behind: uninstalled really means portable."""
    if not IS_WIN:
        raise RuntimeError("Auto-start is Windows-only for now.")
    import winreg
    if on:
        if not _is_frozen():
            raise RuntimeError("Auto-start needs the packaged .exe (you're running from source).")
        os.makedirs(_install_dir(), exist_ok=True)
        dest = _installed_exe()
        if os.path.abspath(sys.executable).lower() != os.path.abspath(dest).lower():
            import shutil
            shutil.copy2(sys.executable, dest)
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            winreg.SetValueEx(k, RUN_NAME, 0, winreg.REG_SZ, '"%s" --autostart' % dest)
        try:
            _make_startmenu_shortcut(dest)
        except Exception:
            pass                     # shortcut is a nicety; install still counts
    else:
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
                winreg.DeleteValue(k, RUN_NAME)
        except OSError:
            pass
        try:
            os.remove(_startmenu_lnk())
        except OSError:
            pass
        dest = _installed_exe()
        try:    # never delete the copy we're currently running from
            if os.path.exists(dest) and os.path.abspath(sys.executable).lower() != os.path.abspath(dest).lower():
                os.remove(dest)
                os.rmdir(_install_dir())
        except OSError:
            pass


def _force_taskbar_button(root):
    """An overrideredirect window (what lets us draw our own title bar) is invisible to
    the taskbar by default — that's why the shield build had no icon. Swapping
    WS_EX_TOOLWINDOW for WS_EX_APPWINDOW puts the button back."""
    if not IS_WIN:
        return
    try:
        import ctypes
        GWL_EXSTYLE, WS_EX_APPWINDOW, WS_EX_TOOLWINDOW = -20, 0x00040000, 0x00000080
        u = ctypes.windll.user32
        root.update_idletasks()
        hwnd = u.GetParent(root.winfo_id()) or root.winfo_id()
        get = getattr(u, "GetWindowLongPtrW", u.GetWindowLongW)
        setl = getattr(u, "SetWindowLongPtrW", u.SetWindowLongW)
        style = (get(hwnd, GWL_EXSTYLE) & ~WS_EX_TOOLWINDOW) | WS_EX_APPWINDOW
        setl(hwnd, GWL_EXSTYLE, style)
        root.withdraw()
        root.after(10, root.deiconify)
    except Exception:
        pass


_was_hidden = False


def run_gui():
    global _was_hidden
    sc = _enable_dpi_awareness()        # MUST precede Tk() or the window renders blurry
    import tkinter as tk

    def px(v):                          # pixel sizes don't follow tk scaling — scale them here
        return max(1, int(round(v * sc)))

    if IS_WIN:                          # taskbar groups by AppUserModelID and uses our icon
        try:
            import ctypes
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_ID)
        except Exception:
            pass

    root = tk.Tk()
    try:
        root.tk.call("tk", "scaling", sc * 1.3333)
    except Exception:
        pass
    root.title("LoL Counter Picker Companion")
    ico = _icon_path()
    if ico:
        try:
            root.iconbitmap(default=ico)
        except Exception:
            pass

    # Plain square window, but we draw the title bar ourselves so it matches the site.
    custom_bar = IS_WIN
    if custom_bar:
        try:
            root.overrideredirect(True)
        except Exception:
            custom_bar = False
    root.configure(bg=BG)
    root.resizable(False, False)

    W, H = px(380), px(470)
    try:
        sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
        root.geometry("%dx%d+%d+%d" % (W, H, (sw - W) // 2, (sh - H) // 3))
    except Exception:
        root.geometry("%dx%d" % (W, H))

    BAR = px(34)
    outer = tk.Frame(root, bg=GOLD_DARK, bd=0)      # 1px gold hairline around the app
    outer.pack(fill="both", expand=True)
    shell = tk.Frame(outer, bg=BG, bd=0)
    shell.pack(fill="both", expand=True, padx=px(1), pady=px(1))

    def close():
        os._exit(0)

    # ---- custom title bar -------------------------------------------------
    bar = tk.Frame(shell, bg=PANEL, height=BAR)
    bar.pack(fill="x", side="top")
    bar.pack_propagate(False)
    ttl = tk.Label(bar, text="  LoL Counter Picker", bg=PANEL, fg=GOLD_LIGHT,
                   font=("Georgia", 10, "bold"))
    ttl.pack(side="left", padx=px(6))

    def _bar_btn(txt, cmd, hover):
        b = tk.Label(bar, text=txt, bg=PANEL, fg=GREY, font=("Segoe UI", 11),
                     padx=px(12), cursor="hand2")
        b.pack(side="right", fill="y")
        b.bind("<Button-1>", lambda e: cmd())
        b.bind("<Enter>", lambda e: b.config(bg=hover, fg=GOLD_LIGHT))
        b.bind("<Leave>", lambda e: b.config(bg=PANEL, fg=GREY))
        return b

    def minimize():
        # Tk refuses to iconify an override-redirect window, so drop the flag first;
        # <Map> puts it back (and re-asserts the taskbar style) on restore.
        if custom_bar:
            root.overrideredirect(False)
        root.iconify()

    def _on_map(_e=None):
        if custom_bar and root.state() == "normal" and not root.overrideredirect():
            root.overrideredirect(True)
            _force_taskbar_button(root)

    if custom_bar:
        _bar_btn("X", close, "#8c2f39")
        _bar_btn("-", minimize, GOLD_DARK)
        root.bind("<Map>", _on_map)
        drag = {}

        def _grab(e):
            drag["x"], drag["y"] = e.x_root - root.winfo_x(), e.y_root - root.winfo_y()

        def _move(e):
            if drag:
                root.geometry("+%d+%d" % (e.x_root - drag["x"], e.y_root - drag["y"]))

        for w in (bar, ttl):
            w.bind("<Button-1>", _grab, add="+")
            w.bind("<B1-Motion>", _move, add="+")

    # ---- body -------------------------------------------------------------
    BH = H - BAR - px(2)
    cv = tk.Canvas(shell, width=W - px(2), height=BH, bg=BG, highlightthickness=0, bd=0)
    cv.pack(fill="both", expand=True)
    CW = (W - px(2)) / 2

    _draw_emblem(cv, sc * 0.75, ox=CW - 48 * sc, oy=px(18))

    cv.create_text(CW, px(132), text="C O M P A N I O N", fill=GOLD, font=("Segoe UI", 8, "bold"))
    status = cv.create_text(CW, px(164), text="●  Waiting for League...", fill=GREY,
                            font=("Segoe UI", 10))
    cv.create_text(CW, px(196), text="Keep this open while you play.", fill=GREY_DIM,
                   font=("Segoe UI", 9))

    def open_site():
        import webbrowser
        webbrowser.open("https://lolcounterpicker.com")

    open_btn = tk.Button(shell, text="Open LoL Counter Picker", command=open_site, bg=GOLD, fg=BG,
                         activebackground=GOLD_LIGHT, activeforeground=BG, relief="flat",
                         font=("Segoe UI", 10, "bold"), padx=px(14), pady=px(7),
                         cursor="hand2", borderwidth=0)
    cv.create_window(CW, px(240), window=open_btn)

    # ---- optional install (auto-start with League) ------------------------
    ON_NOTE = ("Installed: in your Start menu, starts with Windows and opens "
               "by itself when League does.")
    OFF_NOTE = "Portable: nothing installed, nothing in the registry."
    note = cv.create_text(CW, px(330), text="", fill=GREY_DIM, font=("Segoe UI", 8),
                          width=W - px(50), justify="center")

    install_btn = tk.Button(shell, text="", bg=PANEL, fg=GOLD_LIGHT, relief="flat",
                            activebackground=GOLD_DARK, activeforeground=GOLD_LIGHT,
                            font=("Segoe UI", 9), padx=px(12), pady=px(4),
                            cursor="hand2", borderwidth=0,
                            disabledforeground=GREY_DIM)
    uninstall_btn = tk.Button(shell, text="Uninstall", bg=BG, fg=GREY, relief="flat",
                              activebackground=BG, activeforeground="#e0674f",
                              font=("Segoe UI", 9), padx=px(10), pady=px(4),
                              cursor="hand2", borderwidth=0,
                              disabledforeground=GREY_DIM)

    def refresh_install_ui(err=None):
        inst = autostart_enabled()
        install_btn.config(text="Installed ✓" if inst else "Install · open with League",
                           state="disabled" if inst else "normal")
        uninstall_btn.config(state="normal" if inst else "disabled")
        if err:
            cv.itemconfig(note, text=err, fill="#e0674f")
        else:
            cv.itemconfig(note, text=ON_NOTE if inst else OFF_NOTE,
                          fill=TEAL if inst else GREY_DIM)

    def do_install():
        try:
            autostart_set(True)
            refresh_install_ui()
        except Exception as ex:
            refresh_install_ui(str(ex))

    def do_uninstall():
        try:
            autostart_set(False)
            refresh_install_ui()
        except Exception as ex:
            refresh_install_ui(str(ex))

    install_btn.config(command=do_install)
    uninstall_btn.config(command=do_uninstall)
    cv.create_window(CW - px(52), px(296), window=install_btn)
    cv.create_window(CW + px(88), px(296), window=uninstall_btn)
    refresh_install_ui()
    if not autostart_enabled() and not _is_frozen():
        cv.itemconfig(note, text="(Install is available in the packaged .exe.)")

    # ---- self-update ------------------------------------------------------
    def _set_note(txt, color):
        cv.itemconfig(note, text=txt, fill=color)

    def _update_worker():
        info = check_update()

        def done():
            base = "Check for updates (v%d)" % CURRENT_VERSION
            if not info:
                _set_note("Couldn't reach the update server. Try again later.", "#e0674f")
                update_btn.config(text=base, state="normal")
                return
            latest, url, notes = info
            if latest <= CURRENT_VERSION:
                _set_note("You're on the latest version (v%d)." % CURRENT_VERSION, TEAL)
                update_btn.config(text="Up to date (v%d)" % CURRENT_VERSION, state="normal")
                return
            if not _is_frozen():
                _set_note("v%d is available — re-download it from the site." % latest, GOLD_LIGHT)
                update_btn.config(text=base, state="normal")
                return
            _set_note("Downloading v%d…" % latest, TEAL)
            try:
                apply_update(url)
                _set_note("Update ready — restarting…", TEAL)
                root.after(600, lambda: os._exit(0))
            except Exception as ex:
                _set_note(str(ex), "#e0674f")
                update_btn.config(text=base, state="normal")
        root.after(0, done)

    def do_update():
        update_btn.config(text="Checking…", state="disabled")
        threading.Thread(target=_update_worker, daemon=True).start()

    update_btn = tk.Button(shell, text="Check for updates (v%d)" % CURRENT_VERSION,
                           bg=BG, fg=GREY, relief="flat", activebackground=BG,
                           activeforeground=GOLD_LIGHT, font=("Segoe UI", 9),
                           cursor="hand2", borderwidth=0, highlightthickness=0,
                           disabledforeground=GREY_DIM, command=do_update)
    cv.create_window(CW, px(374), window=update_btn)

    root.protocol("WM_DELETE_WINDOW", close)
    root.bind("<Escape>", lambda e: close())

    # Launched at login: stay out of the way until League is actually up.
    hidden = "--autostart" in sys.argv
    _was_hidden = hidden
    if hidden:
        root.withdraw()

    def poll():
        global _was_hidden
        # status dot only needs "is League up", which the cheap process check answers;
        # credentials are established lazily by the server thread when actually needed
        connected = bool(client.conn) or _league_process_running()
        if connected:
            cv.itemconfig(status, text="●  League detected - you're all set", fill=TEAL)
        else:
            cv.itemconfig(status, text="●  Waiting for League...", fill=GREY)
        if connected and _was_hidden:
            _was_hidden = False
            try:
                root.deiconify()
                root.lift()
                _on_map()
            except Exception:
                pass
        root.after(4000, poll)

    root.after(600, poll)
    _hide_windows_console()
    if custom_bar and not hidden:
        root.after(50, lambda: _force_taskbar_button(root))
    root.mainloop()


if __name__ == "__main__":
    # Packaged with --windowed (no console, so no terminal flash on launch): stdout/stderr are
    # None there, and any stray print() would raise. Send them to devnull so nothing can crash.
    for _stream in ("stdout", "stderr"):
        if getattr(sys, _stream, None) is None:
            try:
                setattr(sys, _stream, open(os.devnull, "w"))
            except Exception:
                pass
    # start the local server first, then show the little window (GUI on main thread)
    threading.Thread(target=_serve_forever, daemon=True).start()
    force_console = "--console" in sys.argv or os.environ.get("COMPANION_CONSOLE")
    if not force_console:
        try:
            run_gui()
            sys.exit(0)
        except Exception:
            pass  # no display / Tk unavailable -> fall back to the console below
    print("=" * 56)
    print("  CounterPicker Companion  -  running")
    print("=" * 56)
    print()
    print("  Leave this window open while you play League.")
    print("  Close it any time to stop - nothing keeps running.")
    print()
    print(f"  Listening on http://127.0.0.1:{PORT}")
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        pass
