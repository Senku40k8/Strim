"""Compteur de morts automatique : repere l'ecran « YOU DIED » des souls-like dans la capture du jeu.

Tourne dans le service de fond (service.py, lance par ./strim). Il regarde la source « Capture du jeu » deux fois par seconde
(petite capture d'ecran via obs-websocket, rien n'est lu dans la memoire du jeu : aucun risque avec
l'anti-triche) et declenche le raccourci « +1 mort » du script OBS quand l'ecran de mort apparait.

Le jeu suivi est celui de data/obs_state.txt (ecrit par ./strim) ; la detection est active pour les
jeux qui ont "death_screen": "you_died" dans games.json.

  python death_watch.py --debug    affiche les mesures en direct (sans compter) et garde les images suspectes
  python death_watch.py IMAGE...   teste la detection sur des captures d'ecran
"""
from __future__ import annotations

import base64
import io
import json
import logging
import os
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DATA_DIR = ROOT / "data"
GAMES_FILE = ROOT / "games.json"
STATE_FILE = DATA_DIR / "obs_state.txt"
SHOTS_DIR = DATA_DIR / "deaths_detected"

SRC_GAME = os.environ.get("STRIM_DEATH_SOURCE", "Capture du jeu")  # variable : tests
HOTKEY_INC = "strim_deaths_inc"  # declare par obs/strim.lua
POLL_SECONDS = 0.4
SHOT_WIDTH = 320
HITS_NEEDED = 2  # images positives d'affilee (l'ecran reste ~3 s, une image isolee ne compte pas)
COOLDOWN_SECONDS = 20  # une mort = un seul +1, meme si l'ecran reste affiche
KEEP_SHOTS = 30


# --------------------------------------------------------------------------- detection

def is_red(r: int, g: int, b: int) -> bool:
    """Rouge sombre et sature du texte YOU DIED (≈ 170,25,25). Exclut les teintes rouille
    (Caelid, lave : le vert reste au-dessus du tiers du rouge)."""
    return r >= 80 and r > 3 * g and r > 3 * b


def is_white(r: int, g: int, b: int) -> bool:
    """Blanc ou gris clair (texte de logo, sous-titres) : jamais dans les lettres de YOU DIED."""
    return min(r, g, b) >= 170 and max(r, g, b) - min(r, g, b) <= 60


def luminance(r: int, g: int, b: int) -> float:
    return 0.299 * r + 0.587 * g + 0.114 * b


