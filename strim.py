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

import twitch_api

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
OBS_WS_CONFIG = Path(os.environ.get("APPDATA", "")) / "obs-studio" / "plugin_config" / "obs-websocket" / "config.json"

# Noms des sources creees dans OBS (ceux du compteur et du compte a rebours sont aussi dans strim.lua).
SRC_GAME = "Capture du jeu"
SRC_WEBCAM = "Webcam"
SRC_CHAT = "Chat Twitch"
SRC_CHAT_SCREENS = "Chat Twitch (écrans)"
SRC_DEATHS = "Compteur de morts"
SRC_COUNTDOWN = "Compte à rebours"
SRC_ALERTS = "Alertes"
SCREEN_SOURCES = {"starting": "Fond Starting soon", "pause": "Fond Pause", "end": "Fond Fin"}

DEFAULT_CONFIG = {
    "channel": None,
    "starting_soon": None,  # None = jamais demande, "" = ecran par defaut (overlays/screen.html)
    "pause_image": "",
    "end_image": "",
    "scenes": {"starting": "Starting soon", "game": "Jeu", "pause": "Pause", "end": "Fin"},
    "screens": {
        "starting": {"title": "STARTING SOON", "subtitle": "The stream is about to begin"},
        "pause": {"title": "BE RIGHT BACK", "subtitle": "Grab a snack, I'll be right back"},
        "end": {"title": "THANKS FOR WATCHING", "subtitle": "See you next stream!"},
    },
    "titles": {},
    "twitch": {"client_id": None, "access_token": None, "refresh_token": None},
    "last_game": None,
    "webcam_device": None,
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
        "output_gain": 0.0, "sidechain_source": "none"}),
    ("Strim - Limiteur", "limiter_filter", {"threshold": -3.0, "release_time": 60}),
]

# Son du bureau (jeu) : limiteur contre les pics (explosions...) ; niveaux du mixeur par defaut.
DESKTOP_FILTERS = [("Strim - Limiteur", "limiter_filter", {"threshold": -6.0, "release_time": 60})]
MIXER_DB = {"desktop": -8.0, "mic": 0.0}

# Constantes OBS
ALIGN_TOP_LEFT = 5  # OBS_ALIGN_LEFT | OBS_ALIGN_TOP
ALIGN_TOP_RIGHT = 6  # OBS_ALIGN_RIGHT | OBS_ALIGN_TOP
ALIGN_TOP_CENTER = 4  # OBS_ALIGN_TOP
WINDOW_PRIORITY_EXE = 2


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
    return deep_merge(DEFAULT_CONFIG, load_json(CONFIG_FILE, {}))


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
        epilog="Exemples : ./strim   |   ./strim valorant   |   ./strim eldenring webcam 5min --live",
    )
    p.add_argument("items", nargs="*", metavar="jeu|webcam|morts|durée|image",
                   help="un jeu (voir --jeux), 'webcam', 'morts' (force le compteur), une durée de compte "
                        "à rebours (5min, 90s, 10) ou le chemin de l'image Starting soon")
    p.add_argument("--live", action="store_true", help="lance le stream à la fin (sur le Starting soon)")
    p.add_argument("--titre", metavar="TEXTE", help="titre du stream pour ce jeu (gardé pour les fois suivantes)")
    p.add_argument("--twitch", action="store_true", help="connecte ton compte Twitch (catégorie et titre auto)")
    p.add_argument("--test-alerte", nargs="?", const="all", metavar="TYPE",
                   choices=["follow", "sub", "gift", "gifts", "cheer", "raid", "tip", "all"],
                   help="joue une alerte de test : follow, sub, gift, gifts, cheer, raid, tip ou all (défaut)")
    p.add_argument("--image-pause", metavar="FICHIER", help="image ou vidéo de la scène Pause")
    p.add_argument("--image-fin", metavar="FICHIER", help="image ou vidéo de la scène Fin")
    p.add_argument("--resolution", choices=sorted(RESOLUTIONS), help="résolution envoyée à Twitch")
    p.add_argument("--chaine", metavar="NOM", help="change la chaîne Twitch utilisée pour le chat")
    p.add_argument("--camera", metavar="NOM", help="choisit la webcam (partie du nom du périphérique)")
    p.add_argument("--jeux", action="store_true", help="liste les jeux connus et quitte")
    p.add_argument("--pas-de-scene", action="store_true", help="ne bascule pas sur le Starting soon à la fin")
    args = p.parse_args(argv)

    args.game = None
    args.webcam = False
    args.force_deaths = False
    args.image = None
    args.countdown = None
    for item in args.items:
        low = item.lower()
        if low in WEBCAM_WORDS:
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
            p.error(f"un seul jeu à la fois ({args.game!r} et {item!r})")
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
            self.call("RemoveInput", inputName=name)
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

