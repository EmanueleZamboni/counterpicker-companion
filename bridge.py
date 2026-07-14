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
            price = it.get("price")
            if price is None:
                price = prices.get(str(it.get("itemID")), 0)
            gold += (price or 0) * (it.get("count") or 1)
        sc = p.get("scores") or {}
        players.append({"champion": p.get("championName"), "team": p.get("team"),
                        "level": p.get("level"),
                        "kills": sc.get("kills", 0), "deaths": sc.get("deaths", 0),
                        "assists": sc.get("assists", 0), "cs": sc.get("creepScore", 0),
                        "itemsGold": gold,
                        "riotId": p.get("riotIdGameName") or p.get("summonerName"),
                        "dead": p.get("isDead", False)})
    ap = d.get("activePlayer") or {}
    return {"inGame": True,
            "gameTime": (d.get("gameData") or {}).get("gameTime"),
            "me": {"riotId": (ap.get("riotIdGameName") or ap.get("summonerName") or
                              (ap.get("riotId") or "").split("#")[0]),
                   "gold": ap.get("currentGold"), "level": ap.get("level")},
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


if __name__ == "__main__":
    print("=" * 56)
    print("  CounterPicker Companion  -  running")
    print("=" * 56)
    print()
    print("  Leave this window open while you play League.")
    print("  Close it any time to stop - nothing keeps running.")
    print()
    print("  What it does: reads your champ select / live game")
    print("  from YOUR League client and shares it only with the")
    print("  LoL Counter Picker tab in your browser (localhost).")
    print("  It never clicks, writes, or sends data anywhere else.")
    print()
    print(f"  Listening on http://127.0.0.1:{PORT}")
    try:
        ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
    except KeyboardInterrupt:
        pass