def analyse_you_died(img) -> dict:
    """Mesures sur une image PIL (n'importe quelle taille). Voir looks_like_you_died()."""
    img = img.convert("RGB")
    if img.width > SHOT_WIDTH:
        img = img.resize((SHOT_WIDTH, max(1, round(img.height * SHOT_WIDTH / img.width))))
    W, H = img.size
    px = img.load()

    def region(x0, x1, y0, y1):
        return range(int(W * x0), int(W * x1)), range(int(H * y0), int(H * y1))

    def red_ratio(x0, x1, y0, y1):
        xs, ys = region(x0, x1, y0, y1)
        return sum(is_red(*px[x, y]) for y in ys for x in xs) / max(1, len(xs) * len(ys))

    # Zone du texte : bande centrale. Lignes et colonnes « actives » = contenant assez de rouge.
    xs, ys = region(0.20, 0.80, 0.40, 0.60)
    row_counts = {y: sum(is_red(*px[x, y]) for x in xs) for y in ys}
    col_counts = {x: sum(is_red(*px[x, y]) for y in ys) for x in xs}
    red_text = sum(row_counts.values()) / (len(xs) * len(ys))
    white_text = sum(is_white(*px[x, y]) for y in ys for x in xs) / (len(xs) * len(ys))
    red_rows = [y for y, n in row_counts.items() if n >= 0.03 * len(xs)]
    red_cols = [x for x, n in col_counts.items() if n >= 2]

    # Juste au-dessus et au-dessous du texte (dans la bande sombre) : presque pas de rouge.
    red_near = (red_ratio(0.20, 0.80, 0.30, 0.38) + red_ratio(0.20, 0.80, 0.62, 0.70)) / 2
    # Reste de l'image, hors HUD (barres de vie en haut, barre du boss en bas) : luminosite de reference.
    out_lum = out_white = out_total = 0
    for y0, y1 in ((0.12, 0.30), (0.70, 0.84)):
        xs2, ys2 = region(0.02, 0.98, y0, y1)
        for y in ys2:
            for x in xs2:
                out_lum += luminance(*px[x, y])
                out_white += is_white(*px[x, y])
                out_total += 1
    out_lum /= out_total
    out_white /= out_total

    # Bords de la bande noire, de part et d'autre du texte.
    band_lum = band_total = 0
    for x0, x1 in ((0.02, 0.18), (0.82, 0.98)):
        xs3, ys3 = region(x0, x1, 0.46, 0.54)
        for y in ys3:
            for x in xs3:
                band_lum += luminance(*px[x, y])
                band_total += 1
    band_lum /= band_total

    if red_cols and red_rows:
        span = (max(red_cols) - min(red_cols) + 1) / W
        center = (max(red_cols) + min(red_cols)) / 2 / W
        height = (max(red_rows) - min(red_rows) + 1) / H
    else:
        span = center = height = 0.0
    return {"red_text": red_text, "white_text": white_text, "out_white": out_white, "red_near": red_near, "span": span, "center": center,
            "height": height, "band_lum": band_lum, "out_lum": out_lum}


def looks_like_you_died(m: dict) -> bool:
    return (
        m["red_text"] >= 0.02                      # assez de lettres rouges au centre
        and m["red_near"] <= max(0.01, m["red_text"] / 5)  # ... et presque pas autour
        and 0.22 <= m["span"] <= 0.62              # largeur du mot « YOU DIED »
        and 0.42 <= m["center"] <= 0.58            # centre horizontalement
        and m["height"] <= 0.16                    # une seule ligne de texte
        # Pas de lettres blanches au centre (logo BANDAI NAMCO au lancement). Un decor clair vu a
        # travers la bande compte aussi du blanc, mais pas plus qu'ailleurs dans l'image.
        and (m["white_text"] <= 0.003 or m["white_text"] <= m["out_white"] / 2)
        and m["out_lum"] >= 1.5                    # le jeu reste visible autour : pas un ecran noir (logos)
        and (m["band_lum"] < 60 or m["band_lum"] < 0.75 * m["out_lum"])  # bande assombrie
    )


DETECTORS = {"you_died": (analyse_you_died, looks_like_you_died)}


def fmt_metrics(m: dict) -> str:
    return " ".join(f"{k}={v:.3f}" if v < 1 else f"{k}={v:.0f}" for k, v in m.items())


# --------------------------------------------------------------------------- surveillance

def read_state() -> dict:
    values = {}
    try:
        for line in STATE_FILE.read_text(encoding="utf-8").splitlines():
            key, sep, value = line.partition("=")
            if sep:
                values[key.strip()] = value.strip()
    except OSError:
        pass
    return values


def save_shot(img, stamp: str) -> None:
    SHOTS_DIR.mkdir(parents=True, exist_ok=True)
    img.save(SHOTS_DIR / f"{stamp}.jpg", quality=85)
    shots = sorted(SHOTS_DIR.glob("*.jpg"))
    for old in shots[:-KEEP_SHOTS]:
        old.unlink(missing_ok=True)


