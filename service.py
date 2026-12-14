"""Service de fond de strim, lance (sans fenetre) par ./strim et arrete quand OBS se ferme.

- Sert le dossier overlays/ sur http://localhost:17385 : la musique (overlays/music.html) a besoin
  d'une vraie adresse web, YouTube refusant de jouer depuis une page file://.
- Compte les morts automatiquement (death_watch.py).
- Cree un clip Twitch quand on appuie sur F8 (le script OBS ecrit data/clip_request.txt).
- Plein cadre : un jeu plus haut que le stream (ecran 16:10...) est rogne en haut et en bas,
  pour ne pas avoir de bandes noires sur les cotes.
- Rang Valorant sous la webcam (valorant_rank.py).
- Panneau « Stream » d'OBS (overlays/stream.html) : lit et change le titre et la categorie Twitch
  via /api/... ; chaque appel doit porter le jeton secret de config.json (dock_token), pour qu'une
  page web quelconque ne puisse pas changer ta chaine.

Une seule instance : data/service.alive contient « pid version » et est mis a jour en continu.
Journal : data/service.log.
"""
from __future__ import annotations

import functools
import hmac
import json
import urllib.parse
import logging
import os
import subprocess
import sys
import threading
import time
import urllib.request
from datetime import datetime
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import death_watch
import twitch_api
import valorant_rank

VERSION = "8"  # a incrementer quand ce fichier change : ./strim remplace alors l'ancien service
PORT = 17385
ROOT = Path(__file__).resolve().parent
OVERLAYS_DIR = ROOT / "overlays"
DATA_DIR = ROOT / "data"
CONFIG_FILE = ROOT / "config.json"
HEARTBEAT_FILE = DATA_DIR / "service.alive"
LOG_FILE = DATA_DIR / "service.log"
CLIP_REQUEST_FILE = DATA_DIR / "clip_request.txt"  # ecrit par obs/strim.lua (touche F8)
CLIPS_FILE = DATA_DIR / "clips.txt"
OBS_WS_CONFIG = Path(os.environ.get("APPDATA", "")) / "obs-studio" / "plugin_config" / "obs-websocket" / "config.json"
HEARTBEAT_STALE = 5
LOOP_SECONDS = 0.05
OBS_START_GRACE = 120  # secondes pour qu'OBS demarre quand ./strim lance le service avant lui


def url(page: str) -> str:
    return f"http://localhost:{PORT}/{page}"


# --------------------------------------------------------------------------- outils

def obs_running() -> bool:
    out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq obs64.exe", "/NH"], capture_output=True, text=True,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return "obs64.exe" in out.stdout.lower()


def connect_obs():
    import obsws_python as obsws
    ws = json.loads(OBS_WS_CONFIG.read_text(encoding="utf-8")) if OBS_WS_CONFIG.exists() else {}
    password = ws.get("server_password", "") if ws.get("auth_required", True) else ""
    return obsws.ReqClient(host="localhost", port=ws.get("server_port", 4455), password=password, timeout=5)


def read_heartbeat() -> tuple[str, str] | None:
    """(pid, version) du service en cours, ou None s'il n'y en a pas."""
    try:
        if time.time() - HEARTBEAT_FILE.stat().st_mtime > HEARTBEAT_STALE:
            return None
        pid, _, version = HEARTBEAT_FILE.read_text(encoding="utf-8").strip().partition(" ")
        return pid, version
    except OSError:
        return None


# --------------------------------------------------------------------------- Twitch

_config_lock = threading.Lock()


def load_config() -> dict:
    return json.loads(CONFIG_FILE.read_text(encoding="utf-8"))


def save_config_changes(update) -> None:
    """Relit config.json (./strim a pu l'ecrire), applique update(cfg) et reecrit le fichier."""
    with _config_lock:
        cfg = load_config()
        update(cfg)
        tmp = CONFIG_FILE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        tmp.replace(CONFIG_FILE)


