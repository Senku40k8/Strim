"""Rang Valorant du streamer, affiche en bas a gauche de la webcam (source OBS « Rang Valorant »).

Le rang vient de l'API non officielle HenrikDev (https://api.henrikdev.xyz, cle gratuite a creer
sur leur Discord, enregistree avec ./strim --cle-henrikdev ...). Les icones des rangs viennent de
valorant-api.com et sont telechargees dans data/valorant_rank/ (jamais dans le depot).

Le service de fond (service.py) appelle RankWatcher.step() en boucle : toutes les 2 minutes, si le
jeu en cours est Valorant, il relit le rang et change l'image de la source si besoin.

Test : python valorant_rank.py   (affiche le rang du compte choisi, sans toucher a OBS)
"""
from __future__ import annotations

import json
import logging
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DATA_DIR = ROOT / "data"
CONFIG_FILE = ROOT / "config.json"
GAMES_FILE = ROOT / "games.json"
ICONS_DIR = DATA_DIR / "valorant_rank"
TIERS_CACHE = ICONS_DIR / "tiers.json"
TIERS_URL = "https://valorant-api.com/v1/competitivetiers"
MMR_URL = "https://api.henrikdev.xyz/valorant/v3/mmr/{region}/pc/{name}/{tag}"
SOURCE = "Rang Valorant"
EVERY = 120  # secondes entre deux lectures du rang (cle gratuite : 30 requetes/minute)
TIERS_TTL = 7 * 24 * 3600
USER_AGENT = "strim-overlay/1.0"


class RankError(Exception):
    pass


def _get_json(url: str, headers: dict | None = None, timeout: float = 10) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.load(resp)


def load_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def account(cfg: dict) -> tuple[str, str, str] | None:
    """(region, pseudo, tag) du compte choisi (--valo-compte), ou None."""
    accounts = cfg.get("valorant_accounts") or {}
    region = cfg.get("valorant_account") or next(iter(accounts), None)
    riot_id = accounts.get(region) if region else None
    if not riot_id or "#" not in riot_id:
        return None
    name, tag = riot_id.rsplit("#", 1)
    return region, name, tag


def fetch_tier(key: str, region: str, name: str, tag: str) -> tuple[int, str]:
    """Renvoie (numero du rang, nom du rang). 0 = non classe."""
    url = MMR_URL.format(region=region, name=urllib.parse.quote(name), tag=urllib.parse.quote(tag))
    try:
        data = _get_json(url, {"Authorization": key})
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            raise RankError("clé HenrikDev refusée (./strim --cle-henrikdev ...)") from exc
        if exc.code == 404:
            raise RankError(f"compte {name}#{tag} introuvable en {region.upper()}") from exc
        if exc.code == 429:
            raise RankError("trop de requêtes HenrikDev, nouvel essai plus tard") from exc
        raise RankError(f"HenrikDev : erreur HTTP {exc.code}") from exc
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise RankError(f"HenrikDev injoignable ({exc})") from exc
    tier = ((data.get("data") or {}).get("current") or {}).get("tier") or {}
    return int(tier.get("id") or 0), str(tier.get("name") or "Unrated")


def tier_icons() -> dict[int, str]:
    """Numero de rang -> URL de l'icone (table de l'episode le plus recent)."""
    try:
        if time.time() - TIERS_CACHE.stat().st_mtime < TIERS_TTL:
            return {int(k): v for k, v in load_json(TIERS_CACHE).items()}
    except (OSError, ValueError):
        pass
    try:
        tables = _get_json(TIERS_URL)["data"]
    except (urllib.error.URLError, OSError, ValueError, KeyError) as exc:
        raise RankError(f"valorant-api.com injoignable ({exc})") from exc
    icons = {int(t["tier"]): t["largeIcon"] for t in tables[-1]["tiers"] if t.get("largeIcon")}
    ICONS_DIR.mkdir(parents=True, exist_ok=True)
    TIERS_CACHE.write_text(json.dumps(icons), encoding="utf-8")
    return icons


def icon_file(tier: int) -> Path | None:
    """Telecharge (une fois) l'icone du rang et renvoie son chemin, ou None si pas d'icone."""
    path = ICONS_DIR / f"{tier}.png"
    if path.exists():
        return path
    url = tier_icons().get(tier)
    if not url:
        return None
    try:
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = resp.read()
    except (urllib.error.URLError, OSError) as exc:
        raise RankError(f"icône du rang introuvable ({exc})") from exc
    ICONS_DIR.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_bytes(data)
    tmp.replace(path)
    return path


def current_game_wants_rank(cfg: dict) -> bool:
    try:
        game = load_json(GAMES_FILE).get(cfg.get("last_game") or "") or {}
    except (OSError, ValueError):
        return False
    return game.get("rank") == "valorant"


class RankWatcher:
    """Met a jour l'image de la source « Rang Valorant ». Le reseau est lu dans un thread ;
    OBS n'est appele que depuis step() (le client WebSocket n'est pas partage entre threads)."""

    def __init__(self, log: logging.Logger):
        self.log = log
        self.next_check = 0.0
        self.busy = False
        self.pending: Path | None = None
        self.last_error = ""
        self.last_rank = ""

    def step(self, client) -> None:
        if self.pending is not None:
            path, self.pending = self.pending, None
            self._show(client, path)
        now = time.monotonic()
        if self.busy or now < self.next_check:
            return
        self.next_check = now + EVERY
        try:
            cfg = load_json(CONFIG_FILE)
        except (OSError, ValueError):
            return
        if not cfg.get("henrikdev_key") or not account(cfg) or not current_game_wants_rank(cfg):
            return
        self.busy = True
        threading.Thread(target=self._fetch, args=(cfg,), daemon=True).start()

    def _fetch(self, cfg: dict) -> None:
        try:
            region, name, tag = account(cfg)
            tier, label = fetch_tier(cfg["henrikdev_key"], region, name, tag)
            path = icon_file(tier)
            rank = f"{name}#{tag} ({region.upper()}) : {label}"
            if rank != self.last_rank:
                self.log.info("rang Valorant %s", rank)
                self.last_rank = rank
            self.last_error = ""
            if path:
                self.pending = path
        except RankError as exc:
            if str(exc) != self.last_error:
                self.log.info("rang Valorant : %s", exc)
                self.last_error = str(exc)
        finally:
            self.busy = False

    def _show(self, client, path: Path) -> None:
        try:
            current = client.send("GetInputSettings", {"inputName": SOURCE}, raw=True)["inputSettings"]
        except Exception as exc:
            if getattr(exc, "code", None) is not None:
                return  # pas de source (jeu sans rang)
            raise
        if Path(current.get("file") or "") != path:
            client.send("SetInputSettings", {"inputName": SOURCE, "inputSettings": {"file": str(path)},
                                             "overlay": True}, raw=True)


if __name__ == "__main__":
    cfg = load_json(CONFIG_FILE)
    acc = account(cfg)
    if not acc:
        raise SystemExit("Aucun compte Valorant dans config.json (valorant_accounts).")
    if not cfg.get("henrikdev_key"):
        raise SystemExit("Pas de clé HenrikDev : ./strim --cle-henrikdev HDEV-...")
    region, name, tag = acc
    tier, label = fetch_tier(cfg["henrikdev_key"], region, name, tag)
    print(f"{name}#{tag} ({region.upper()}) : {label} (rang {tier}) -> {icon_file(tier)}")
