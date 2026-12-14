#!/usr/bin/env python3
"""strim : configure OBS pour le stream en une commande (via obs-websocket).

Exemples :
    ./strim                         garde le jeu deja selectionne, sans webcam
    ./strim valorant                capture VALORANT, sans webcam
    ./strim eldenring webcam 5min   Elden Ring + webcam, compte a rebours de 5 min sur le Starting soon
    ./strim eldenring 5min --live   idem, et lance le stream
    ./strim chemin/image.gif        change l'image de la scene Starting soon

Le script est idempotent : on peut le relancer autant de fois qu'on veut, il met
a jour les scenes et sources existantes au lieu de les dupliquer.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import secrets
import subprocess
import sys
import time
import urllib.parse
import uuid
from pathlib import Path

import service
import twitch_api
import valorant_rank

ROOT = Path(__file__).resolve().parent
CONFIG_FILE = ROOT / "config.json"
GAMES_FILE = ROOT / "games.json"
DATA_DIR = ROOT / "data"
STATE_FILE = DATA_DIR / "obs_state.txt"  # lu par obs/strim.lua
ACK_FILE = DATA_DIR / "obs_ack.txt"  # ecrit par obs/strim.lua
MUTED_FILE = DATA_DIR / "muted_by_strim.txt"  # ecrit par obs/strim.lua
LUA_SCRIPT = ROOT / "obs" / "strim.lua"
CHAT_HTML = ROOT / "overlays" / "chat.html"
SCREEN_HTML = ROOT / "overlays" / "screen.html"
ALERTS_HTML = ROOT / "overlays" / "alerts.html"
COUNTDOWN_HTML = ROOT / "overlays" / "countdown.html"
WEBCAM_FRAME_HTML = ROOT / "overlays" / "webcam_frame.html"
WEBCAM_MASK_FILE = DATA_DIR / "webcam_mask.png"
OBS_WS_CONFIG = Path(os.environ.get("APPDATA", "")) / "obs-studio" / "plugin_config" / "obs-websocket" / "config.json"
OBS_USER_INI = Path(os.environ.get("APPDATA", "")) / "obs-studio" / "user.ini"  # docks du navigateur
STREAM_DOCK_TITLE = "Stream"

# Noms des sources creees dans OBS (ceux du compteur et du compte a rebours sont aussi dans strim.lua).
SRC_GAME = "Capture du jeu"
SRC_WEBCAM = "Webcam"
SRC_CHAT = "Chat Twitch"
SRC_DEATHS = "Compteur de morts"
SRC_COUNTDOWN = "Compte à rebours"
SRC_ALERTS = "Alertes"
SRC_STARTING_BG = "Fond Starting soon"
SRC_MUSIC = "Musique"
SRC_WEBCAM_FRAME = "Cadre webcam"
SRC_GAME_AUDIO = "Son du jeu"
SRC_RANK = valorant_rank.SOURCE  # "Rang Valorant"
RANK_SIZE = 72  # icone du rang, en bas a gauche de la webcam (base 1080)
# Anciennes scenes Pause/Fin (versions precedentes) : supprimees si elles ne contiennent que nos sources.
LEGACY_SCENES = ("Pause", "Fin")
LEGACY_SOURCES = {"Fond Pause", "Fond Fin", "Chat Twitch (écrans)", "Alertes"}

DEFAULT_CONFIG = {
    "channel": None,
    "starting_soon": None,  # None = jamais demande, "" = ecran par defaut (overlays/screen.html)
    "scenes": {"starting": "Starting soon", "game": "Jeu"},
    "screens": {
        "starting": {"title": "STARTING SOON", "subtitle": "The stream is about to begin"},
    },
    "titles": {},
    "twitch": {"client_id": None, "access_token": None, "refresh_token": None},
    "last_game": None,
    "webcam_device": None,
    "auto_deaths": True,  # detection de l'ecran YOU DIED (death_watch.py)
    "music": True,  # musique choisie par le chat (overlays/music.html)
    "dock_token": None,  # jeton secret du panneau « Stream » (titre/jeu Twitch)
    "henrikdev_key": None,  # cle de l'API HenrikDev (rang Valorant), --cle-henrikdev
    "valorant_accounts": {},  # region -> Riot ID, ex. {"na": "Pseudo#TAG"}
    "valorant_account": None,  # region du compte dont on affiche le rang, --valo-compte
}
# Noms de la scene creee par defaut par OBS selon la langue : renommee en scene de jeu.
OBS_DEFAULT_SCENE_NAMES = ("Scène", "Scene", "Szene", "Escena", "Cena", "Scena")
# Services d'alertes tiers reconnus a l'URL de leur source navigateur.
ALERT_HOSTS = ("streamelements.com", "streamlabs.com", "streamlabs.tv", "throne.com", "fourthwall.com")
DEFAULT_OVERLAY = {"top": 30, "bottom": 900}
IMAGE_EXT = {".gif", ".png", ".jpg", ".jpeg", ".bmp", ".webp", ".tga"}
VIDEO_EXT = {".mp4", ".webm", ".mov", ".mkv"}
WEBCAM_WORDS = {"webcam", "cam", "camera"}
DEATHS_WORDS = {"morts", "mort", "deaths"}
DURATION_RE = re.compile(r"^(\d+)\s*(h|m|mn|min|s)?$", re.IGNORECASE)
RESOLUTIONS = {"936p": (1664, 936), "1080p": (1920, 1080), "720p": (1280, 720)}
REPLAY_SECONDS = 30
OBS_START_TIMEOUT = 60  # secondes laissees a OBS pour demarrer

# Filtres du micro, dans cet ordre : reduction de bruit, compresseur, limiteur.
MIC_FILTERS = [
    ("Strim - Réduction de bruit", "noise_suppress_filter", {"method": "rnnoise"}),
    ("Strim - Compresseur", "compressor_filter", {
        "ratio": 4.0, "threshold": -18.0, "attack_time": 6, "release_time": 60,
        "output_gain": 14.0, "sidechain_source": "none"}),  # +14 dB : voix plus forte
    ("Strim - Limiteur", "limiter_filter", {"threshold": -3.0, "release_time": 60}),
]

# Son du bureau (jeu) : limiteur contre les pics (explosions...) ; niveaux du mixeur par defaut.
DESKTOP_FILTERS = [("Strim - Limiteur", "limiter_filter", {"threshold": -6.0, "release_time": 60})]
MIXER_DB = {"desktop": -8.0, "mic": 0.0, "music": -28.0}
# Anciens volumes par defaut : un curseur reste a l'une de ces valeurs = jamais touche, il suit le nouveau.
OLD_MIXER_DB = {"music": (-10.0, -14.0, -18.0)}

# Constantes OBS
ALIGN_TOP_LEFT = 5  # OBS_ALIGN_LEFT | OBS_ALIGN_TOP
ALIGN_TOP_RIGHT = 6  # OBS_ALIGN_RIGHT | OBS_ALIGN_TOP
ALIGN_TOP_CENTER = 4  # OBS_ALIGN_TOP
MUSIC_BOX_H = 340  # hauteur de la source Musique (annonces + bandeau), base 1080
MUSIC_CARD_H = 80  # hauteur du bandeau seul
WEBCAM_CROP = 0.15  # part de l'image camera rognee a gauche et a droite
WEBCAM_RADIUS = 18  # coins arrondis de la webcam (px, base 1080)
WEBCAM_RING = 5  # epaisseur du liseré du cadre
WEBCAM_GLOW = 22  # marge du halo autour du cadre
CHAT_MIN_H = 160
WINDOW_PRIORITY_EXE = 2
# Page de controle : changer de scene et lancer/couper le stream (window.obsstudio, niveau "tout").
WEBPAGE_CONTROL_ALL = 5


class StrimError(Exception):
    """Erreur affichee proprement a l'utilisateur, sans trace Python."""


def info(msg: str) -> None:
    print(f"  [ok] {msg}")


def warn(msg: str) -> None:
    print(f"  [!!] {msg}")