def ensure_scenes(obs: Obs, cfg: dict) -> None:
    names = obs.scene_names()
    scenes = cfg["scenes"]
    if scenes["game"] not in names:
        default = next((n for n in OBS_DEFAULT_SCENE_NAMES if n in names), None)
        if default:
            obs.call("SetSceneName", sceneName=default, newSceneName=scenes["game"])
            info(f"Scène {default!r} renommée en {scenes['game']!r}")
        else:
            obs.call("CreateScene", sceneName=scenes["game"])
            info(f"Scène {scenes['game']!r} créée")
    for key in ("starting", "pause", "end"):
        if scenes[key] not in names:
            obs.call("CreateScene", sceneName=scenes[key])
            info(f"Scène {scenes[key]!r} créée")


def setup_screen(obs: Obs, cfg: dict, key: str, media: str, kinds: list[str], W: int, H: int, pad: int) -> None:
    """Fond d'une scene d'ecran : image/video fournie, sinon overlays/screen.html."""
    scene, name = cfg["scenes"][key], SCREEN_SOURCES[key]
    crop = (0, 0, 0, 0)
    if media and Path(media).suffix.lower() in VIDEO_EXT:
        kind = resolve_kind(kinds, "ffmpeg_source")
        settings = {"is_local_file": True, "local_file": media, "looping": True, "restart_on_activate": True}
        label = Path(media).name
    elif media:
        kind = resolve_kind(kinds, "image_source")
        settings = {"file": media, "unload": False}
        crop = letterbox_crop(media)
        label = Path(media).name
    else:
        kind = resolve_kind(kinds, "browser_source")
        texts = cfg["screens"][key]
        query = urllib.parse.urlencode({"title": texts.get("title", ""), "subtitle": texts.get("subtitle", ""),
                                        "channel": cfg["channel"], "pad": pad})
        settings = {"is_local_file": False, "url": f"{SCREEN_HTML.as_uri()}?{query}", "width": W, "height": H,
                    "css": "", "reroute_audio": True, "shutdown": True}
        label = "écran par défaut"
    item = obs.ensure_input(scene, name, kind, settings, replace_other_kind=True)
    obs.place(scene, item, 0, 0, W, H, bounds="OBS_BOUNDS_SCALE_OUTER", crop=crop)
    obs.call("SetSceneItemIndex", sceneName=scene, sceneItemId=item, sceneItemIndex=0)
    extra = ", bandes noires rognées" if any(crop) else ""
    info(f"Scène {scene!r} : {label}{extra}")