def twitch_call(action):
    """Execute action(client Twitch, cfg) et garde les jetons s'ils ont ete rafraichis."""
    cfg = load_config()
    tw = dict(cfg.get("twitch") or {})
    before = dict(tw)
    try:
        return action(twitch_api.Twitch(tw), cfg)
    finally:
        if tw.get("access_token") != before.get("access_token"):
            save_config_changes(lambda c: c.setdefault("twitch", {}).update(
                access_token=tw["access_token"], refresh_token=tw.get("refresh_token")))


def api_get_channel(client, cfg) -> dict:
    return {**client.get_channel(), "login": client.login}


def api_set_channel(body: dict):
    def action(client, cfg):
        title = (body.get("title") or "").strip()
        game_id = (body.get("game_id") or "").strip() or None
        if not title and not game_id:
            raise twitch_api.TwitchError("Rien à changer")
        client.update_channel(game_id=game_id, title=title or None)
        if title:  # ./strim reutilisera ce titre pour ce jeu s'il n'a pas de titre par defaut (games.json)
            game = cfg.get("last_game") or "default"
            save_config_changes(lambda c: c.setdefault("titles", {}).__setitem__(game, title))
        return client.get_channel()
    return action


class QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, *args) -> None:
        pass

    def _json(self, status: int, data) -> None:
        raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self._cors()
        self.end_headers()
        self.wfile.write(raw)

    def _cors(self) -> None:
        # Le panneau « Stream » est un fichier local (origine « null ») : il doit pouvoir appeler /api/.
        # Chaque appel reste protege par le jeton secret.
        if self.headers.get("Origin") == "null":
            self.send_header("Access-Control-Allow-Origin", "null")

    def do_OPTIONS(self) -> None:
        if not self.path.startswith("/api/"):
            return self.send_error(405)
        self.send_response(204)
        self._cors()
        self.send_header("Access-Control-Allow-Methods", "GET, POST")
        self.send_header("Access-Control-Allow-Headers", "X-Strim-Token, Content-Type")
        self.send_header("Access-Control-Allow-Private-Network", "true")
        self.send_header("Access-Control-Max-Age", "600")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _authorized(self) -> bool:
        try:
            expected = load_config().get("dock_token") or ""
        except (OSError, ValueError):
            return False
        given = self.headers.get("X-Strim-Token") or ""
        return bool(expected) and hmac.compare_digest(given, expected)

    def _api(self, method: str) -> None:
        if not self._authorized():
            return self._json(403, {"error": "Jeton manquant ou invalide : relance ./strim"})
        url = urllib.parse.urlsplit(self.path)
        query = dict(urllib.parse.parse_qsl(url.query))
        try:
            if method == "GET" and url.path == "/api/channel":
                return self._json(200, twitch_call(api_get_channel))
            if method == "GET" and url.path == "/api/categories":
                q = query.get("q", "").strip()
                return self._json(200, twitch_call(lambda c, cfg: c.search_categories(q)) if q else [])
            if method == "POST" and url.path == "/api/channel":
                length = min(int(self.headers.get("Content-Length") or 0), 10_000)
                body = json.loads(self.rfile.read(length) or b"{}")
                return self._json(200, twitch_call(api_set_channel(body)))
        except twitch_api.TwitchError as exc:
            return self._json(502, {"error": str(exc)})
        except (OSError, ValueError, KeyError) as exc:
            return self._json(500, {"error": f"{exc.__class__.__name__}: {exc}"})
        return self._json(404, {"error": "inconnu"})

    def do_GET(self) -> None:
        if self.path.startswith("/api/"):
            return self._api("GET")
        return super().do_GET()

    def do_POST(self) -> None:
        if self.path.startswith("/api/"):
            return self._api("POST")
        self.send_error(405)

    def end_headers(self) -> None:
        self.send_header("Cache-Control", "no-store")  # les modifications des pages sont prises tout de suite
        super().end_headers()


