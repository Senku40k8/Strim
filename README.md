# Strim

Configure OBS pour streamer sur Twitch en une commande :
- les scènes, la capture du jeu, le chat, les alertes et la webcam ;
- le compteur de morts pour les souls-like ;
- les filtres du micro et les clips ;
- la catégorie et le titre Twitch ;
- le son coupé pendant les écrans Starting soon, Pause et Fin.

```
./strim                            # garde le jeu déjà sélectionné, sans webcam
./strim valorant                   # capture VALORANT (et catégorie Twitch), sans webcam
./strim eldenring webcam           # Elden Ring + webcam + compteur de morts
./strim eldenring 5min --live      # lance le stream sur le Starting soon, puis passe sur Jeu après 5 min
./strim eldenring --titre "Run sans mourir ?"   # titre du stream (gardé pour ce jeu)
./strim chemin/image.gif           # change l'image (ou vidéo) du Starting soon
./strim --jeux                     # liste des jeux connus
./strim --help                     # toutes les options
```

Le script peut être relancé autant de fois que nécessaire : il met à jour ce qui existe, sans jamais
rien dupliquer. Hors stream, il termine sur la scène Starting soon.

## Installation (une seule fois)

1. **Python 3.10+**, puis : `python -m pip install -r requirements.txt`
2. **OBS 30+** installé. Si OBS est fermé, `./strim` le lance tout seul et active son serveur
   WebSocket. Si OBS est déjà ouvert sans WebSocket, active-le une fois : Outils → Paramètres du
   serveur WebSocket → *Activer le serveur WebSocket* → Appliquer. Le mot de passe est lu
   directement dans la config d'OBS, rien à copier.