def setup_screens(obs: Obs, cfg: dict, kinds: list[str], W: int, H: int) -> None:
    s = W / 1920
    chat_w, chat_h, margin = round(520 * s), round(760 * s), round(40 * s)
    setup_screen(obs, cfg, "starting", cfg["starting_soon"], kinds, W, H, pad=0)
    setup_screen(obs, cfg, "pause", cfg["pause_image"], kinds, W, H, pad=chat_w + 2 * margin)
    setup_screen(obs, cfg, "end", cfg["end_image"], kinds, W, H, pad=chat_w + 2 * margin)

    # Chat plus grand sur les ecrans Pause et Fin, pour discuter pendant la pause.
    url = f"{CHAT_HTML.as_uri()}?channel={cfg['channel']}&fade=0&size={round(24 * s)}"
    browser = resolve_kind(kinds, "browser_source")
    for key in ("pause", "end"):
        item = obs.ensure_input(cfg["scenes"][key], SRC_CHAT_SCREENS, browser, {
            "is_local_file": False, "url": url, "width": chat_w, "height": chat_h, "css": "",
            "reroute_audio": True, "shutdown": False})
        obs.place(cfg["scenes"][key], item, W - margin - chat_w, (H - chat_h) / 2)

    # Compte a rebours (texte pilote par strim.lua), en haut au centre du Starting soon.
    scene = cfg["scenes"]["starting"]
    is_new = SRC_COUNTDOWN not in obs.inputs()
    style = text_style(round(64 * s), "center")
    item = obs.ensure_input(scene, SRC_COUNTDOWN, resolve_kind(kinds, "text_gdiplus"),
                            {**style, "text": ""} if is_new else style)
    obs.place(scene, item, W / 2, round(50 * s), alignment=ALIGN_TOP_CENTER)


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
    running = next((w["itemValue"] for w in windows
                    if w["itemValue"].lower().endswith(":" + game["exe"].lower())), None)
    window = running or ":".join(encode_window_part(game.get(k, "")) for k in ("title", "window_class", "exe"))
    if not running:
        warn(f"{game['name']} n'est pas lancé : la capture s'accrochera au jeu dès son démarrage.")
    settings = {"capture_mode": "window", "window": window, "priority": WINDOW_PRIORITY_EXE,
                "capture_cursor": False, "allow_transparency": False}
    return key, game, settings