def start_http(log: logging.Logger) -> ThreadingHTTPServer | None:
    handler = functools.partial(QuietHandler, directory=str(OVERLAYS_DIR))
    deadline = time.monotonic() + 10  # l'ancienne version du service peut encore tenir le port
    while True:
        try:
            server = ThreadingHTTPServer(("127.0.0.1", PORT), handler)
            break
        except OSError as exc:
            if time.monotonic() > deadline:
                log.info("port %s indisponible (%s) : pages web non servies", PORT, exc)
                return None
            time.sleep(0.5)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    log.info("pages servies sur %s", url(""))
    return server


# --------------------------------------------------------------------------- clips Twitch

class ClipMaker:
    def __init__(self, log: logging.Logger):
        self.log = log
        self.last_request = self._read()
        self.busy = False

    @staticmethod
    def _read() -> str:
        try:
            return CLIP_REQUEST_FILE.read_text(encoding="utf-8").strip()
        except OSError:
            return ""

    def step(self, client) -> None:
        request = self._read()
        if not request or request == self.last_request:
            return
        self.last_request = request
        if self.busy:
            return
        live = client.send("GetStreamStatus", raw=True).get("outputActive")
        if not live:
            self.log.info("F8 : pas de clip Twitch, le stream n'est pas lancé")
            return
        self.busy = True
        threading.Thread(target=self._create, daemon=True).start()

    def _create(self) -> None:
        try:
            link = twitch_call(lambda client, cfg: client.create_clip())
            with CLIPS_FILE.open("a", encoding="utf-8") as f:
                f.write(f"{datetime.now():%Y-%m-%d %H:%M:%S}  {link}\n")
            self.log.info("clip Twitch créé : %s", link)
        except (twitch_api.TwitchError, OSError, ValueError, KeyError) as exc:
            self.log.info("clip Twitch impossible : %s", exc)
        finally:
            self.busy = False


# --------------------------------------------------------------------------- plein cadre

class GameFitter:
    """Rogne le haut et le bas de la capture du jeu quand elle est plus haute que le canevas.

    Un ecran 16:10 (2560x1600...) donne une image plus haute que le stream 16:9 : reduite pour
    tenir, elle laisse des bandes noires sur les cotes. Les jeux en 16:9 sur un tel ecran ajoutent
    souvent eux-memes des bandes en haut et en bas : on les enleve ainsi aussi.
    On ne touche pas a un rognage fait a la main (gauche/droite, ou haut different du bas).
    """
    SOURCE = "Capture du jeu"
    EVERY = 2.0

    def __init__(self, log: logging.Logger):
        self.log = log
        self.next_check = 0.0
        self.canvas = None

    def step(self, client) -> None:
        now = time.monotonic()
        if now < self.next_check:
            return
        self.next_check = now + self.EVERY
        if self.canvas is None:
            video = client.send("GetVideoSettings", raw=True)
            self.canvas = (video["baseWidth"], video["baseHeight"])
        scene = (load_config().get("scenes") or {}).get("game") or "Jeu"
        try:
            item = client.send("GetSceneItemId", {"sceneName": scene, "sourceName": self.SOURCE},
                               raw=True)["sceneItemId"]
        except Exception as exc:
            if getattr(exc, "code", None) is not None:
                return  # pas de capture du jeu dans la scene
            raise
        t = client.send("GetSceneItemTransform", {"sceneName": scene, "sceneItemId": item},
                        raw=True)["sceneItemTransform"]
        src_w, src_h = t["sourceWidth"], t["sourceHeight"]
        if src_w <= 0 or src_h <= 0:
            return  # jeu pas encore capture
        if t["cropLeft"] or t["cropRight"] or t["cropTop"] != t["cropBottom"]:
            return  # rognage manuel
        cw, ch = self.canvas
        target_h = src_w * ch / cw
        crop = max(0, round((src_h - target_h) / 2)) if src_h - target_h > 2 else 0
        if crop == t["cropTop"]:
            return
        client.send("SetSceneItemTransform", {"sceneName": scene, "sceneItemId": item,
                    "sceneItemTransform": {"cropTop": crop, "cropBottom": crop}}, raw=True)
        self.log.info("capture du jeu %dx%d : %d px rognés en haut et en bas", src_w, src_h, crop)