3. **Script OBS** : Outils → Scripts → `+` → `obs/strim.lua`.
4. Lance `./strim` : au premier lancement, il demande le nom de ta chaîne Twitch et l'image du
   Starting soon (glisse le fichier dans le terminal, ou Entrée pour l'écran par défaut). Ces réponses
   sont gardées dans `config.json`.
5. Facultatif :
   - `./strim --twitch` connecte ton compte Twitch, pour changer automatiquement la catégorie et le
     titre du stream.
6. Redémarre OBS une fois, pour activer le replay buffer (les clips).

Sous PowerShell ou cmd, `./strim` lance `strim.cmd`. Sous Git Bash, il lance le script `strim`.

## Raccourcis clavier

Ils sont fournis par `obs/strim.lua` et se modifient dans OBS → Paramètres → Raccourcis clavier.

| Touche | Action |
|---|---|
| **F9** | Scène Starting soon |
| **F10** | Scène Jeu |
| F7 / F8 | Scène Pause / Fin |
| F6 | Clip : sauvegarde les 30 dernières secondes dans le dossier Vidéos |
| F11 | +1 mort |
| Shift+F11 | −1 mort |
| Ctrl+F11 deux fois en 3 s | Remise à zéro du compteur |

## Scènes

| Scène | Contenu | Son |
|---|---|---|
| **Starting soon** (`SSStwitch` ici) | Ton image en plein écran (bandes noires rognées automatiquement), plus le compte à rebours. | coupé |
| **Jeu** (« Scène » d'origine, renommée) | Capture du jeu, plus une colonne à droite avec le compteur de morts, la webcam et le chat. | normal |
| **Pause** | Écran « Be right back » et grand chat. | coupé |
| **Fin** | Écran « Thanks for watching » et grand chat. | coupé |

Dans les scènes « coupé », le script coupe l'audio du bureau et les micros. En sortant de la scène,
il ne réactive que ce qu'il a lui-même coupé : un micro que tu avais coupé toi-même le reste.


Les textes des écrans Pause et Fin se changent dans `config.json` → `screens`. Tu peux aussi les
remplacer par une image ou une vidéo : `--image-pause FICHIER` / `--image-fin FICHIER`.

Les sources sont verrouillées pour éviter de les déplacer par accident. Leur placement se règle
dans `games.json` (voir ci-dessous) ; relance ensuite `./strim`.

## Jeux (`games.json`)

Chaque jeu indique :
- l'exécutable à capturer (`exe`) ;
- s'il affiche le compteur de morts (`deaths`) ;
- éventuellement la zone verticale de la colonne de droite (`overlay.top` / `overlay.bottom`, en px
  sur une base de 1080), pour ne pas cacher l'interface du jeu ;
- éventuellement le nom de sa catégorie Twitch (`twitch_category`).

Un jeu absent du catalogue est cherché parmi les fenêtres ouvertes (lance-le avant `./strim`) et
ajouté automatiquement au catalogue. Le mot `morts` force l'affichage du compteur :
`./strim hades morts`.

## Alertes

Les alertes sont des vidéos maison (`assets/Twitch alerts/*.webm`), sans StreamElements ni autre
service. Elles s'affichent en haut au centre, au premier plan de toutes les scènes. Sous chaque
vidéo apparaissent le pseudo et le détail : nombre de mois, de subs offerts, de bits, de viewers du
raid, et le message éventuel.

| Événement | Vidéo | Source |
|---|---|---|
| Sub, resub (Prime / Tier 1-3) | `Subscribed.webm` | chat Twitch anonyme |
| Sub offert à quelqu'un | `Single sub gift.webm` | chat Twitch anonyme |
| Subs offerts à la communauté | `Community gifted sub.webm` | chat Twitch anonyme |
| Bits | `Cheered.webm` | chat Twitch anonyme |
| Raid | `Raided.webm` | chat Twitch anonyme |
| Follow | `Followed.webm` | API Twitch : il faut `./strim --twitch` une fois |
| Don | `Tipped.webm` | non branché : Twitch n'a pas de dons natifs |

- **File d'attente** : les alertes passent l'une après l'autre, sans se chevaucher. Un follow en
  double (unfollow puis refollow) n'est affiché qu'une fois.
- **Son** : `assets/Twitch alerts/default.ogg` est joué pour toutes les alertes (5 s, fondu sur les
  3 dernières, environ −21 LUFS). Pour donner un son différent à une alerte, pose à côté un fichier
  du même nom en `.mp3`, `.ogg` ou `.wav` (par exemple `Raided.mp3`). Le son passe par OBS : on
  l'entend sur le stream et dans ton casque, même quand le son du bureau est coupé.
  `default.ogg` n'est pas versionné, car c'est un extrait de musique sous droits : garde-le en local.
- **Tester** : `./strim --test-alerte sub` (ou `follow`, `gift`, `gifts`, `cheer`, `raid`, `tip`,
  `all`).
- **Ancien service** : une source StreamElements ou Streamlabs déjà présente dans OBS est masquée
  automatiquement, pour éviter les doublons. Elle n'est pas supprimée.

Pour les follows, l'overlay reçoit un jeton Twitch, rafraîchi à chaque `./strim`. Il est stocké
dans la source OBS, comme le font StreamElements et Streamlabs, et n'autorise que la lecture des
follows et la modification du titre et de la catégorie.

## Son, clips, qualité

- **Micro** : le script ajoute trois filtres, réglables dans OBS :
  - réduction de bruit (RNNoise) ;
  - compresseur (4:1 à −18 dB) ;
  - limiteur (−3 dB).
- **Son du bureau (jeu)** : réglé à −8 dB pour que ta voix passe au-dessus du jeu, avec un limiteur à
  −6 dB contre les pics (explosions, cris de monstres…). Les volumes ne sont appliqués que si le
  curseur du mixeur n'a jamais été touché : tes propres réglages sont respectés.
- **Clips** : replay buffer de 30 s, avec le même encodage que le stream (aucun coût en plus). F6 sauvegarde.
- **Qualité** : à 6000 kb/s, le 1080p60 est un peu juste sur Twitch. `./strim --resolution 936p`
  donne une image plus nette ; `--resolution 1080p` revient en arrière.

## Chat

`overlays/chat.html` est une page locale qui se connecte anonymement au chat Twitch (lecture seule,
sans compte ni jeton). Elle affiche les emotes et le texte des abonnements et raids. Elle retire les
messages supprimés par les modos, ainsi que ceux des viewers bannis ou en timeout.

Options à ajouter à l'URL de la source « Chat Twitch » :

| Option | Effet |
|---|---|
| `&fade=90` | Durée d'affichage d'un message, en secondes (`0` = jamais effacé). |
| `&hidebots=0` | Affiche aussi les bots (Nightbot, StreamElements…), masqués par défaut. |
| `&hidecommands=0` | Affiche aussi les commandes `!…`, masquées par défaut. |
| `&size=20` | Taille du texte, en pixels. |

## Fichiers

| Fichier | Rôle |
|---|---|
| `strim.py` | Script principal (pilote OBS via obs-websocket). |
| `twitch_api.py` | Catégorie et titre Twitch (API Helix). |
| `strim.cmd`, `strim` | Lanceurs pour Windows et pour Git Bash. |
| `obs/strim.lua` | Script à charger dans OBS : raccourcis, compteur, compte à rebours, coupure du son. |
| `overlays/alerts.html` | Alertes vidéo (subs, gifts, bits, raids, follows). |
| `overlays/chat.html`, `overlays/screen.html` | Overlay du chat et écrans par défaut. |
| `assets/` | Image du Starting soon et vidéos des alertes. |
| `games.json` | Catalogue des jeux. |
| `config.json` | Réglages locaux (chaîne, images, titres, jetons Twitch). Non versionné. |
| `data/` | Compteurs de morts et état partagé avec le script OBS. Non versionné. |