def layout(W: int, game: dict | None, deaths: bool, webcam: bool) -> dict:
    """Colonne de droite : compteur de morts, webcam, puis chat (tailles relatives a 1920x1080)."""
    s = W / 1920
    zone = {**DEFAULT_OVERLAY, **((game or {}).get("overlay") or {})}
    margin, col_w = round(30 * s), round(380 * s)
    x = W - margin - col_w
    y, bottom = round(zone["top"] * s), round(zone["bottom"] * s)
    boxes = {}
    if deaths:
        boxes["deaths"] = (W - margin, y)
        y += round(95 * s)
    if webcam:
        cam_h = round(col_w * 9 / 16)
        boxes["webcam"] = (x, y, col_w, cam_h)
        y += cam_h + round(20 * s)
    boxes["chat"] = (x, y, col_w, max(bottom - y, round(260 * s)))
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
    boxes = layout(W, game, deaths, args.webcam)
    s = W / 1920

    # Chat Twitch (page locale, fond transparent).
    x, y, w, h = boxes["chat"]
    item = obs.ensure_input(scene, SRC_CHAT, resolve_kind(kinds, "browser_source"), {
        "is_local_file": False, "url": f"{CHAT_HTML.as_uri()}?channel={cfg['channel']}",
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

    # Webcam (seulement si demandee ; la camera est liberee quand elle est masquee).
    if args.webcam:
        setup_webcam(obs, cfg, scene, kinds, boxes["webcam"], args.camera)
    else:
        obs.hide(scene, SRC_WEBCAM)
    return key, game


def setup_webcam(obs: Obs, cfg: dict, scene: str, kinds: list[str], box, wanted: str | None) -> None:
    item = obs.ensure_input(scene, SRC_WEBCAM, resolve_kind(kinds, "dshow_input"),
                            {"deactivate_when_not_showing": True}, enabled=False)
    devices = [d for d in obs.list_items(SRC_WEBCAM, "video_device_id") if d["itemValue"]]
    if wanted:
        cfg["webcam_device"] = wanted
    pref = (cfg.get("webcam_device") or "").lower()
    device = next((d for d in devices if pref and pref in d["itemName"].lower()), None) or \
        (devices[0] if devices else None)
    if device is None:
        warn("Aucune webcam détectée : source Webcam laissée masquée.")
        return
    if pref and pref not in device["itemName"].lower():
        warn(f"Webcam {pref!r} introuvable, utilisation de {device['itemName']!r}")
    obs.call("SetInputSettings", inputName=SRC_WEBCAM, overlay=True,
             inputSettings={"video_device_id": device["itemValue"], "deactivate_when_not_showing": True})
    x, y, w, h = box
    obs.place(scene, item, x, y, w, h, bounds="OBS_BOUNDS_SCALE_INNER")
    obs.call("SetSceneItemEnabled", sceneName=scene, sceneItemId=item, sceneItemEnabled=True)
    info(f"Webcam : {device['itemName']}")


def is_third_party_alert(obs: Obs, name: str) -> bool:
    url = obs.call("GetInputSettings", inputName=name)["inputSettings"].get("url") or ""
    return any(host in url for host in ALERT_HOSTS)


def setup_alerts(obs: Obs, cfg: dict, kinds: list[str], W: int, H: int, twitch) -> None:
    """Alertes video maison (overlays/alerts.html) au premier plan de toutes les scenes."""
    query = {"channel": cfg["channel"]}
    if twitch and not twitch.missing_scopes:
        # Jeton neuf (~4 h) pour les follows ; les abonnements EventSub survivent a son expiration.
        query.update(token=twitch.fresh_token(), client_id=cfg["twitch"]["client_id"], user_id=twitch.user_id)
    settings = {"is_local_file": False, "url": f"{ALERTS_HTML.as_uri()}?{urllib.parse.urlencode(query)}",
                "width": W, "height": H, "css": "", "shutdown": False, "restart_when_active": False,
                # Son des alertes via OBS : entendu sur le stream meme quand le son du bureau est coupe.
                "reroute_audio": True}
    browser = resolve_kind(kinds, "browser_source")
    for key in ("game", "starting", "pause", "end"):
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


def set_default_volume(obs: Obs, name: str, db: float) -> bool:
    """Regle le volume seulement si le curseur n'a jamais ete touche (0 dB) : on respecte tes reglages."""
    if abs(obs.call("GetInputVolume", inputName=name)["inputVolumeDb"]) > 0.01 or db == 0:
        return False
    obs.call("SetInputVolume", inputName=name, inputVolumeDb=db)
    return True


def setup_audio(obs: Obs) -> None:
    """Micro : bruit, compresseur, limiteur. Son du bureau : sous la voix, avec un limiteur anti-saturation."""
    res = obs.try_call("GetSourceFilterKindList")
    kinds = res["sourceFilterKinds"] if res else ["noise_suppress_filter_v2", "compressor_filter", "limiter_filter"]
    special = obs.call("GetSpecialInputs")
    mics = mic_inputs(obs)
    for mic in mics:
        ensure_filters(obs, mic, MIC_FILTERS, kinds)
        set_default_volume(obs, mic, MIXER_DB["mic"])
    if mics:
        info(f"Micro ({', '.join(mics)}) : réduction de bruit, compresseur, limiteur")
    for name in (special.get("desktop1"), special.get("desktop2")):
        if not name:
            continue
        ensure_filters(obs, name, DESKTOP_FILTERS, kinds)
        if set_default_volume(obs, name, MIXER_DB["desktop"]):
            info(f"{name!r} à {MIXER_DB['desktop']:+.0f} dB pour que ta voix passe au-dessus du jeu")
        info(f"{name!r} : limiteur anti-saturation")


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
        warn("Autorisations Twitch à mettre à jour (follows) : relance  ./strim --twitch")
    return client


def update_twitch(cfg: dict, client, game: dict | None, game_key: str | None) -> None:
    if client is None:
        warn("Catégorie/titre Twitch non mis à jour : connecte ton compte une fois avec  ./strim --twitch")
        return
    title = cfg["titles"].get(game_key or "") or cfg["titles"].get("default")
    try:
        game_id, category = client.find_category(game.get("twitch_category") or game["name"]) if game else (None, None)
        client.update_channel(game_id=game_id, title=title)
        parts = [f"catégorie {category!r}" if category else "", f"titre {title!r}" if title else ""]
        info("Twitch : " + ", ".join(p for p in parts if p))
    except twitch_api.TwitchError as exc:
        warn(f"Twitch : {exc}")


def sync_lua(cfg: dict, countdown: int | None) -> bool:
    """Transmet l'etat au script Lua (jeu, scenes, compte a rebours) et attend sa reponse."""
    (DATA_DIR / "deaths").mkdir(parents=True, exist_ok=True)
    nonce = uuid.uuid4().hex[:12]
    scenes = cfg["scenes"]
    lines = [f"game={cfg.get('last_game') or 'default'}",
             f"starting_scene={scenes['starting']}", f"game_scene={scenes['game']}",
             f"pause_scene={scenes['pause']}", f"end_scene={scenes['end']}",
             f"countdown_end={int(time.time()) + countdown if countdown else 0}",
             f"nonce={nonce}"]
    STATE_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        if ACK_FILE.exists() and ACK_FILE.read_text(encoding="utf-8").strip() == nonce:
            return True
        time.sleep(0.2)
    return False


def preflight(obs: Obs) -> None:
    """Verifications rapides avant de lancer le stream."""
    service = obs.try_call("GetStreamServiceSettings") or {}
    if not (service.get("streamServiceSettings") or {}).get("key"):
        warn("Pas de clé de stream : OBS > Paramètres > Stream > Connecter le compte / clé de stream.")
    mics = mic_inputs(obs)
    if not mics:
        warn("Aucun micro configuré : OBS > Paramètres > Audio > Micro/Auxiliaire.")
    ours = set(MUTED_FILE.read_text(encoding="utf-8").splitlines()) if MUTED_FILE.exists() else set()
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
    for key, value in (("starting_soon", None), ("pause_image", args.image_pause), ("end_image", args.image_fin)):
        if value:
            cfg[key] = check_media(value)
        elif cfg[key] and not Path(cfg[key]).is_file():
            raise StrimError(f"Fichier introuvable : {cfg[key]} (redonne le chemin en argument)")
    if args.titre:
        cfg["titles"][args.game and find_game(games, args.game)[0] or cfg.get("last_game") or "default"] = args.titre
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
    obs = Obs()
    version = obs.call("GetVersion")
    streaming = obs.call("GetStreamStatus")["outputActive"]
    setup_video(obs, args.resolution, streaming)
    video = obs.call("GetVideoSettings")
    W, H = video["baseWidth"], video["baseHeight"]
    kinds = obs.call("GetInputKindList", unversioned=False)["inputKinds"]
    info(f"OBS {version['obsVersion']} connecté, canevas {W}x{H}")

    ensure_scenes(obs, cfg)
    setup_screens(obs, cfg, kinds, W, H)
    game_key, game = setup_game_scene(obs, cfg, args, kinds, W, H, games)
    twitch = connect_twitch(cfg)
    setup_alerts(obs, cfg, kinds, W, H, twitch)
    setup_audio(obs)
    setup_replay(obs)
    save_json(CONFIG_FILE, cfg)

    if sync_lua(cfg, args.countdown):
        info("Script OBS actif : raccourcis, compteur de morts, son coupé pendant Starting soon/Pause/Fin")
        if args.countdown:
            info(f"Compte à rebours : {fmt_duration(args.countdown)}, puis bascule automatique sur "
                 f"{cfg['scenes']['game']!r}")
    else:
        warn("Le script OBS ne répond pas : raccourcis, compteur, compte à rebours et coupure du son inactifs.")
        print(f"       Ajoute-le une fois : OBS > Outils > Scripts > + > {LUA_SCRIPT}")

    if args.game or args.titre:
        update_twitch(cfg, twitch, game, game_key)

    save_json(CONFIG_FILE, cfg)  # jetons Twitch eventuellement rafraichis
    preflight(obs)

    if streaming:
        info("Stream en cours : scène active inchangée")
    elif not args.pas_de_scene or args.live:
        obs.call("SetCurrentProgramScene", sceneName=cfg["scenes"]["starting"])
        info(f"Scène active : {cfg['scenes']['starting']!r}")
    if args.live and not streaming:
        obs.call("StartStream")
        info("Stream lancé !")
    if args.test_alerte:
        test_alerts(obs, args.test_alerte)
    print("Prêt." + (f" Jeu : {game['name']}" if game else "")
          + "  Raccourcis : F9 Starting soon, F10 Jeu, F7 Pause, F8 Fin, F6 clip, F11 +1 mort")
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