def norm(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", text.lower())


# --------------------------------------------------------------------------- config

def load_json(path: Path, default):
    if not path.exists():
        return default
    with path.open(encoding="utf-8") as f:
        return json.load(f)


def save_json(path: Path, data) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
        f.write("\n")
    tmp.replace(path)


def deep_merge(default: dict, override: dict) -> dict:
    merged = dict(default)
    for key, value in override.items():
        merged[key] = deep_merge(default[key], value) if isinstance(default.get(key), dict) and isinstance(value, dict) else value
    return merged


def load_config() -> dict:
    cfg = deep_merge(DEFAULT_CONFIG, load_json(CONFIG_FILE, {}))
    # Reglages des anciennes scenes Pause/Fin, retirees.
    for key in ("pause_image", "end_image", "alerts_source"):
        cfg.pop(key, None)
    for key in ("pause", "end"):
        cfg["scenes"].pop(key, None)
        cfg["screens"].pop(key, None)
    return cfg


def ask(question: str) -> str:
    if not sys.stdin.isatty():
        raise StrimError(f"Information manquante ({question.strip()}) et pas de terminal pour la demander.")
    return input(question).strip().strip('"').strip("'")


def parse_channel(value: str) -> str:
    value = value.strip().rstrip("/")
    match = re.search(r"twitch\.tv/(?:popout/)?([A-Za-z0-9_]+)", value)
    name = match.group(1) if match else value.lstrip("@#")
    if not re.fullmatch(r"[A-Za-z0-9_]{3,25}", name):
        raise StrimError(f"Nom de chaîne Twitch invalide : {value!r}")
    return name.lower()


def check_media(path_str: str) -> str:
    path = Path(path_str).expanduser().resolve()
    if not path.is_file():
        raise StrimError(f"Fichier introuvable : {path}")
    if path.suffix.lower() not in IMAGE_EXT | VIDEO_EXT:
        raise StrimError(f"Format non géré : {path.suffix} (image ou vidéo attendue)")
    return str(path)


def parse_duration(text: str) -> int | None:
    match = DURATION_RE.match(text.strip())
    if not match:
        return None
    value, unit = int(match.group(1)), (match.group(2) or "m").lower()
    return value * {"h": 3600, "s": 1}.get(unit, 60)


# --------------------------------------------------------------------------- arguments

def parse_args(argv: list[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="strim",
        description="Configure OBS pour le stream : scènes, capture du jeu, chat, alertes, webcam, "
                    "compteur de morts, micro, clips et infos Twitch.",
        epilog="Exemples : ./strim   |   ./strim valorant   |   ./strim eldenring webcam 5min --live   |   "
               "./strim eldenring cam Petit elden ring en détente",
    )
    p.add_argument("items", nargs="*", metavar="jeu|webcam|morts|durée|image|titre",
                   help="un jeu (voir --jeux), 'webcam', 'morts' (force le compteur), une durée de compte "
                        "à rebours (5min, 90s, 10), le chemin de l'image Starting soon, puis le titre du "
                        "stream (tous les mots qui suivent, pour ce stream seulement)")
    p.add_argument("--live", action="store_true", help="lance le stream à la fin (sur Jeu ; sur le Starting soon pendant un compte à rebours)")
    p.add_argument("--titre", metavar="TEXTE", help="titre du stream, pour ce stream seulement "
                   "(comme les mots après le jeu)")
    p.add_argument("--twitch", action="store_true", help="connecte ton compte Twitch (catégorie et titre auto)")
    p.add_argument("--test-alerte", nargs="?", const="all", metavar="TYPE",
                   choices=["follow", "sub", "gift", "gifts", "cheer", "raid", "tip", "all"],
                   help="joue une alerte de test : follow, sub, gift, gifts, cheer, raid, tip ou all (défaut)")
    p.add_argument("--resolution", choices=sorted(RESOLUTIONS), help="résolution envoyée à Twitch")
    p.add_argument("--chaine", metavar="NOM", help="change la chaîne Twitch utilisée pour le chat")
    p.add_argument("--camera", metavar="NOM", help="choisit la webcam (partie du nom du périphérique)")
    p.add_argument("--jeux", action="store_true", help="liste les jeux connus et quitte")
    p.add_argument("--morts-auto", choices=["oui", "non"],
                   help="compte les morts tout seul en repérant l'écran YOU DIED (défaut : oui)")
    p.add_argument("--musique", choices=["oui", "non"],
                   help="musique choisie par le chat (!musique) ; défaut : oui")
    p.add_argument("--test-musique", metavar="COMMANDE",
                   help="envoie une commande au lecteur comme un viewer, ex. \"!style rock\"")
    p.add_argument("--pas-de-scene", action="store_true", help="ne change pas de scène à la fin")
    p.add_argument("--cle-henrikdev", metavar="CLE",
                   help="clé de l'API HenrikDev pour afficher ton rang Valorant (gratuite, voir README)")
    p.add_argument("--valo-compte", metavar="REGION",
                   help="compte Valorant dont on affiche le rang : na, eu... (ou Pseudo#TAG@region pour en ajouter un)")
    args = p.parse_args(argv)

    args.game = None
    args.webcam = False
    args.force_deaths = False
    args.image = None
    args.countdown = None
    title_words = []
    for item in args.items:
        low = item.lower()
        if title_words:  # le titre a commence : tout le reste en fait partie
            title_words.append(item)
        elif low in WEBCAM_WORDS:
            args.webcam = True
        elif low in DEATHS_WORDS:
            args.force_deaths = True
        elif parse_duration(item) is not None:
            args.countdown = parse_duration(item)
        elif Path(item).suffix.lower() in IMAGE_EXT | VIDEO_EXT or Path(item).is_file():
            args.image = check_media(item)
        elif args.game is None:
            args.game = item
        else:
            title_words.append(item)  # apres le jeu : debut du titre du stream
    if title_words and title_words[-1].lower() in WEBCAM_WORDS:  # ./strim valo Mon titre cam
        title_words.pop()
        args.webcam = True
    args.title = " ".join(title_words).strip() or (args.titre or "").strip() or None
    return args


# --------------------------------------------------------------------------- jeux

def find_game(games: dict, name: str):
    n = norm(name)
    for key, game in games.items():
        if key.startswith("_"):
            continue
        names = [key, game.get("name", ""), *game.get("aliases", [])]
        if n in (norm(x) for x in names):
            return key, game
    return None, None


def encode_window_part(text: str) -> str:
    # Meme encodage que OBS pour le champ "titre:classe:exe".
    return text.replace("#", "#22").replace(":", "#3A")


def decode_window_part(text: str) -> str:
    return text.replace("#3A", ":").replace("#22", "#")


def print_games(games: dict) -> None:
    print("Jeux connus (modifiable dans games.json) :")
    for key, g in games.items():
        if key.startswith("_"):
            continue
        aliases = ", ".join(g.get("aliases", []))
        deaths = "  [compteur de morts]" if g.get("deaths") else ""
        print(f"  {key:<14} {g['name']}{deaths}" + (f"   (alias : {aliases})" if aliases else ""))
    print("Un jeu absent de la liste est cherché parmi les fenêtres ouvertes : lance-le avant ./strim.")


# --------------------------------------------------------------------------- OBS

def obs_running() -> bool:
    if os.name != "nt":
        return True  # lancement automatique gere seulement sous Windows
    out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq obs64.exe", "/NH"],
                         capture_output=True, text=True, errors="replace").stdout
    return "obs64.exe" in out.lower()


OBS_LOGS_DIR = Path(os.environ.get("APPDATA", "")) / "obs-studio" / "logs"
OBS_EXIT_WAIT = 15  # secondes laissees a un OBS en cours de fermeture avant de le terminer


def obs_processes() -> list[dict]:
    """obs64.exe en cours : [{"pid", "window"}] (window = a une fenetre principale)."""
    if os.name != "nt":
        return []
    script = ("Get-Process obs64 -ErrorAction SilentlyContinue | "
              "ForEach-Object { \"$($_.Id) $([int]($_.MainWindowHandle -ne 0))\" }")
    out = subprocess.run(["powershell", "-NoProfile", "-Command", script], capture_output=True, text=True,
                         errors="replace").stdout
    return [{"pid": int(pid), "window": flag == "1"} for pid, flag in
            (line.split() for line in out.splitlines() if line.strip())]


def obs_log_says_closing() -> bool:
    """Le dernier journal d'OBS montre une fermeture commencee (sorties arretees, modules decharges)."""
    try:
        latest = max(OBS_LOGS_DIR.glob("*.txt"), key=lambda p: p.stat().st_mtime)
        tail = latest.read_text(encoding="utf-8", errors="replace")[-4000:]
    except (OSError, ValueError):
        return False
    return "[obs_module_unload] Shutting down" in tail or "==== Shutting down" in tail


def websocket_answers() -> bool:
    import socket
    port = load_json(OBS_WS_CONFIG, {}).get("server_port", 4455)
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            return True
    except OSError:
        return False


def clear_stuck_obs() -> None:
    """OBS ferme par l'utilisateur mais reste bloque en fermeture (plus de fenetre, WebSocket arrete,
    journal de fermeture) : on lui laisse OBS_EXIT_WAIT s, puis on termine ce processus pour relancer
    OBS. Un OBS ouvert, reduit ou en live ne remplit pas ces conditions et n'est jamais touche."""
    procs = obs_processes()
    if not procs or any(p["window"] for p in procs) or websocket_answers() or not obs_log_says_closing():
        return
    print(f"  ...  OBS est bloqué en cours de fermeture, attente ({OBS_EXIT_WAIT} s max)")
    deadline = time.monotonic() + OBS_EXIT_WAIT
    while time.monotonic() < deadline:
        if not obs_processes():
            return
        time.sleep(1)
    for p in obs_processes():
        if not p["window"]:
            subprocess.run(["taskkill", "/F", "/PID", str(p["pid"])], capture_output=True)
    # Le service de fond s'arrete quand OBS disparait : on l'attend, ./strim le relancera ensuite.
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline and service.read_heartbeat():
        time.sleep(0.5)
    warn("OBS restait bloqué en cours de fermeture : processus terminé, relance d'OBS")


def find_obs_exe() -> Path | None:
    candidates = []
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\OBS Studio") as key:
            candidates.append(Path(winreg.QueryValue(key, None)) / "bin" / "64bit" / "obs64.exe")
    except OSError:
        pass
    for base in (os.environ.get("ProgramFiles"), os.environ.get("ProgramFiles(x86)")):
        if base:
            candidates.append(Path(base) / "obs-studio" / "bin" / "64bit" / "obs64.exe")
    return next((c for c in candidates if c.is_file()), None)


def enable_websocket_config() -> None:
    """Active le serveur WebSocket dans la config d'OBS (a faire OBS ferme, sinon il l'ecrase)."""
    ws = load_json(OBS_WS_CONFIG, {})
    if ws.get("server_enabled") and (ws.get("server_password") or not ws.get("auth_required", True)):
        return
    ws.update(server_enabled=True, first_load=False)
    ws.setdefault("server_port", 4455)
    ws.setdefault("alerts_enabled", False)
    if ws.setdefault("auth_required", True) and not ws.get("server_password"):
        ws["server_password"] = secrets.token_urlsafe(12)
    OBS_WS_CONFIG.parent.mkdir(parents=True, exist_ok=True)
    save_json(OBS_WS_CONFIG, ws)
    info("Serveur WebSocket d'OBS activé")


def stream_dock_url(cfg: dict) -> str:
    # Fichier local (et non une page du service) : le panneau s'affiche meme si le service n'est pas
    # encore lance, et se connecte a lui des qu'il repond.
    return (ROOT / "overlays" / "stream.html").as_uri() + f"#token={cfg['dock_token']}"


def stream_dock_installed(cfg: dict) -> bool:
    docks = read_obs_docks()
    return any(d.get("title") == STREAM_DOCK_TITLE and d.get("url") == stream_dock_url(cfg) for d in docks or [])


def read_obs_docks() -> list | None:
    try:
        text = OBS_USER_INI.read_text(encoding="utf-8-sig")
    except OSError:
        return None
    match = re.search(r"^ExtraBrowserDocks=(.*)$", text, re.MULTILINE)
    try:
        return json.loads(match.group(1)) if match else []
    except ValueError:
        return None


def install_stream_dock(cfg: dict) -> bool:
    """Ajoute le panneau « Stream » (titre et jeu Twitch) aux docks d'OBS. OBS doit etre ferme :
    il reecrit user.ini en quittant. Renvoie True si le fichier a ete modifie."""
    docks = read_obs_docks()
    if docks is None or stream_dock_installed(cfg):
        return False
    old = next((d for d in docks if d.get("title") == STREAM_DOCK_TITLE), None)
    docks = [d for d in docks if d is not old]
    docks.append({"title": STREAM_DOCK_TITLE, "url": stream_dock_url(cfg),
                  "uuid": (old or {}).get("uuid") or str(uuid.uuid4())})
    line = "ExtraBrowserDocks=" + json.dumps(docks, ensure_ascii=False, separators=(",", ":"))
    text = OBS_USER_INI.read_text(encoding="utf-8-sig")
    if re.search(r"^ExtraBrowserDocks=", text, re.MULTILINE):
        text = re.sub(r"^ExtraBrowserDocks=.*$", lambda m: line, text, count=1, flags=re.MULTILINE)
    elif "[BasicWindow]" in text:
        text = text.replace("[BasicWindow]", "[BasicWindow]\n" + line, 1)
    else:
        text += f"\n[BasicWindow]\n{line}\n"
    OBS_USER_INI.write_text(text, encoding="utf-8-sig")
    return True


def obs_profile_dir() -> Path | None:
    try:
        text = OBS_USER_INI.read_text(encoding="utf-8-sig")
    except OSError:
        return None
    match = re.search(r"^ProfileDir=(.+)$", text, re.MULTILINE)
    path = OBS_USER_INI.parent / "basic" / "profiles" / (match.group(1).strip() if match else "")
    return path if match and (path / "basic.ini").is_file() else None


def obs_twitch_token_rejected(basic_ini: Path) -> bool:
    """True si OBS a un compte Twitch connecte (Parametres > Stream) dont Twitch refuse le jeton :
    c'est ce qui affiche « Echec du chargement des informations de la chaine ... 401 » au demarrage."""
    text = basic_ini.read_text(encoding="utf-8-sig")
    if not re.search(r"^\[Auth\]\s*^Type=Twitch", text, re.MULTILINE):
        return False
    match = re.search(r"^\[Twitch\]$(.*?)(?=^\[|\Z)", text, re.MULTILINE | re.DOTALL)
    token = re.search(r"^Token=(.+)$", match.group(1), re.MULTILINE) if match else None
    if not token:
        return True
    status, _ = twitch_api._request("GET", f"{twitch_api.AUTH}/validate",
                                    headers={"Authorization": f"OAuth {token.group(1).strip()}"})
    return status == 401


def fix_obs_twitch_account() -> None:
    """Deconnecte le compte Twitch d'OBS quand Twitch refuse son jeton (OBS ferme uniquement : il
    reecrit basic.ini en quittant). La cle de stream est gardee ; titre, jeu et chat passent par strim."""
    profile = obs_profile_dir()
    if profile is None:
        return
    basic_ini = profile / "basic.ini"
    try:
        if not obs_twitch_token_rejected(basic_ini):
            return
    except twitch_api.TwitchError:
        return  # Twitch injoignable : on ne touche a rien
    service_json = load_json(profile / "service.json", {})
    if not (service_json.get("settings") or {}).get("key"):
        warn("Le compte Twitch d'OBS est déconnecté (erreur 401) et aucune clé de stream n'est enregistrée : "
             "OBS > Paramètres > Stream > Déconnecter le compte, puis Connecter le compte.")
        return
    text = basic_ini.read_text(encoding="utf-8-sig")
    backup = basic_ini.with_name("basic.ini.bak-strim")
    if not backup.exists():
        backup.write_text(text, encoding="utf-8-sig")
    text = re.sub(r"^\[(Auth|Twitch)\]$.*?(?=^\[|\Z)", "", text, flags=re.MULTILINE | re.DOTALL)
    basic_ini.write_text(text, encoding="utf-8-sig")
    info("Compte Twitch d'OBS déconnecté (jeton refusé, erreur 401 au démarrage) ; clé de stream gardée. "
         "Titre et jeu : panneau Stream de strim")


def launch_obs() -> None:
    exe = find_obs_exe()
    if exe is None:
        raise StrimError("OBS n'est pas lancé et son installation est introuvable : lance OBS à la main.")
    enable_websocket_config()
    print("  ...  Lancement d'OBS")
    # OBS doit demarrer depuis son dossier (sinon il ne trouve pas ses fichiers) ; detache du terminal.
    subprocess.Popen([str(exe)], cwd=exe.parent, close_fds=True,
                     creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP)


class Obs:
    def __init__(self):
        try:
            import obsws_python as obsws
        except ImportError:
            raise StrimError("Module manquant : lance  python -m pip install -r requirements.txt")
        self._errors = (obsws.error.OBSSDKRequestError,)
        # Les erreurs attendues (source absente...) sont gerees ici : pas de traces dans la console.
        logging.getLogger("obsws_python").setLevel(logging.CRITICAL)
        launched = False
        if not obs_running():
            launch_obs()  # active aussi le WebSocket dans sa config tant qu'OBS est ferme
            launched = True
        ws = load_json(OBS_WS_CONFIG, {})
        port = ws.get("server_port", 4455)
        password = ws.get("server_password", "") if ws.get("auth_required", True) else ""
        deadline = time.monotonic() + (OBS_START_TIMEOUT if launched else 0)
        while True:
            try:
                self.client = obsws.ReqClient(host="localhost", port=port, password=password, timeout=5)
                break
            except Exception as exc:  # connexion refusee, mauvais mot de passe, timeout...
                if time.monotonic() < deadline:
                    time.sleep(1)  # OBS est en train de demarrer
                    continue
                raise StrimError(
                    f"Impossible de joindre OBS sur le port {port} ({exc.__class__.__name__}).\n"
                    "  Active le serveur WebSocket d'OBS :\n"
                    "  OBS > Outils > Paramètres du serveur WebSocket > Activer le serveur WebSocket > Appliquer."
                )
        # Juste apres son lancement, OBS accepte la connexion avant d'avoir charge ses scenes (code 207).
        while True:
            try:
                self.call("GetVersion")
                break
            except self._errors as exc:
                if getattr(exc, "code", None) != 207 or time.monotonic() > deadline + OBS_START_TIMEOUT:
                    raise
                time.sleep(0.5)
        if launched:
            info("OBS lancé")

    def call(self, request: str, **data) -> dict:
        return self.client.send(request, data or None, raw=True) or {}

    def try_call(self, request: str, **data):
        try:
            return self.call(request, **data)
        except self._errors:
            return None

    # -- helpers ---------------------------------------------------------------
    def inputs(self) -> dict[str, str]:
        return {i["inputName"]: i["unversionedInputKind"] for i in self.call("GetInputList")["inputs"]}

    def scene_names(self) -> list[str]:
        return [s["sceneName"] for s in self.call("GetSceneList")["scenes"]]

    def ensure_input(self, scene: str, name: str, kind: str, settings: dict, *, enabled: bool = True,
                     replace_other_kind: bool = False) -> int:
        """Cree la source si besoin (sinon met a jour ses reglages) et la place dans la scene."""
        existing = self.inputs().get(name)
        if existing and existing != unversioned(kind):
            if not replace_other_kind:
                raise StrimError(f"La source {name!r} existe déjà mais n'est pas du bon type "
                                 f"({existing} au lieu de {unversioned(kind)}). Renomme-la ou supprime-la.")
            # RemoveInput seul ne suffit pas toujours : on retire d'abord la source de chaque scene.
            for other in self.scene_names():
                found = self.try_call("GetSceneItemId", sceneName=other, sourceName=name)
                if found:
                    self.call("RemoveSceneItem", sceneName=other, sceneItemId=found["sceneItemId"])
            self.try_call("RemoveInput", inputName=name)
            # La suppression est asynchrone : on attend que le nom soit libere avant de recreer la source.
            deadline = time.monotonic() + 5
            while name in self.inputs() and time.monotonic() < deadline:
                time.sleep(0.1)
            existing = None
        if existing:
            if settings:
                self.call("SetInputSettings", inputName=name, inputSettings=settings, overlay=True)
            found = self.try_call("GetSceneItemId", sceneName=scene, sourceName=name)
            item_id = found["sceneItemId"] if found else self.call(
                "CreateSceneItem", sceneName=scene, sourceName=name, sceneItemEnabled=enabled)["sceneItemId"]
        else:
            item_id = self.call("CreateInput", sceneName=scene, inputName=name, inputKind=kind,
                                inputSettings=settings, sceneItemEnabled=enabled)["sceneItemId"]
        self.call("SetSceneItemEnabled", sceneName=scene, sceneItemId=item_id, sceneItemEnabled=enabled)
        return item_id

    def place(self, scene: str, item_id: int, x: float, y: float, w: float | None = None,
              h: float | None = None, *, bounds: str = "OBS_BOUNDS_NONE", alignment: int = ALIGN_TOP_LEFT,
              crop: tuple[int, int, int, int] = (0, 0, 0, 0)) -> None:
        transform = {
            "positionX": x, "positionY": y, "alignment": alignment, "rotation": 0,
            "cropLeft": crop[0], "cropTop": crop[1], "cropRight": crop[2], "cropBottom": crop[3],
            "boundsType": bounds,
        }
        if bounds == "OBS_BOUNDS_NONE":
            transform.update(scaleX=1.0, scaleY=1.0)
        else:
            transform.update(boundsWidth=float(w), boundsHeight=float(h), boundsAlignment=0)
        self.call("SetSceneItemTransform", sceneName=scene, sceneItemId=item_id, sceneItemTransform=transform)
        self.call("SetSceneItemLocked", sceneName=scene, sceneItemId=item_id, sceneItemLocked=True)

    def to_top(self, scene: str, item_id: int) -> None:
        count = len(self.call("GetSceneItemList", sceneName=scene)["sceneItems"])
        self.call("SetSceneItemIndex", sceneName=scene, sceneItemId=item_id, sceneItemIndex=count - 1)

    def hide(self, scene: str, name: str) -> None:
        found = self.try_call("GetSceneItemId", sceneName=scene, sourceName=name)
        if found:
            self.call("SetSceneItemEnabled", sceneName=scene, sceneItemId=found["sceneItemId"], sceneItemEnabled=False)

    def list_items(self, input_name: str, prop: str) -> list[dict]:
        res = self.try_call("GetInputPropertiesListPropertyItems", inputName=input_name, propertyName=prop)
        return res["propertyItems"] if res else []


def page_url(page: Path, query: str = "") -> str:
    """Adresse d'une page locale ; v= change quand le fichier change, pour qu'OBS recharge la page."""
    version = f"v={int(page.stat().st_mtime)}"
    return f"{page.as_uri()}?{query + '&' if query else ''}{version}"


def unversioned(kind: str) -> str:
    return re.sub(r"_v\d+$", "", kind)


def resolve_kind(kinds: list[str], base: str) -> str:
    """Renvoie l'identifiant versionne le plus recent (ex. text_gdiplus -> text_gdiplus_v3)."""
    candidates = [k for k in kinds if k == base or re.fullmatch(re.escape(base) + r"_v\d+", k)]
    if not candidates:
        raise StrimError(f"Type OBS indisponible : {base}")
    return max(candidates, key=lambda k: int(k.rsplit("_v", 1)[1]) if re.search(r"_v\d+$", k) else 1)


def letterbox_crop(path: str) -> tuple[int, int, int, int]:
    """Detecte les bandes noires d'une image/GIF pour les rogner (Pillow optionnel)."""
    try:
        from PIL import Image
    except ImportError:
        return (0, 0, 0, 0)
    try:
        with Image.open(path) as im:
            box = None
            frames = getattr(im, "n_frames", 1)
            for i in range(0, frames, max(1, frames // 20)):
                im.seek(i)
                b = im.convert("L").point(lambda v: 255 if v > 16 else 0).getbbox()
                if b:
                    box = b if box is None else (min(box[0], b[0]), min(box[1], b[1]),
                                                 max(box[2], b[2]), max(box[3], b[3]))
            if box is None:
                return (0, 0, 0, 0)
            return (box[0], box[1], im.width - box[2], im.height - box[3])
    except Exception:
        return (0, 0, 0, 0)


def text_style(size: int, align: str) -> dict:
    return {"font": {"face": "Arial Black", "size": size, "style": "Regular", "flags": 0},
            "color": 0xFFFFFFFF, "outline": True, "outline_size": max(2, size // 9),
            "outline_color": 0xFF000000, "align": align}


# --------------------------------------------------------------------------- scenes

def ensure_scenes(obs: Obs, cfg: dict) -> bool:
    """Cree les scenes manquantes ; renvoie True si au moins une a ete creee ou renommee."""
    names = obs.scene_names()
    before = set(names)
    scenes = cfg["scenes"]
    if scenes["game"] not in names:
        default = next((n for n in OBS_DEFAULT_SCENE_NAMES if n in names), None)
        if default:
            obs.call("SetSceneName", sceneName=default, newSceneName=scenes["game"])
            info(f"Scène {default!r} renommée en {scenes['game']!r}")
        else:
            obs.call("CreateScene", sceneName=scenes["game"])
            info(f"Scène {scenes['game']!r} créée")
    if scenes["starting"] not in names:
        obs.call("CreateScene", sceneName=scenes["starting"])
        info(f"Scène {scenes['starting']!r} créée")
    # Scenes Pause/Fin des versions precedentes : supprimees si elles ne contiennent que nos sources.
    for legacy in LEGACY_SCENES:
        if legacy in names and legacy not in scenes.values():
            items = {i["sourceName"] for i in obs.call("GetSceneItemList", sceneName=legacy)["sceneItems"]}
            if items <= LEGACY_SOURCES:
                obs.call("RemoveScene", sceneName=legacy)
                info(f"Scène {legacy!r} supprimée")
    return set(obs.scene_names()) != before


def looping_gif(path: str) -> str:
    """GIF sans boucle infinie (joue une fois puis se fige dans OBS) : copie qui boucle, dans data/.
    On ajoute juste le bloc NETSCAPE2.0 (boucle infinie) apres l'en-tete : images intactes."""
    data = Path(path).read_bytes()
    if data[:6] not in (b"GIF87a", b"GIF89a"):
        return path
    i = data.find(b"NETSCAPE2.0")
    if i != -1:
        if data[i + 13:i + 15] == b"\x00\x00":  # deja en boucle infinie
            return path
        data = data[:i + 13] + b"\x00\x00" + data[i + 15:]
    else:
        flags = data[10]
        start = 13 + (3 * 2 ** ((flags & 7) + 1) if flags & 0x80 else 0)
        data = b"GIF89a" + data[6:start] + b"\x21\xff\x0bNETSCAPE2.0\x03\x01\x00\x00\x00" + data[start:]
    out = DATA_DIR / f"boucle-{Path(path).name}"
    DATA_DIR.mkdir(exist_ok=True)
    if not out.exists() or out.read_bytes() != data:
        out.write_bytes(data)
    return str(out)


def setup_starting_background(obs: Obs, cfg: dict, kinds: list[str], W: int, H: int) -> None:
    """Fond du Starting soon : image/video fournie, sinon overlays/screen.html."""
    scene, name, media = cfg["scenes"]["starting"], SRC_STARTING_BG, cfg["starting_soon"]
    crop = (0, 0, 0, 0)
    if media and Path(media).suffix.lower() in VIDEO_EXT:
        kind = resolve_kind(kinds, "ffmpeg_source")
        settings = {"is_local_file": True, "local_file": media, "looping": True, "restart_on_activate": True}
        label = Path(media).name
    elif media:
        kind = resolve_kind(kinds, "image_source")
        shown = looping_gif(media) if Path(media).suffix.lower() == ".gif" else media
        settings = {"file": shown, "unload": False}
        crop = letterbox_crop(media)
        label = Path(media).name
    else:
        kind = resolve_kind(kinds, "browser_source")
        texts = cfg["screens"]["starting"]
        query = urllib.parse.urlencode({"title": texts.get("title", ""), "subtitle": texts.get("subtitle", ""),
                                        "channel": cfg["channel"]})
        settings = {"is_local_file": False, "url": page_url(SCREEN_HTML, query), "width": W, "height": H,
                    "css": "", "reroute_audio": True, "shutdown": True}
        label = "écran par défaut"
    item = obs.ensure_input(scene, name, kind, settings, replace_other_kind=True)
    obs.place(scene, item, 0, 0, W, H, bounds="OBS_BOUNDS_SCALE_OUTER", crop=crop)
    obs.call("SetSceneItemIndex", sceneName=scene, sceneItemId=item, sceneItemIndex=0)
    extra = ", bandes noires rognées" if any(crop) else ""
    info(f"Scène {scene!r} : {label}{extra}")


def setup_screens(obs: Obs, cfg: dict, kinds: list[str], W: int, H: int, countdown: int | None) -> None:
    s = W / 1920
    setup_starting_background(obs, cfg, kinds, W, H)

    # Page de controle (overlays/countdown.html) : compte a rebours, et execution des raccourcis F10
    # (changer de scene) et Shift+F10 (stream) envoyes par strim.lua. Passer par la page evite tout
    # appel bloquant depuis un raccourci, qui pourrait figer OBS.
    scene = cfg["scenes"]["starting"]
    query = urllib.parse.urlencode({"end": int(time.time()) + countdown if countdown else 0, "from": scene,
                                    "to": cfg["scenes"]["game"], "size": round(64 * s)})
    item = obs.ensure_input(scene, SRC_COUNTDOWN, resolve_kind(kinds, "browser_source"), {
        "is_local_file": False, "url": page_url(COUNTDOWN_HTML, query), "width": W, "height": round(200 * s),
        "css": "", "shutdown": False, "restart_when_active": False,
        "webpage_control_level": WEBPAGE_CONTROL_ALL}, replace_other_kind=True)
    obs.place(scene, item, 0, 0)


HELPER_WINDOW_CLASSES = ("d3dproxywindow", "consolewindowclass", "crashreport", "launcher", "splash")


def window_score(value: str, game: dict) -> int:
    """Plus le score est haut, plus la fenetre ressemble a la fenetre principale du jeu."""
    title, cls, _exe = (decode_window_part(p) for p in (value.split(":") + ["", ""])[:3])
    score = 0
    if game.get("window_class") and game["window_class"].lower() in cls.lower():
        score += 4
    if game.get("title") and title.strip().lower() == game["title"].strip().lower():
        score += 2
    if any(h in cls.lower() for h in HELPER_WINDOW_CLASSES):
        score -= 8
    if title.strip():
        score += 1
    return score


def resolve_game(obs: Obs, games: dict, wanted: str | None, cfg: dict):
    """Renvoie (cle, jeu, reglages de capture ou None si on garde la capture actuelle)."""
    if wanted is None:
        key = cfg.get("last_game")
        game = games.get(key) if key else None
        return (key, game, None) if game else (None, None, None)

    key, game = find_game(games, wanted)
    windows = obs.list_items(SRC_GAME, "window")
    if game is None:
        # Jeu inconnu : on le cherche parmi les fenetres ouvertes.
        n = norm(wanted)
        for w in windows:
            title, _cls, exe = (decode_window_part(p) for p in (w["itemValue"].split(":") + ["", ""])[:3])
            if n and (n in norm(Path(exe).stem) or n in norm(title)):
                key = n
                game = {"name": title.strip() or Path(exe).stem, "exe": exe, "deaths": False, "aliases": []}
                games[key] = game
                save_json(GAMES_FILE, games)
                info(f"Nouveau jeu {game['name']!r} ({exe}) ajouté à games.json "
                     "(mets \"deaths\": true si c'est un souls-like)")
                break
        else:
            print_games(games)
            raise StrimError(f"Jeu inconnu : {wanted!r}. Lance-le avant ./strim, ou ajoute-le à games.json.")

    # Fenetre du jeu deja ouverte : on reprend ses titre/classe exacts.
    # Un jeu a parfois plusieurs fenetres (ex. Valorant : D3DProxyWindow, invisible) : on prend la vraie.
    candidates = [w["itemValue"] for w in windows if w["itemValue"].lower().endswith(":" + game["exe"].lower())]
    running = max(candidates, key=lambda value: window_score(value, game), default=None)
    window = running or ":".join(encode_window_part(game.get(k, "")) for k in ("title", "window_class", "exe"))
    if not running:
        warn(f"{game['name']} n'est pas lancé : la capture s'accrochera au jeu dès son démarrage.")
    settings = {"capture_mode": "window", "window": window, "priority": WINDOW_PRIORITY_EXE,
                "capture_cursor": False, "allow_transparency": False}
    return key, game, settings


def layout(W: int, game: dict | None, deaths: bool, webcam: bool, music: bool = False) -> dict:
    """Colonne de droite (tailles relatives a 1920x1080) : compteur de morts, musique collee au-dessus
    de la webcam, puis le chat. Avec overlay.webcam = "coin" (Valorant...), la webcam est dans le coin
    en bas a droite, la musique juste au-dessus, et le chat au-dessus de la musique.
    boxes["cam"] est la place de la webcam meme masquee : F12 l'affiche la."""
    s = W / 1920
    zone = {**DEFAULT_OVERLAY, **((game or {}).get("overlay") or {})}
    margin, col_w = round(30 * s), round(380 * s)
    x = W - margin - col_w
    y, bottom = round(zone["top"] * s), round(zone["bottom"] * s)
    gap, card_h, music_h = round(20 * s), round(MUSIC_CARD_H * s), round(MUSIC_BOX_H * s)
    # Hauteur selon l'image rognee (16:9 moins WEBCAM_CROP de chaque cote).
    cam_h = round(col_w / (16 / 9 * (1 - 2 * WEBCAM_CROP)))
    touch = max(2, round(WEBCAM_RING * s)) + round(3 * s)  # bas de la musique contre le liseré du cadre
    boxes = {}
    if deaths:
        boxes["deaths"] = (W - margin, y)
        y += round(95 * s)
    corner = str(zone.get("webcam", "")).lower() in ("coin", "corner")
    if corner:
        cam_y = round(1080 * s) - margin - cam_h
        chat_top, chat_bottom = y, (cam_y - touch - card_h - round(12 * s)) if music else cam_y - gap
    else:
        cam_y = y + (card_h + touch if music else 0)
        # Webcam masquee : le chat monte jusqu'a la musique, F12 affiche la webcam par-dessus.
        chat_top, chat_bottom = (cam_y + cam_h + gap if webcam else cam_y), bottom
    boxes["cam"] = (x, cam_y, col_w, cam_h)
    if webcam:
        boxes["webcam"] = boxes["cam"]
    if music:
        # Bandeau du titre en bas de la boite ; la zone au-dessus (transparente) sert aux annonces.
        music_bottom = cam_y - touch
        top = max(0, music_bottom - music_h)
        boxes["music"] = (x, top, col_w, music_bottom - top)
    boxes["chat"] = (x, chat_top, col_w, max(chat_bottom - chat_top, round(CHAT_MIN_H * s)))
    return boxes


def setup_game_scene(obs: Obs, cfg: dict, args, kinds: list[str], W: int, H: int, games: dict):
    scene = cfg["scenes"]["game"]

    # Capture du jeu (creee d'abord, pour pouvoir lister les fenetres ouvertes).
    is_new = SRC_GAME not in obs.inputs()
    item = obs.ensure_input(scene, SRC_GAME, resolve_kind(kinds, "game_capture"),
                            {"capture_mode": "any_fullscreen", "capture_cursor": False} if is_new else {})
    key, game, capture = resolve_game(obs, games, args.game, cfg)
    if capture:
        obs.call("SetInputSettings", inputName=SRC_GAME, inputSettings=capture, overlay=True)
        cfg["last_game"] = key
        info(f"Capture du jeu : {game['name']}")
    elif game:
        info(f"Capture du jeu inchangée : {game['name']}")
    elif is_new:
        info("Capture du jeu : premier jeu en plein écran (précise un jeu : ./strim <jeu>)")
    obs.place(scene, item, 0, 0, W, H, bounds="OBS_BOUNDS_SCALE_INNER")
    obs.call("SetSceneItemIndex", sceneName=scene, sceneItemId=item, sceneItemIndex=0)

    deaths = args.force_deaths or bool(game and game.get("deaths"))
    boxes = layout(W, game, deaths, args.webcam, music_wanted(cfg, game))
    cam_box = boxes["cam"]  # place de la webcam, meme masquee (F12)
    s = W / 1920

    # Chat Twitch (page locale, fond transparent).
    x, y, w, h = boxes["chat"]
    item = obs.ensure_input(scene, SRC_CHAT, resolve_kind(kinds, "browser_source"), {
        "is_local_file": False, "url": page_url(CHAT_HTML, f"channel={cfg['channel']}"),
        "width": w, "height": h, "css": "", "reroute_audio": True, "shutdown": False,
        "restart_when_active": False})
    obs.place(scene, item, x, y)
    info(f"Chat de twitch.tv/{cfg['channel']} : {w}x{h} à droite")

    # Compteur de morts (texte pilote par strim.lua).
    if deaths:
        is_new = SRC_DEATHS not in obs.inputs()
        style = text_style(round(52 * s), "right")
        item = obs.ensure_input(scene, SRC_DEATHS, resolve_kind(kinds, "text_gdiplus"),
                                {**style, "text": "MORTS : 0"} if is_new else style)
        obs.place(scene, item, *boxes["deaths"], alignment=ALIGN_TOP_RIGHT)
        info("Compteur de morts affiché")
    else:
        obs.hide(scene, SRC_DEATHS)

    # Webcam : visible seulement si demandee (F12 bascule) ; masquee, la camera est liberee.
    setup_webcam(obs, cfg, scene, kinds, cam_box, args.camera, visible=args.webcam)
    setup_rank(obs, cfg, scene, kinds, game, cam_box, s, visible=args.webcam)
    return key, game, boxes


def music_wanted(cfg: dict, game: dict | None) -> bool:
    """Musique du chat, sauf si coupee (--musique non) ou pour ce jeu ("music": false dans games.json)."""
    return bool(cfg.get("music", True)) and (game or {}).get("music", True) is not False


def setup_music(obs: Obs, cfg: dict, kinds: list[str], W: int, H: int, box, refresh: bool,
                game: dict | None = None) -> None:
    """Lecteur de musique choisi par le chat, partage par les deux scenes (pas de coupure en changeant)."""
    s = W / 1920
    # Jeu sans musique du chat (Elden Ring...) : pas de musique, et le son de la video du Starting
    # soon reste actif. Avec la musique, la video du Starting soon est muette (la musique la remplace).
    enabled = music_wanted(cfg, game)
    starting_video_sound(obs, not enabled)
    if not enabled and SRC_MUSIC not in obs.inputs():
        return
    x, y, w, h = box if box else (W - round(410 * s), H - round(MUSIC_BOX_H * s) - round(30 * s),
                                  round(380 * s), round(MUSIC_BOX_H * s))
    query = urllib.parse.urlencode({"channel": cfg["channel"], "size": round(20 * s),
                                    "v": int((ROOT / "overlays" / "music.html").stat().st_mtime)})
    settings = {"is_local_file": False, "url": service.url(f"music.html?{query}"), "width": w, "height": h,
                "css": "", "reroute_audio": True, "restart_when_active": False,
                "shutdown": not enabled}  # masquee, une source navigateur continuerait sinon de jouer
    browser = resolve_kind(kinds, "browser_source")
    is_new = SRC_MUSIC not in obs.inputs()
    positions = {"game": (x, y), "starting": (round(40 * s), H - h - round(40 * s))}
    for key, pos in positions.items():
        scene = cfg["scenes"][key]
        item = obs.ensure_input(scene, SRC_MUSIC, browser, settings, enabled=enabled)
        obs.place(scene, item, *pos)
        obs.call("SetSceneItemEnabled", sceneName=scene, sceneItemId=item, sceneItemEnabled=enabled)
    if not enabled:
        if cfg.get("music", True) and game:
            info(f"Pas de musique du chat sur {game['name']} : tu gardes celle du jeu, et le son du "
                 "Starting soon")
        else:
            info("Musique désactivée (./strim --musique oui pour la remettre)")
        return
    if is_new:  # ensuite F9 choisit si tu l'entends dans ton casque : on ne touche plus a ce reglage
        obs.call("SetInputAudioMonitorType", inputName=SRC_MUSIC, monitorType="OBS_MONITORING_TYPE_MONITOR_AND_OUTPUT")
    if set_default_volume(obs, SRC_MUSIC, MIXER_DB["music"], OLD_MIXER_DB["music"]):
        info(f"Volume de la musique : {MIXER_DB['music']:.0f} dB dans OBS")
    if refresh:  # le service vient de demarrer : la page n'avait pas pu se charger
        obs.try_call("PressInputPropertiesButton", inputName=SRC_MUSIC, propertyName="refreshnocache")
    info("Musique : les viewers choisissent le style (!musique), musique libre de droits NCS")


def starting_video_sound(obs: Obs, on: bool) -> None:
    """Son de la video du Starting soon : actif seulement quand il n'y a pas de musique du chat."""
    if obs.inputs().get(SRC_STARTING_BG) != "ffmpeg_source":
        return
    obs.call("SetInputMute", inputName=SRC_STARTING_BG, inputMuted=not on)
    info("Son de la vidéo du Starting soon : " + ("actif" if on else "coupé (la musique du chat le remplace)"))


def send_music_command(obs: Obs, text: str) -> None:
    obs.call("CallVendorRequest", vendorName="obs-browser", requestType="emit_event",
             requestData={"event_name": "strim-music-command", "event_data": {"user": "strim", "text": text}})
    info(f"Commande envoyée au lecteur : {text}")


def webcam_mask(source_w: int, source_h: int, side: int, radius: int) -> Path:
    """Masque PNG (taille de l'image camera) : rectangle arrondi sur la partie gardee apres rognage."""
    from PIL import Image, ImageDraw
    k = 4  # sur-echantillonnage pour des coins lisses
    img = Image.new("L", (source_w * k, source_h * k), 0)
    ImageDraw.Draw(img).rounded_rectangle((side * k, 0, (source_w - side) * k - 1, source_h * k - 1),
                                          radius=radius * k, fill=255)
    rgba = Image.new("RGBA", (source_w, source_h), (255, 255, 255, 0))
    rgba.putalpha(img.resize((source_w, source_h), Image.LANCZOS))
    DATA_DIR.mkdir(exist_ok=True)
    rgba.save(WEBCAM_MASK_FILE)
    return WEBCAM_MASK_FILE


def setup_rank(obs: Obs, cfg: dict, scene: str, kinds: list[str], game: dict | None, cam_box,
               s: float, visible: bool) -> None:
    """Icone du rang Valorant dans le coin en bas a gauche de la webcam (jeux avec "rank": "valorant").
    L'image est mise a jour par le service de fond (valorant_rank.py) ; F12 la masque avec la webcam."""
    if not (game and game.get("rank") == "valorant"):
        # Autre jeu : on retire l'icone de la scene (sinon F12 l'afficherait avec la webcam).
        found = obs.try_call("GetSceneItemId", sceneName=scene, sourceName=SRC_RANK)
        if found:
            obs.call("RemoveSceneItem", sceneName=scene, sceneItemId=found["sceneItemId"])
        return
    acc = valorant_rank.account(cfg)
    if not acc:
        warn("Rang Valorant : ajoute ton compte avec ./strim --valo-compte Pseudo#TAG@na")
        return
    icons = sorted(valorant_rank.ICONS_DIR.glob("*.png"), key=lambda f: f.stat().st_mtime)
    settings = {"unload": False}
    if SRC_RANK not in obs.inputs() and icons:
        settings["file"] = str(icons[-1])
    item = obs.ensure_input(scene, SRC_RANK, resolve_kind(kinds, "image_source"), settings, enabled=visible)
    x, y, _w, h = cam_box
    size, inset = round(RANK_SIZE * s), round(8 * s)
    obs.place(scene, item, x + inset, y + h - inset - size, size, size, bounds="OBS_BOUNDS_SCALE_INNER")
    obs.to_top(scene, item)
    region, name, tag = acc
    if cfg.get("henrikdev_key"):
        info(f"Rang Valorant de {name}#{tag} ({region.upper()}) en bas à gauche de la webcam, mis à jour "
             "toutes les 2 min (autre compte : ./strim --valo-compte eu)")
    else:
        warn("Rang Valorant : il manque la clé HenrikDev (gratuite) -> ./strim --cle-henrikdev HDEV-... "
             "(voir README)")


def setup_webcam(obs: Obs, cfg: dict, scene: str, kinds: list[str], box, wanted: str | None,
                 visible: bool) -> None:
    """Webcam rognee, coins arrondis et cadre. Toujours preparee (F12 l'affiche ou la masque),
    visible seulement avec ./strim webcam ; masquee, la camera est liberee."""
    item = obs.ensure_input(scene, SRC_WEBCAM, resolve_kind(kinds, "dshow_input"),
                            {"deactivate_when_not_showing": True}, enabled=False)
    devices = [d for d in obs.list_items(SRC_WEBCAM, "video_device_id") if d["itemValue"]]
    if wanted:
        cfg["webcam_device"] = wanted
    pref = (cfg.get("webcam_device") or "").lower()
    device = next((d for d in devices if pref and pref in d["itemName"].lower()), None) or \
        (devices[0] if devices else None)
    if device is None:
        if visible:
            warn("Aucune webcam détectée : source Webcam laissée masquée.")
        obs.hide(scene, SRC_WEBCAM_FRAME)
        return
    if pref and pref not in device["itemName"].lower():
        warn(f"Webcam {pref!r} introuvable, utilisation de {device['itemName']!r}")
    obs.call("SetInputSettings", inputName=SRC_WEBCAM, overlay=True,
             inputSettings={"video_device_id": device["itemValue"], "deactivate_when_not_showing": True})
    obs.call("SetSceneItemEnabled", sceneName=scene, sceneItemId=item, sceneItemEnabled=visible)

    # Rognage en pixels : il faut la resolution de la camera, connue une fois demarree (sinon la derniere).
    source_w = source_h = 0
    deadline = time.monotonic() + (5 if visible else 0)
    while True:
        t = obs.call("GetSceneItemTransform", sceneName=scene, sceneItemId=item)["sceneItemTransform"]
        source_w, source_h = int(t["sourceWidth"]), int(t["sourceHeight"])
        if source_w or time.monotonic() >= deadline:
            break
        time.sleep(0.25)
    if source_w:
        cfg["webcam_source_width"], cfg["webcam_source_height"] = source_w, source_h
    source_w = source_w or cfg.get("webcam_source_width") or 0
    source_h = source_h or cfg.get("webcam_source_height") or 0
    side = round(source_w * WEBCAM_CROP)
    x, y, w, h = box
    obs.place(scene, item, x, y, w, h, bounds="OBS_BOUNDS_SCALE_INNER", crop=(side, 0, side, 0))

    s = obs.call("GetVideoSettings")["baseWidth"] / 1920
    radius, ring, glow = round(WEBCAM_RADIUS * s), max(2, round(WEBCAM_RING * s)), round(WEBCAM_GLOW * s)
    if source_w and source_h:
        # Coins arrondis : masque applique a l'image camera (avant le rognage de la scene).
        mask = webcam_mask(source_w, source_h, side, round(radius * source_h / h))
        filter_kinds = (obs.try_call("GetSourceFilterKindList") or {}).get("sourceFilterKinds") or ["mask_filter_v2"]
        ensure_filters(obs, SRC_WEBCAM, [("Strim - Coins arrondis", "mask_filter",
                                          {"type": "mask_alpha_filter.effect", "image_path": str(mask)})],
                       filter_kinds)
    # Cadre doux par-dessus (page locale), un peu plus grand que la webcam.
    pad = ring + glow
    query = urllib.parse.urlencode({"radius": radius, "ring": ring, "glow": glow})
    frame = obs.ensure_input(scene, SRC_WEBCAM_FRAME, resolve_kind(kinds, "browser_source"), {
        "is_local_file": False, "url": page_url(WEBCAM_FRAME_HTML, query), "width": w + 2 * pad,
        "height": h + 2 * pad, "css": "", "shutdown": False, "restart_when_active": False}, enabled=visible)
    obs.place(scene, frame, x - pad, y - pad)
    obs.to_top(scene, frame)
    obs.call("SetSceneItemEnabled", sceneName=scene, sceneItemId=frame, sceneItemEnabled=visible)

    state = "affichée" if visible else "prête, masquée (F12 pour l'afficher)"
    crop_note = f", rognée de {round(WEBCAM_CROP * 100)} % à gauche et à droite" if source_w else \
        " (résolution inconnue, pas de rognage : lance ./strim webcam une fois)"
    info(f"Webcam : {device['itemName']} {state}{crop_note}, coins arrondis et cadre")


def is_third_party_alert(obs: Obs, name: str) -> bool:
    url = obs.call("GetInputSettings", inputName=name)["inputSettings"].get("url") or ""
    return any(host in url for host in ALERT_HOSTS)


def setup_alerts(obs: Obs, cfg: dict, kinds: list[str], W: int, H: int, twitch) -> None:
    """Alertes video maison (overlays/alerts.html) au premier plan de toutes les scenes."""
    query = {"channel": cfg["channel"]}
    if twitch and twitch_api.FOLLOWS_SCOPE in twitch.scopes:
        # Jeton neuf (~4 h) pour les follows ; les abonnements EventSub survivent a son expiration.
        query.update(token=twitch.fresh_token(), client_id=cfg["twitch"]["client_id"], user_id=twitch.user_id)
    settings = {"is_local_file": False, "url": page_url(ALERTS_HTML, urllib.parse.urlencode(query)),
                "width": W, "height": H, "css": "", "shutdown": False, "restart_when_active": False,
                # Son des alertes via OBS : entendu sur le stream meme quand le son du bureau est coupe.
                "reroute_audio": True}
    browser = resolve_kind(kinds, "browser_source")
    for key in ("game", "starting"):
        scene = cfg["scenes"][key]
        item = obs.ensure_input(scene, SRC_ALERTS, browser, settings)
        obs.place(scene, item, 0, 0)
        obs.to_top(scene, item)
    obs.call("SetInputAudioMonitorType", inputName=SRC_ALERTS, monitorType="OBS_MONITORING_TYPE_MONITOR_AND_OUTPUT")
    follows = "follows inclus" if "token" in query else "sans les follows (./strim --twitch pour les ajouter)"
    info(f"Alertes vidéo : subs, gifts, bits, raids, {follows}")

    # Alertes d'un service tiers ajoutees a la main (StreamElements...) : masquees pour eviter les doublons.
    for name, kind in obs.inputs().items():
        if name != SRC_ALERTS and kind == "browser_source" and is_third_party_alert(obs, name):
            for scene in obs.scene_names():
                obs.hide(scene, name)
            obs.call("SetInputSettings", inputName=name, inputSettings={"shutdown": True}, overlay=True)
            info(f"{name!r} masquée (remplacée par les alertes maison ; réactivable dans OBS)")


def test_alerts(obs: Obs, kind: str) -> None:
    time.sleep(3)  # laisse la page des alertes (re)charger
    obs.call("CallVendorRequest", vendorName="obs-browser", requestType="emit_event",
             requestData={"event_name": "strim-test-alert", "event_data": {"type": kind}})
    info(f"Alerte de test envoyée : {kind}")


# --------------------------------------------------------------------------- audio, sortie, Twitch

def mic_inputs(obs: Obs) -> list[str]:
    special = obs.call("GetSpecialInputs")
    return [special[k] for k in ("mic1", "mic2", "mic3", "mic4") if special.get(k)]


def ensure_filters(obs: Obs, source: str, filters: list, kinds: list[str]) -> None:
    """Ajoute (ou met a jour) nos filtres en tete de la source, dans l'ordre donne."""
    existing = {f["filterName"] for f in obs.call("GetSourceFilterList", sourceName=source)["filters"]}
    for index, (name, base, settings) in enumerate(filters):
        if name in existing:
            obs.call("SetSourceFilterSettings", sourceName=source, filterName=name, filterSettings=settings,
                     overlay=True)
        else:
            obs.call("CreateSourceFilter", sourceName=source, filterName=name,
                     filterKind=resolve_kind(kinds, base), filterSettings=settings)
        obs.call("SetSourceFilterIndex", sourceName=source, filterName=name, filterIndex=index)


def set_default_volume(obs: Obs, name: str, db: float, old_defaults: tuple = ()) -> bool:
    """Regle le volume seulement si le curseur n'a jamais ete touche (0 dB, ou un ancien reglage par
    defaut de strim) : on respecte tes reglages."""
    current = obs.call("GetInputVolume", inputName=name)["inputVolumeDb"]
    if db == 0 or abs(current - db) < 0.01 or not any(abs(current - v) < 0.01 for v in (0.0, *old_defaults)):
        return False
    obs.call("SetInputVolume", inputName=name, inputVolumeDb=db)
    return True


def setup_audio(obs: Obs, cfg: dict, input_kinds: list[str]) -> None:
    """Micro : bruit, compresseur, limiteur. Son : celui du jeu seul si on connait son .exe, sinon le bureau."""
    res = obs.try_call("GetSourceFilterKindList")
    kinds = res["sourceFilterKinds"] if res else ["noise_suppress_filter_v2", "compressor_filter", "limiter_filter"]
    special = obs.call("GetSpecialInputs")
    mics = mic_inputs(obs)
    for mic in mics:
        ensure_filters(obs, mic, MIC_FILTERS, kinds)
        set_default_volume(obs, mic, MIXER_DB["mic"])
    if mics:
        info(f"Micro ({', '.join(mics)}) : réduction de bruit, compresseur, limiteur")

    desktops = [n for n in (special.get("desktop1"), special.get("desktop2")) if n]
    for name in desktops:
        ensure_filters(obs, name, DESKTOP_FILTERS, kinds)
        set_default_volume(obs, name, MIXER_DB["desktop"])

    # Fenetre capturee par « Capture du jeu » : son .exe sert aussi a capturer son son, et rien d'autre.
    capture = obs.call("GetInputSettings", inputName=SRC_GAME)["inputSettings"]
    window = capture.get("window", "") if capture.get("capture_mode") == "window" else ""
    exe = decode_window_part((window.split(":") + ["", ""])[2]) if window else ""
    app_kind = "wasapi_process_output_capture"
    game_audio = bool(exe) and any(k == app_kind or k.startswith(app_kind + "_v") for k in input_kinds)

    if game_audio:
        scene = cfg["scenes"]["game"]
        item = obs.ensure_input(scene, SRC_GAME_AUDIO, resolve_kind(input_kinds, app_kind),
                                {"window": window, "priority": WINDOW_PRIORITY_EXE})
        obs.call("SetSceneItemLocked", sceneName=scene, sceneItemId=item, sceneItemLocked=True)
        ensure_filters(obs, SRC_GAME_AUDIO, DESKTOP_FILTERS, kinds)
        set_default_volume(obs, SRC_GAME_AUDIO, MIXER_DB["desktop"])
        # Le son du bureau (Discord, navigateur, notifications...) ne part plus sur le stream.
        ours = set(MUTED_FILE.read_text(encoding="utf-8").splitlines()) if MUTED_FILE.exists() else set()
        muted = set(cfg.get("desktop_muted_by_strim") or [])
        for name in desktops:
            if name in ours:
                muted.add(name)  # coupe par le script Lua (Starting soon) : il ne doit plus le remettre
            elif not obs.call("GetInputMute", inputName=name)["inputMuted"]:
                obs.call("SetInputMute", inputName=name, inputMuted=True)
                muted.add(name)
        if ours & set(desktops):
            MUTED_FILE.write_text("\n".join(sorted(ours - set(desktops))), encoding="utf-8")
        cfg["desktop_muted_by_strim"] = sorted(muted)
        info(f"Son : uniquement celui du jeu ({Path(exe).name}), à {MIXER_DB['desktop']:+.0f} dB avec un "
             "limiteur ; son du bureau coupé (Discord, navigateur… ne passent pas sur le stream)")
    else:
        # Jeu inconnu (capture plein ecran) : on garde le son du bureau, sinon le stream serait muet.
        if SRC_GAME_AUDIO in obs.inputs():
            found = obs.try_call("GetSceneItemId", sceneName=cfg["scenes"]["game"], sourceName=SRC_GAME_AUDIO)
            if found:
                obs.call("SetSceneItemEnabled", sceneName=cfg["scenes"]["game"],
                         sceneItemId=found["sceneItemId"], sceneItemEnabled=False)
        for name in cfg.pop("desktop_muted_by_strim", None) or []:
            if name in desktops:
                obs.call("SetInputMute", inputName=name, inputMuted=False)
        if not exe:
            info(f"Son du bureau à {MIXER_DB['desktop']:+.0f} dB avec un limiteur (précise le jeu pour "
                 "n'envoyer que son son : ./strim <jeu>)")
        else:
            warn("Capture du son d'une application indisponible (OBS 28+ et Windows 10 2004+) : "
                 "tout le son du bureau part sur le stream.")


def profile_param(obs: Obs, category: str, name: str) -> str:
    return obs.call("GetProfileParameter", parameterCategory=category, parameterName=name).get("parameterValue") or ""


def set_profile_param(obs: Obs, category: str, name: str, value: str) -> None:
    obs.call("SetProfileParameter", parameterCategory=category, parameterName=name, parameterValue=value)


def setup_video(obs: Obs, resolution: str | None, streaming: bool) -> None:
    """Change la resolution de sortie si demande, sinon conseille 936p si 1080p60 a 6000 kb/s."""
    if resolution:
        width, height = RESOLUTIONS[resolution]
        if streaming:
            warn("Résolution non modifiée : impossible pendant un stream.")
        else:
            replay = obs.try_call("GetReplayBufferStatus") or {}
            if replay.get("outputActive"):
                obs.call("StopReplayBuffer")
                time.sleep(1)
            obs.call("SetVideoSettings", outputWidth=width, outputHeight=height)
            info(f"Résolution envoyée à Twitch : {width}x{height}")
    video = obs.call("GetVideoSettings")
    fps = video["fpsNumerator"] / max(1, video["fpsDenominator"])
    mode = profile_param(obs, "Output", "Mode") or "Simple"
    bitrate = profile_param(obs, "SimpleOutput", "VBitrate") if mode == "Simple" else ""
    if video["outputHeight"] >= 1080 and fps >= 50 and bitrate.isdigit() and int(bitrate) <= 6000:
        warn(f"1080p{fps:.0f} à {bitrate} kb/s : image plus nette en 936p sur Twitch -> ./strim --resolution 936p")


def setup_replay(obs: Obs) -> None:
    """Replay buffer : F6 (strim.lua) sauvegarde les 30 dernieres secondes dans le dossier Videos."""
    advanced = (profile_param(obs, "Output", "Mode") or "Simple") == "Advanced"
    category = "AdvOut" if advanced else "SimpleOutput"
    set_profile_param(obs, category, "RecRB", "true")
    set_profile_param(obs, category, "RecRBTime", str(REPLAY_SECONDS))
    if not advanced:
        set_profile_param(obs, category, "RecQuality", "Stream")  # meme encodage que le stream : 0 cout en plus
    # OBS ne cree le replay buffer qu'au demarrage (ou en validant ses Parametres).
    status = obs.try_call("GetReplayBufferStatus")
    if status is None or (not status["outputActive"] and obs.try_call("StartReplayBuffer") is None):
        warn("Replay buffer activé dans les réglages : redémarre OBS une fois pour que F6 (clip) marche.")
        return
    info(f"Clips : F6 sauvegarde les {REPLAY_SECONDS} dernières secondes")


def connect_twitch(cfg: dict):
    """Client Twitch si le compte est connecte (./strim --twitch), sinon None."""
    if not cfg["twitch"].get("access_token"):
        return None
    try:
        client = twitch_api.Twitch(cfg["twitch"])
    except twitch_api.TwitchError as exc:
        warn(f"Twitch : {exc}")
        return None
    if client.login != cfg["channel"]:
        warn(f"Compte Twitch connecté ({client.login}) différent de la chaîne du chat ({cfg['channel']})")
    if client.missing_scopes:
        warn("Autorisations Twitch à mettre à jour (follows, clips F8) : relance  ./strim --twitch")
    return client


DEATHS_MENTION_RE = re.compile(r"\s*[(\[]?\s*compteur de morts[^)\]]*[)\]]?", re.IGNORECASE)


def retitle(title: str, old_games: list[str], new_game: str, deaths: bool) -> str | None:
    """« Joueur MH sur Elden Ring (compteur de morts activé) » -> « Joueur MH sur VALORANT ».
    old_games : noms possibles de l'ancien jeu (categorie Twitch, catalogue), le plus long d'abord.
    None si le titre ne cite aucun d'eux (on n'invente pas de titre) ou ne change pas."""
    if not (title and new_game):
        return None
    new = None
    for old in sorted({g for g in old_games if g}, key=len, reverse=True):
        if norm(old) == norm(new_game):
            continue
        pattern = re.compile(r"\s*".join(re.escape(w) for w in old.split()), re.IGNORECASE)
        if pattern.search(title):
            new = pattern.sub(lambda m: new_game, title)
            break
    if new is None:
        return None
    if not deaths:
        new = DEATHS_MENTION_RE.sub("", new).strip()
    return new if new != title else None


def update_twitch(cfg: dict, client, game: dict | None, game_key: str | None, games: dict,
                  custom: str | None = None) -> None:
    if client is None:
        warn("Catégorie/titre Twitch non mis à jour : connecte ton compte une fois avec  ./strim --twitch")
        return
    # Priorite : titre donne pour ce stream (./strim jeu Mon titre), puis le titre par defaut du jeu
    # (games.json), puis le dernier titre mis pour ce jeu (panneau Stream). Le titre donne n'est pas garde.
    title = (custom or (game or {}).get("stream_title") or cfg["titles"].get(game_key or "")
             or cfg["titles"].get("default"))
    try:
        game_id, category = client.find_category(game.get("twitch_category") or game["name"]) if game else (None, None)
        if not title and game and game_key:
            # Pas de titre pour ce jeu : on reprend le titre actuel en y changeant le nom du jeu.
            current = client.get_channel()
            known = [current["game_name"]] + [n for g in games.values() if isinstance(g, dict)
                                              for n in (g.get("name"), g.get("twitch_category"))]
            title = retitle(current["title"], known, game.get("twitch_category") or game["name"],
                            bool(game.get("deaths")))
            # Titre actuel propre a un autre jeu (« Valo sur les serveurs canadiens »...) : on ne le
            # garde pas, on met le nom du jeu (a changer dans le panneau Stream).
            others = {norm(t) for k, g in games.items() if isinstance(g, dict) and k != game_key
                      for t in (g.get("stream_title"), cfg["titles"].get(k)) if t}
            if not title and norm(current["title"]) in others:
                title = game.get("twitch_category") or game["name"]
            if title:
                cfg["titles"][game_key] = title
        client.update_channel(game_id=game_id, title=title)
        parts = [f"catégorie {category!r}" if category else "", f"titre {title!r}" if title else ""]
        info("Twitch : " + ", ".join(p for p in parts if p))
    except twitch_api.TwitchError as exc:
        warn(f"Twitch : {exc}")


def sync_lua(cfg: dict) -> bool:
    """Transmet l'etat au script Lua (jeu, noms des scenes) et attend sa reponse."""
    (DATA_DIR / "deaths").mkdir(parents=True, exist_ok=True)
    nonce = uuid.uuid4().hex[:12]
    scenes = cfg["scenes"]
    lines = [f"game={cfg.get('last_game') or 'default'}",
             f"starting_scene={scenes['starting']}", f"game_scene={scenes['game']}",
             f"auto_deaths={1 if cfg.get('auto_deaths', True) else 0}", f"nonce={nonce}"]
    STATE_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        if ACK_FILE.exists() and ACK_FILE.read_text(encoding="utf-8").strip() == nonce:
            return True
        time.sleep(0.2)
    return False


def preflight(obs: Obs, cfg: dict) -> None:
    """Verifications rapides avant de lancer le stream."""
    service = obs.try_call("GetStreamServiceSettings") or {}
    if not (service.get("streamServiceSettings") or {}).get("key"):
        warn("Pas de clé de stream : OBS > Paramètres > Stream > Connecter le compte / clé de stream.")
    mics = mic_inputs(obs)
    if not mics:
        warn("Aucun micro configuré : OBS > Paramètres > Audio > Micro/Auxiliaire.")
    ours = set(MUTED_FILE.read_text(encoding="utf-8").splitlines()) if MUTED_FILE.exists() else set()
    ours |= set(cfg.get("desktop_muted_by_strim") or [])
    desktop = obs.call("GetSpecialInputs").get("desktop1")
    for name in [desktop, *mics]:
        if name and name not in ours and obs.call("GetInputMute", inputName=name)["inputMuted"]:
            warn(f"{name!r} est coupé dans OBS : pense à le réactiver.")


def fmt_duration(seconds: int) -> str:
    minutes, sec = divmod(seconds, 60)
    return f"{minutes} min {sec:02d} s" if minutes else f"{sec} s"


# --------------------------------------------------------------------------- main

def main(argv: list[str]) -> int:
    args = parse_args(argv)
    games = load_json(GAMES_FILE, {})
    if args.jeux:
        print_games(games)
        return 0

    cfg = load_config()
    if not cfg.get("dock_token"):
        cfg["dock_token"] = secrets.token_urlsafe(24)
    if args.chaine:
        cfg["channel"] = parse_channel(args.chaine)
    while not cfg["channel"]:
        try:
            cfg["channel"] = parse_channel(ask("Nom (ou lien) de ta chaîne Twitch : "))
        except StrimError as exc:
            print(exc)
    if args.image:
        cfg["starting_soon"] = args.image
    elif cfg["starting_soon"] is None:
        answer = ask("Image ou vidéo pour la scène Starting soon (glisse le fichier ici, Entrée = écran par défaut) : ")
        cfg["starting_soon"] = check_media(answer) if answer else ""
    if cfg["starting_soon"] and not Path(cfg["starting_soon"]).is_file():
        raise StrimError(f"Fichier introuvable : {cfg['starting_soon']} (redonne le chemin : ./strim <image>)")
    if args.morts_auto:
        cfg["auto_deaths"] = args.morts_auto == "oui"
    if args.musique:
        cfg["music"] = args.musique == "oui"
    if args.cle_henrikdev:
        cfg["henrikdev_key"] = args.cle_henrikdev.strip()
    if args.valo_compte:
        wanted = args.valo_compte.strip()
        if "@" in wanted:  # Pseudo#TAG@region : ajoute (ou remplace) le compte de cette region
            riot_id, region = wanted.rsplit("@", 1)
            if "#" not in riot_id:
                raise StrimError("Format : --valo-compte Pseudo#TAG@region (ex. Sho7#OSTI@na)")
            cfg.setdefault("valorant_accounts", {})[region.lower()] = riot_id
            wanted = region
        if wanted.lower() not in (cfg.get("valorant_accounts") or {}):
            raise StrimError(f"Pas de compte Valorant en {wanted!r} : ./strim --valo-compte Pseudo#TAG@{wanted.lower()}")
        cfg["valorant_account"] = wanted.lower()
    save_json(CONFIG_FILE, cfg)

    if args.twitch:
        try:
            login = twitch_api.connect(cfg["twitch"], ask)
        except twitch_api.TwitchError as exc:
            raise StrimError(str(exc))
        finally:
            save_json(CONFIG_FILE, cfg)
        info(f"Compte Twitch connecté : {login}")

    print("Configuration d'OBS...")
    clear_stuck_obs()
    if not obs_running():
        fix_obs_twitch_account()  # avant le lancement : OBS reecrit sa config en quittant
        dock_added = install_stream_dock(cfg)
    else:
        dock_added = False
        profile = obs_profile_dir()
        try:
            if profile and obs_twitch_token_rejected(profile / "basic.ini"):
                warn("Le compte Twitch connecté dans OBS est refusé par Twitch (erreur 401) : ferme OBS et "
                     "relance ./strim, qui le corrige en gardant ta clé de stream.")
        except twitch_api.TwitchError:
            pass
    # Service de fond avant OBS : le panneau « Stream » et la musique sont des pages qu'il sert, chargees
    # des l'ouverture d'OBS (sinon « Le serveur a refusé la connexion » dans le panneau).
    status = service.start_background()
    obs = Obs()
    version = obs.call("GetVersion")
    streaming = obs.call("GetStreamStatus")["outputActive"]
    setup_video(obs, args.resolution, streaming)
    video = obs.call("GetVideoSettings")
    W, H = video["baseWidth"], video["baseHeight"]
    kinds = obs.call("GetInputKindList", unversioned=False)["inputKinds"]
    info(f"OBS {version['obsVersion']} connecté, canevas {W}x{H}")

    ensure_scenes(obs, cfg)
    setup_screens(obs, cfg, kinds, W, H, args.countdown)
    game_key, game, boxes = setup_game_scene(obs, cfg, args, kinds, W, H, games)
    if status == "failed":
        warn("Service de fond injoignable : musique, morts automatiques et clips Twitch inactifs "
             "(voir data/service.log)")
    setup_music(obs, cfg, kinds, W, H, boxes.get("music"), refresh=status == "started", game=game)
    if dock_added:
        info("Panneau « Stream » ajouté à OBS (titre et jeu Twitch) : menu Docks > Stream")
    elif not stream_dock_installed(cfg):
        warn("Panneau « Stream » (titre et jeu Twitch) : il sera ajouté au prochain lancement d'OBS par "
             "./strim. Ou tout de suite : OBS > Docks > Docks de navigateur personnalisés, nom « Stream », "
             f"URL : {stream_dock_url(cfg)}")
    twitch = connect_twitch(cfg)
    setup_alerts(obs, cfg, kinds, W, H, twitch)
    setup_audio(obs, cfg, kinds)
    setup_replay(obs)
    save_json(CONFIG_FILE, cfg)

    if args.countdown:
        info(f"Compte à rebours : {fmt_duration(args.countdown)}, puis bascule automatique sur "
             f"{cfg['scenes']['game']!r}")
    if sync_lua(cfg):
        info("Script OBS actif : raccourcis, compteur de morts, son coupé pendant le Starting soon")
    else:
        warn("Le script OBS ne répond pas : raccourcis, compteur et coupure du son inactifs.")
        print(f"       Ajoute-le une fois : OBS > Outils > Scripts > + > {LUA_SCRIPT}")

    if game and game.get("death_screen") and (game.get("deaths") or args.force_deaths):
        if cfg["auto_deaths"]:
            info("Morts comptées automatiquement (écran YOU DIED). Désactiver : ./strim --morts-auto non")
        else:
            info("Morts automatiques désactivées (./strim --morts-auto oui pour les réactiver)")

    if args.game or args.title:
        update_twitch(cfg, twitch, game, game_key, games, custom=args.title)

    save_json(CONFIG_FILE, cfg)  # jetons Twitch eventuellement rafraichis
    preflight(obs, cfg)

    if streaming:
        info("Stream en cours : scène active inchangée")
    elif not args.pas_de_scene or args.live:
        # Par defaut on est en jeu ; le Starting soon seulement pendant un compte a rebours.
        target = cfg["scenes"]["starting" if args.countdown else "game"]
        obs.call("SetCurrentProgramScene", sceneName=target)
        info(f"Scène active : {target!r}")
    if args.live and not streaming:
        obs.call("StartStream")
        info("Stream lancé !")
    if args.test_alerte:
        test_alerts(obs, args.test_alerte)
    if args.test_musique:
        send_music_command(obs, args.test_musique)
    print("Prêt." + (f" Jeu : {game['name']}" if game else "")
          + "  Raccourcis : F10 Jeu <-> Starting soon, Shift+F10 stream (x2 pour couper), F6 clip, F8 clip Twitch, F9 musique dans ton casque, F12 webcam")
    return 0


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    try:
        sys.exit(main(sys.argv[1:]))
    except StrimError as exc:
        print(f"Erreur : {exc}", file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        sys.exit(130)
