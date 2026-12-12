"""Titre et categorie de la chaine Twitch via l'API Helix (bibliotheque standard uniquement).

Connexion une seule fois avec ./strim --twitch : flux "code d'appareil" (on valide un code sur
twitch.tv, aucun mot de passe ne transite par le script). Les jetons sont gardes dans config.json,
qui n'est pas versionne.
"""
from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser

AUTH = "https://id.twitch.tv/oauth2"
HELIX = "https://api.twitch.tv/helix"
# Categorie/titre du stream, lecture des follows (alertes), creation de clips (touche F8).
SCOPES = "channel:manage:broadcast moderator:read:followers clips:edit"
FOLLOWS_SCOPE = "moderator:read:followers"

SETUP_HELP = """\
Connexion a Twitch (une seule fois) pour changer automatiquement la categorie et le titre du stream.
  1. Va sur https://dev.twitch.tv/console/apps > "Register Your Application"
  2. Nom : ce que tu veux (ex. strim-senku) ; OAuth Redirect URL : http://localhost
     Categorie : Broadcaster Suite ; Type de client : Public
  3. Copie le "Client ID" ci-dessous.
"""


class TwitchError(Exception):
    pass


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", text.lower())


def _request(method: str, url: str, *, form: dict | None = None, body: dict | None = None,
             headers: dict | None = None) -> tuple[int, dict]:
    headers = dict(headers or {})
    data = None
    if form is not None:
        data = urllib.parse.urlencode(form).encode()
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    elif body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            raw = resp.read()
            return resp.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            return exc.code, json.loads(raw)
        except ValueError:
            return exc.code, {"message": raw.decode(errors="replace")}
    except urllib.error.URLError as exc:
        raise TwitchError(f"Twitch injoignable ({exc.reason})")


def connect(tw: dict, ask) -> str:
    """Connexion interactive. Remplit tw (client_id, access_token, refresh_token) et renvoie le login."""
    if not tw.get("client_id"):
        print(SETUP_HELP)
        tw["client_id"] = ask("Client ID : ")
    status, dev = _request("POST", f"{AUTH}/device", form={"client_id": tw["client_id"], "scopes": SCOPES})
    if status != 200:
        tw["client_id"] = None
        raise TwitchError(f"Client ID refuse par Twitch ({dev.get('message', status)})")
    print(f"  Valide le code {dev['user_code']} sur {dev['verification_uri']} (ouverture du navigateur...)")
    webbrowser.open(dev["verification_uri"])
    interval = dev.get("interval", 5)
    deadline = time.monotonic() + dev.get("expires_in", 1800)
    while time.monotonic() < deadline:
        time.sleep(interval)
        status, tok = _request("POST", f"{AUTH}/token", form={
            "client_id": tw["client_id"], "scopes": SCOPES, "device_code": dev["device_code"],
            "grant_type": "urn:ietf:params:oauth:grant-type:device_code"})
        if status == 200:
            tw["access_token"], tw["refresh_token"] = tok["access_token"], tok.get("refresh_token")
            return Twitch(tw).login
        message = tok.get("message", "")
        if message == "authorization_pending":
            continue
        if message == "slow_down":
            interval += 5
            continue
        raise TwitchError(f"Connexion refusee ({message or status})")
    raise TwitchError("Code expire : relance ./strim --twitch")


class Twitch:
    """Client Helix ; rafraichit le jeton tout seul (tw est mis a jour, a sauvegarder ensuite)."""

    def __init__(self, tw: dict):
        if not (tw.get("client_id") and tw.get("access_token")):
            raise TwitchError("Compte Twitch non connecte : ./strim --twitch")
        self.tw = tw
        info = self._validate()
        if info is None:
            self._refresh()
            info = self._validate()
        if info is None:
            raise TwitchError("Session Twitch expiree : relance ./strim --twitch")
        self.user_id, self.login = info["user_id"], info["login"]
        self.scopes = set(info.get("scopes") or [])

    @property
    def missing_scopes(self) -> set[str]:
        return set(SCOPES.split()) - self.scopes

    def fresh_token(self) -> str:
        """Rafraichit le jeton (~4 h de validite) pour le confier a l'overlay des alertes."""
        self._refresh()
        return self.tw["access_token"]

    def _validate(self) -> dict | None:
        status, info = _request("GET", f"{AUTH}/validate",
                                headers={"Authorization": f"OAuth {self.tw['access_token']}"})
        return info if status == 200 else None

    def _refresh(self) -> None:
        if not self.tw.get("refresh_token"):
            return
        status, tok = _request("POST", f"{AUTH}/token", form={
            "client_id": self.tw["client_id"], "grant_type": "refresh_token",
            "refresh_token": self.tw["refresh_token"]})
        if status == 200:
            self.tw["access_token"], self.tw["refresh_token"] = tok["access_token"], tok.get("refresh_token")

    def _helix(self, method: str, path: str, params: dict, body: dict | None = None) -> tuple[int, dict]:
        url = f"{HELIX}/{path}?{urllib.parse.urlencode(params)}"
        return _request(method, url, body=body, headers={
            "Authorization": f"Bearer {self.tw['access_token']}", "Client-Id": self.tw["client_id"]})

    def get_channel(self) -> dict:
        """Titre et categorie actuels : {"title", "game_id", "game_name"}."""
        status, res = self._helix("GET", "channels", {"broadcaster_id": self.user_id})
        data = res.get("data") or []
        if status != 200 or not data:
            raise TwitchError(f"Infos de la chaine illisibles ({res.get('message', status)})")
        return {k: data[0].get(k, "") for k in ("title", "game_id", "game_name")}

    def search_categories(self, query: str, limit: int = 8) -> list[dict]:
        status, res = self._helix("GET", "search/categories", {"query": query, "first": limit})
        if status != 200:
            raise TwitchError(f"Recherche refusee ({res.get('message', status)})")
        q = _norm(query)
        found = [{"id": c["id"], "name": c["name"]} for c in res.get("data") or []]
        # Nom exact d'abord, puis ceux qui commencent par la recherche, puis l'ordre de Twitch.
        return sorted(found, key=lambda c: (_norm(c["name"]) != q, not _norm(c["name"]).startswith(q)))

    def find_category(self, name: str) -> tuple[str, str]:
        status, res = self._helix("GET", "search/categories", {"query": name, "first": 10})
        data = res.get("data") or []
        if status != 200 or not data:
            raise TwitchError(f"Categorie Twitch introuvable : {name!r}")
        best = next((c for c in data if _norm(c["name"]) == _norm(name)), data[0])
        return best["id"], best["name"]

    def create_clip(self) -> str:
        """Cree un clip des ~30 dernieres secondes du live ; renvoie son lien. Le stream doit etre en cours."""
        status, res = self._helix("POST", "clips", {"broadcaster_id": self.user_id})
        if status == 401:  # jeton expire entre-temps
            self._refresh()
            status, res = self._helix("POST", "clips", {"broadcaster_id": self.user_id})
        data = res.get("data") or []
        if status != 202 or not data:
            raise TwitchError(f"Clip refuse par Twitch ({res.get('message', status)})")
        return f"https://clips.twitch.tv/{data[0]['id']}"

    def update_channel(self, *, game_id: str | None = None, title: str | None = None) -> None:
        body = {k: v for k, v in (("game_id", game_id), ("title", title)) if v}
        if not body:
            return
        status, res = self._helix("PATCH", "channels", {"broadcaster_id": self.user_id}, body)
        if status != 204:
            raise TwitchError(f"Mise a jour de la chaine refusee ({res.get('message', status)})")