class DeathWatcher:
    """Appele en boucle par service.py (ou par --debug) avec un client obs-websocket."""

    def __init__(self, log: logging.Logger, *, debug: bool = False):
        self.log, self.debug = log, debug
        self.games: dict = {}
        self.games_mtime = None
        self.last_game = None
        self.hits = 0
        self.last_death = 0.0
        self.next_check = 0.0

    def _detector(self):
        try:
            mtime = GAMES_FILE.stat().st_mtime
            if mtime != self.games_mtime:
                self.games, self.games_mtime = json.loads(GAMES_FILE.read_text(encoding="utf-8")), mtime
        except (OSError, ValueError):
            pass
        state = read_state()
        game_key = state.get("game")
        kind = (self.games.get(game_key) or {}).get("death_screen")
        if state.get("auto_deaths") == "0":
            kind = None
        if game_key != self.last_game:
            self.log.info("jeu : %s (%s)", game_key, f"détection {kind}" if kind else "pas de détection")
            self.last_game, self.hits = game_key, 0
        return DETECTORS.get(kind)

    def step(self, client) -> None:
        """Une verification. Leve l'exception d'obs-websocket si la connexion est perdue."""
        now = time.monotonic()
        if now < self.next_check:
            return
        detector = self._detector()
        if detector is None:
            self.next_check = now + 2
            return
        self.next_check = now + POLL_SECONDS
        try:
            data = client.send("GetSourceScreenshot", {"sourceName": SRC_GAME, "imageFormat": "jpg",
                                                       "imageWidth": SHOT_WIDTH, "imageCompressionQuality": 80},
                               raw=True)
        except Exception as exc:
            if getattr(exc, "code", None) is None:
                raise  # connexion perdue : geree par l'appelant
            # Capture vide (jeu ferme ou pas encore accroche) : on reessaie un peu plus tard.
            self.log.debug("capture impossible (%s)", exc.code)
            self.next_check = now + 2
            return

        from PIL import Image
        img = Image.open(io.BytesIO(base64.b64decode(data["imageData"].split(",", 1)[-1])))
        analyse, decide = detector
        metrics = analyse(img)
        positive = decide(metrics)
        if self.debug and (positive or metrics["red_text"] > 0.01):
            self.log.debug("%s %s", "OUI" if positive else "non", fmt_metrics(metrics))
            save_shot(img, datetime.now().strftime("debug-%Y%m%d-%H%M%S-%f"))
        self.hits = self.hits + 1 if positive else 0
        if self.hits >= HITS_NEEDED and now - self.last_death > COOLDOWN_SECONDS:
            self.last_death = now
            if self.debug:
                self.log.info("MORT détectée (mode debug : compteur non modifié) %s", fmt_metrics(metrics))
                return
            try:
                client.send("TriggerHotkeyByName", {"hotkeyName": HOTKEY_INC}, raw=True)
                self.log.info("mort détectée (+1) %s", fmt_metrics(metrics))
            except Exception as exc:
                self.log.info("mort détectée mais raccourci refusé (%s)", exc)
            save_shot(img, datetime.now().strftime("%Y%m%d-%H%M%S"))


def debug_watch() -> int:
    """Affiche en direct ce que voit la detection, sans toucher au compteur."""
    import service
    log = logging.getLogger("death_watch.debug")
    log.setLevel(logging.DEBUG)
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(logging.Formatter("%(asctime)s %(message)s", "%H:%M:%S"))
    log.addHandler(handler)
    logging.getLogger("obsws_python").setLevel(logging.CRITICAL)
    watcher = DeathWatcher(log, debug=True)
    client = service.connect_obs()
    print("Ctrl+C pour arrêter. Images suspectes : data/deaths_detected/debug-*.jpg")
    try:
        while True:
            watcher.step(client)
            time.sleep(0.05)
    except KeyboardInterrupt:
        return 0


def test_images(paths: list[str]) -> int:
    from PIL import Image
    for path in paths:
        m = analyse_you_died(Image.open(path))
        print(f"{'MORT ' if looks_like_you_died(m) else 'rien '} {path}\n      {fmt_metrics(m)}")
    return 0


if __name__ == "__main__":
    argv = sys.argv[1:]
    if argv and argv[0] != "--debug":
        sys.exit(test_images(argv))
    sys.exit(debug_watch())