# --------------------------------------------------------------------------- boucle

def setup_log() -> logging.Logger:
    DATA_DIR.mkdir(exist_ok=True)
    if LOG_FILE.exists() and LOG_FILE.stat().st_size > 512_000:
        LOG_FILE.replace(LOG_FILE.with_suffix(".log.old"))
    log = logging.getLogger("strim.service")
    log.setLevel(logging.INFO)
    handler = logging.FileHandler(LOG_FILE, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(message)s", "%Y-%m-%d %H:%M:%S"))
    log.addHandler(handler)
    logging.getLogger("obsws_python").setLevel(logging.CRITICAL)
    return log


def run() -> int:
    log = setup_log()
    me = str(os.getpid())
    current = read_heartbeat()
    if current and current[1] == VERSION:
        return 0  # deja lance
    HEARTBEAT_FILE.write_text(f"{me} {VERSION}", encoding="utf-8")  # une ancienne version s'arretera d'elle-meme
    log.info("démarrage v%s (pid %s)", VERSION, me)
    start_http(log)
    deaths = death_watch.DeathWatcher(log)
    clips = ClipMaker(log)
    fitter = GameFitter(log)
    rank = valorant_rank.RankWatcher(log)
    client = None
    connected_once = False
    started = time.monotonic()
    last_beat = 0.0
    while True:
        now = time.monotonic()
        if now - last_beat > 1:
            last_beat = now
            try:
                owner = HEARTBEAT_FILE.read_text(encoding="utf-8").split(" ")[0]
            except OSError:
                owner = me
            if owner != me:
                log.info("une autre instance a pris le relais, arrêt")
                return 0
            HEARTBEAT_FILE.write_text(f"{me} {VERSION}", encoding="utf-8")
        try:
            if client is None:
                client = connect_obs()
                connected_once = True
            deaths.step(client)
            clips.step(client)
            fitter.step(client)
            rank.step(client)
        except Exception as exc:
            if getattr(exc, "code", None) is not None:  # requete refusee : la connexion reste bonne
                log.info("requête OBS refusée (%s)", exc)
            else:
                client = None
                # Lance juste avant OBS par ./strim : on lui laisse le temps de demarrer.
                if not obs_running() and (connected_once or time.monotonic() - started > OBS_START_GRACE):
                    log.info("OBS fermé, arrêt")
                    return 0
                time.sleep(3)
        time.sleep(LOOP_SECONDS)


def start_background(timeout: float = 15) -> str:
    """Lance le service sans fenetre (ou garde celui en cours) et attend que les pages repondent.
    Renvoie 'running', 'started' ou 'failed'."""
    current = read_heartbeat()
    status = "running"
    if not (current and current[1] == VERSION):
        python = Path(sys.executable)
        pythonw = python.with_name("pythonw.exe")
        flags = 0
        for name in ("DETACHED_PROCESS", "CREATE_NEW_PROCESS_GROUP", "CREATE_NO_WINDOW"):
            flags |= getattr(subprocess, name, 0)
        subprocess.Popen([str(pythonw if pythonw.exists() else python), str(Path(__file__).resolve())],
                         cwd=str(ROOT), creationflags=flags, close_fds=True,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        status = "started"
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url("music.json"), timeout=2) as resp:
                beat = read_heartbeat()
                if resp.status == 200 and beat and beat[1] == VERSION:
                    return status
        except OSError:
            pass
        time.sleep(0.5)
    return "failed"


if __name__ == "__main__":
    sys.exit(run())
