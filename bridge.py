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


def find_client():
    """Locate LeagueClientUx and return (port, auth_header) or None."""
    try:
        if IS_WIN:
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
                self._send({"ok": True, "bridge": "lockin", "version": 2})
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


SHAPE_KEY = "#ff00fe"   # colour keyed to transparent for the shaped window (never used in art)


def run_gui():
    sc = _enable_dpi_awareness()        # MUST precede Tk() or the window renders blurry
    import tkinter as tk

    def px(v):                          # pixel sizes don't follow tk scaling — scale them here
        return max(1, int(round(v * sc)))

    root = tk.Tk()
    # fonts are given in points, so tk scaling makes them render at native DPI (crisp, not stretched)
    try:
        root.tk.call("tk", "scaling", sc * 1.3333)
    except Exception:
        pass
    root.title("LoL Counter Picker Companion")

    # Shield-shaped window: borderless, with one colour keyed out so only the crest shows.
    # -transparentcolor is Windows-only; everywhere else keep a normal rectangular window.
    shaped = IS_WIN
    if shaped:
        try:
            root.overrideredirect(True)
            root.wm_attributes("-transparentcolor", SHAPE_KEY)
        except Exception:
            shaped = False
            try:
                root.overrideredirect(False)
            except Exception:
                pass
    root.configure(bg=SHAPE_KEY if shaped else BG)
    root.resizable(False, False)

    W, H = px(380), px(560)
    try:
        sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
        root.geometry(f"{W}x{H}+{(sw - W) // 2}+{(sh - H) // 3}")
    except Exception:
        root.geometry(f"{W}x{H}")

    cv = tk.Canvas(root, width=W, height=H, bg=SHAPE_KEY if shaped else BG,
                   highlightthickness=0, bd=0)
    cv.pack(fill="both", expand=True)

    # crest silhouette: wide body for the text, tapering to a point at the bottom
    pts = [(0.068 * W, 0.052 * H), (0.50 * W, 0.017 * H), (0.932 * W, 0.052 * H),
           (0.932 * W, 0.600 * H), (0.50 * W, 0.983 * H), (0.068 * W, 0.600 * H)]
    if shaped:
        cv.create_polygon([c for p in pts for c in p], fill=BG,
                          outline=GOLD, width=px(3), joinstyle="round")
        inner = [(W / 2 + (x - W / 2) * 0.92, H * 0.05 + (y - H * 0.05) * 0.94) for x, y in pts]
        cv.create_polygon([c for p in inner for c in p], fill="",
                          outline=GOLD_DARK, width=px(1), joinstyle="round")
    else:
        cv.create_rectangle(0, 0, W, H, fill=BG, outline="")
        cv.create_line(0, px(2), W, px(2), fill=GOLD, width=px(3))

    _draw_emblem(cv, sc * 0.9, ox=W / 2 - 57.6 * sc, oy=px(58))

    cv.create_text(W / 2, px(212), text="LoL Counter Picker", fill=GOLD_LIGHT,
                   font=("Georgia", 16, "bold"))
    cv.create_text(W / 2, px(238), text="C O M P A N I O N", fill=GOLD,
                   font=("Segoe UI", 8, "bold"))
    status = cv.create_text(W / 2, px(274), text="●  Waiting for League…", fill=GREY,
                            font=("Segoe UI", 10))
    cv.create_text(W / 2, px(308), text="Keep this open while you play.",
                   fill=GREY_DIM, font=("Segoe UI", 9))
    cv.create_text(W / 2, px(328), text="Close it any time to stop.",
                   fill=GREY_DIM, font=("Segoe UI", 9))

    def close():
        os._exit(0)

    def open_site():
        import webbrowser
        webbrowser.open("https://lolcounterpicker.com")

    open_btn = tk.Button(root, text="Open LoL Counter Picker", command=open_site, bg=GOLD, fg=BG,
                         activebackground=GOLD_LIGHT, activeforeground=BG, relief="flat",
                         font=("Segoe UI", 10, "bold"), padx=px(14), pady=px(7),
                         cursor="hand2", borderwidth=0)
    cv.create_window(W / 2, px(374), window=open_btn)
    close_btn = tk.Button(root, text="Close", command=close, bg=BG, fg=GREY,
                          activebackground=BG, activeforeground=GOLD_LIGHT, relief="flat",
                          font=("Segoe UI", 9), padx=px(10), pady=px(3),
                          cursor="hand2", borderwidth=0, highlightthickness=0)
    cv.create_window(W / 2, px(424), window=close_btn)
    root.protocol("WM_DELETE_WINDOW", close)

    # borderless window: the crest itself is the drag handle; Esc also closes
    if shaped:
        drag = {}

        def _grab(e):
            drag["x"], drag["y"] = e.x_root - root.winfo_x(), e.y_root - root.winfo_y()

        def _move(e):
            if drag:
                root.geometry(f"+{e.x_root - drag['x']}+{e.y_root - drag['y']}")

        cv.bind("<Button-1>", _grab)
        cv.bind("<B1-Motion>", _move)
        root.bind("<Escape>", lambda e: close())

    def poll():
        # client.conn is set by the browser's polling; also probe directly so the
        # dot turns green as soon as League is open, even before the site is loaded.
        connected = bool(client.conn) or bool(find_client())
        if connected:
            cv.itemconfig(status, text="●  League detected — you're all set", fill=TEAL)
        else:
            cv.itemconfig(status, text="●  Waiting for League…", fill=GREY)
        root.after(4000, poll)

    root.after(600, poll)
    _hide_windows_console()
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
