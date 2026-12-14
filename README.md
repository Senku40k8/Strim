# Strim

Configure OBS pour streamer sur Twitch en une commande :
- les scènes, la capture du jeu, le chat, les alertes et la webcam ;
- le compteur de morts pour les souls-like, qui compte tout seul en repérant l'écran « YOU DIED » ;
- les filtres du micro et les clips ;
- la catégorie et le titre Twitch, modifiables à tout moment depuis le panneau « Stream » d'OBS ;
- la musique choisie par les viewers (styles libres de droits) ;
- les clips Twitch avec F8 (en même temps que Medal) ;
- deux écrans seulement, Starting soon et Jeu, avec le son coupé pendant le Starting soon.

```
./strim                            # garde le jeu déjà sélectionné, sans webcam
./strim valorant                   # capture VALORANT (et catégorie Twitch), sans webcam
./strim eldenring webcam           # Elden Ring + webcam + compteur de morts
./strim eldenring 5min --live      # lance le stream sur le Starting soon, puis passe sur Jeu après 5 min
./strim eldenring cam Petit elden ring en détente   # titre pour ce stream seulement
./strim chemin/image.gif           # change l'image (ou vidéo) du Starting soon
./strim --jeux                     # liste des jeux connus
./strim --help                     # toutes les options
```

Le script peut être relancé autant de fois que nécessaire : il met à jour ce qui existe, sans jamais
rien dupliquer. Hors stream, il termine sur la scène Jeu (sur le Starting soon seulement avec un
compte à rebours). Au lancement du stream (Shift+F10 ou bouton d'OBS), OBS passe aussi sur Jeu, sauf
pendant un compte à rebours.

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
   - `./strim --twitch` connecte ton compte Twitch : catégorie et titre automatiques, panneau
     Stream, follows dans les alertes et clips F8.
6. Redémarre OBS une fois, pour activer le replay buffer (les clips).

Sous PowerShell ou cmd, `./strim` lance `strim.cmd`. Sous Git Bash, il lance le script `strim`.

## Raccourcis clavier

Ils sont fournis par `obs/strim.lua` et se modifient dans OBS → Paramètres → Raccourcis clavier.
Les changements de scène et le démarrage du stream passent par la source « Compte à rebours »
(une page locale avec le contrôle d'OBS) : le script Lua ne pilote jamais OBS directement, ce qui
évite le blocage d'OBS observé avec les anciennes versions.

| Touche | Action |
|---|---|
| **F10** | Transition Jeu ↔ Starting soon (sert aussi d'écran de pause) |
| **Shift+F10** | Démarre le stream ; pour le couper, deux fois en 3 s |
| F6 | Clip : sauvegarde les 30 dernières secondes dans le dossier Vidéos |
| F8 | Clip Twitch (en live). La touche reste utilisable par Medal : un seul appui fait les deux clips. |
| F9 | Musique dans ton casque : coupée / remise. Elle continue sur le stream. |
| F12 | Webcam (et son cadre) affichée / masquée sur la scène Jeu. Masquée, la caméra est libérée. |

Les morts sont comptées automatiquement. Les actions « +1 mort », « −1 mort » et « morts à zéro »
(deux appuis en 3 s) existent toujours, sans touche par défaut : attribue-leur une touche dans les
Raccourcis clavier si tu veux corriger à la main.

## Scènes

| Scène | Contenu | Son |
|---|---|---|
| **Starting soon** (`SSStwitch` ici) | Ton image en plein écran (bandes noires rognées automatiquement), plus le compte à rebours. | coupé |
| **Jeu** (« Scène » d'origine, renommée) | Capture du jeu, plus une colonne à droite avec le compteur de morts, la webcam et le chat. | normal |

Sur le Starting soon, le script coupe l'audio du bureau et les micros. En revenant sur Jeu, il ne
réactive que ce qu'il a lui-même coupé : un micro que tu avais coupé toi-même le reste.

Les anciennes scènes Pause et Fin sont supprimées par `./strim`, sauf si tu y as ajouté tes propres
sources.

La webcam (`./strim webcam`) est rognée de 15 % à gauche et à droite, et prend la largeur de la
colonne de droite (380×305 en 1080p). Elle a des coins arrondis et un cadre doux (liseré en dégradé
qui tourne lentement, léger halo : `overlays/webcam_frame.html`). Rognage, arrondi et cadre se
règlent avec `WEBCAM_CROP`, `WEBCAM_RADIUS`, `WEBCAM_RING` et `WEBCAM_GLOW` dans `strim.py`.
Le bandeau de la musique est collé juste au-dessus de la webcam, et le chat est en dessous. Sur
Valorant (`"webcam": "coin"` dans `overlay`), la webcam est dans le coin en bas à droite, la
musique juste au-dessus et le chat au-dessus de la musique.
Sans le mot `webcam`, elle est quand même préparée mais masquée : F12 l'affiche (par-dessus le haut
du chat, qui n'a pas été raccourci pour elle). Le titre du stream suit le jeu : en passant d'Elden Ring à Valorant sans
titre enregistré pour Valorant, « … sur Elden Ring (compteur de morts activé) » devient « … sur
VALORANT ». Le titre est ensuite gardé pour ce jeu, et modifiable dans le panneau Stream.

Pour un autre titre le temps d'un stream, écris-le après le jeu :
`./strim eldenring cam Petit elden ring en détente` (ou `--titre "..."` ; mets le titre entre
guillemets s'il contient une apostrophe). Il n'est pas gardé : la fois suivante, le titre par défaut
du jeu (`stream_title` dans `games.json`) revient. Un titre changé dans le panneau Stream ne sert que
pour les jeux sans titre par défaut. Un titre propre
à un autre jeu (« Valo sur les serveurs canadiens ») n'est jamais repris : sans titre prévu, le
nouveau jeu prend son nom comme titre. Le panneau Stream se met à jour tout seul toutes les 15 s
(sauf pendant que tu modifies un champ).

Les sources sont verrouillées pour éviter de les déplacer par accident. Leur placement se règle
dans `games.json` (voir ci-dessous) ; relance ensuite `./strim`.

## Rang Valorant

Sur Valorant, l'icône de ton rang s'affiche en bas à gauche de la webcam (F12 la masque avec elle).
Le service de fond relit ton rang toutes les 2 minutes avec l'API gratuite (non officielle)
HenrikDev, et télécharge les icônes depuis valorant-api.com dans `data/valorant_rank/`.

1. Crée une clé gratuite : rejoins le Discord de HenrikDev (lien sur
   https://github.com/Henrik-3/unofficial-valorant-api), puis génère une clé « Basic » sur
   https://api.henrikdev.xyz/dashboard/.
2. `./strim --cle-henrikdev HDEV-xxxx` (la clé reste dans `config.json`, jamais commitée).
3. Comptes : `./strim --valo-compte Pseudo#TAG@na` ajoute un compte et l'affiche ;
   `./strim --valo-compte eu` revient à un compte déjà ajouté.

Test : `python valorant_rank.py` affiche le rang lu, sans toucher à OBS. Journal :
`data/service.log`.

## Jeux (`games.json`)

Chaque jeu indique :
- l'exécutable à capturer (`exe`) ;
- s'il affiche le compteur de morts (`deaths`) ;
- éventuellement la zone verticale de la colonne de droite (`overlay.top` / `overlay.bottom`, en px
  sur une base de 1080), pour ne pas cacher l'interface du jeu ; avec `"webcam": "coin"`, la webcam
  va dans le coin en bas à droite ;
- éventuellement `"rank": "valorant"` pour afficher ton rang Valorant sous la webcam ;
- éventuellement `"music": false` pour couper la musique du chat sur ce jeu (Elden Ring et
  Monster Hunter Wilds : tu gardes la musique du jeu) ;
- éventuellement le nom de sa catégorie Twitch (`twitch_category`) ;
- éventuellement `"death_screen": "you_died"` pour compter les morts automatiquement (voir ci-dessous) ;
- éventuellement `stream_title`, le titre du stream par défaut pour ce jeu, remis à chaque
  `./strim <jeu>` (sauf titre donné pour ce stream). Titres actuels : Elden Ring « Joueur Monster
  Hunter sur Elden Ring (compteur de morts activé) », Valorant « Valo sur les
  serveurs canadiens », Monster Hunter Wilds « je régule l'environnement », Cyberpunk 2077 « A la
  recherche d'une cyber-piquouze pour mon cyber-paf ».

Un jeu absent du catalogue est cherché parmi les fenêtres ouvertes (lance-le avant `./strim`) et
ajouté automatiquement au catalogue. Le mot `morts` force l'affichage du compteur :
`./strim hades morts`.

## Morts automatiques

Pour Elden Ring et les Dark Souls, le service de fond (voir ci-dessous) lance `death_watch.py`. Deux fois par
seconde, il regarde une petite image de la capture du jeu. Quand le grand « YOU DIED » rouge
apparaît au centre, il ajoute +1 mort.

- Rien n'est lu dans la mémoire du jeu : aucun risque avec l'anti-triche.
- Il faut voir l'écran sur deux images de suite, puis plus rien n'est compté pendant 20 s. Une mort
  ne compte donc qu'une fois. En cas d'erreur, l'action « Strim : -1 mort » la retire (à
  attribuer à une touche dans les Raccourcis clavier).
- Les morts sont comptées sur les deux scènes, mais le compteur ne s'affiche que sur la scène Jeu.
- `./strim --morts-auto non` la désactive, `--morts-auto oui` la réactive (réglage gardé).
- Chaque mort détectée est enregistrée dans `data/service.log`, avec sa capture dans
  `data/deaths_detected/` (les 30 dernières), pour vérifier qu'il n'y a pas de faux positifs.
- Réglage fin : `python death_watch.py --debug` affiche les mesures en direct, sans compter ;
  `python death_watch.py capture.png` teste une capture d'écran.

## Musique choisie par le chat

La source « Musique » joue de la musique **libre de droits pour Twitch** : les playlists officielles
de NoCopyrightSounds (NCS), sans risque de son coupé sur les VOD ni d'avertissement DMCA. Les viewers
choisissent le style ; tout le monde a accès à toutes les commandes.

| Commande | Effet |
|---|---|
| `!help` (ou `!aide`, `!commandes`) | Affiche toutes les commandes sur l'overlay. |
| `!musique` | Affiche les styles et les commandes en bref. |
| `!style rock` (ou `!musique rock`) | Passe tout de suite au style choisi. |
| `!ajoute rap` | Ajoute un morceau de ce style à la file d'attente ; l'overlay annonce « Pseudo a ajouté un morceau Rap à la file d'attente (n° 2) ». |
| `!file` | Montre la file d'attente. |
| `!skip` | Morceau suivant. |
| `!pause` / `!play` | Pause et reprise. |
| `!vol 50`, `!vol+`, `!vol-` (ou `!monte`, `!baisse`) | Volume de 0 à 100 (par pas de 10). |
| `!son` | Titre en cours. |

Styles : chill, electro, rock, rap, trap, phonk, house, dubstep, dnb, pop, hype, ambient (plus des
synonymes : lofi, edm, hiphop, epic…). Le « rock » de NCS est surtout du rock électro ou alternatif,
et le « rap » du pluggnb.

- Le bandeau (titre, style, volume) est juste au-dessus de la webcam sur Jeu, et en bas à gauche
  sur le Starting soon. La musique continue en changeant de scène, et elle n'est **pas** coupée
  sur le Starting soon : seuls le micro et le son du jeu le sont.
- Le volume des viewers (0 à 100) est plafonné par le curseur « Musique » du mixeur d'OBS
  (−28 dB au départ) : à 100, la musique ne couvre pas le jeu.
- Styles et playlists se changent dans `overlays/music.json`. N'y mets que de la musique autorisée
  sur Twitch. NCS demande de créditer les artistes : le bandeau affiche le titre et « Musique : NCS ».
- `./strim --musique non` coupe la musique, `--musique oui` la remet.
- Tester sans le chat : `./strim --test-musique "!style rock"`.

## Panneau « Stream » (titre et jeu)

`./strim` ajoute à OBS un panneau **Stream** (menu Docks) : il affiche le titre et le jeu actuels
de ta chaîne, et permet de les changer, avec une recherche des jeux Twitch. Le titre saisi est
gardé pour ce jeu : le `./strim` suivant ne remet pas l'ancien.

- OBS réécrit sa configuration en quittant : le panneau est donc ajouté quand `./strim` lance OBS
  lui-même. Si OBS était déjà ouvert, `./strim` affiche l'adresse à coller dans Docks > Docks de
  navigateur personnalisés.
- Il utilise ta connexion `./strim --twitch`, pas celle d'OBS (Paramètres > Stream).
- Si Twitch refuse le compte connecté dans OBS (fenêtre « Échec du chargement des informations
  de la chaîne pour Twitch … 401 » au démarrage), `./strim` le déconnecte avant de lancer OBS, en
  gardant la clé de stream. Le panneau Stream remplace ce qu'il apportait. Une copie de l'ancienne
  config est gardée dans `basic.ini.bak-strim`, dans le dossier du profil OBS.
- Il est protégé par un jeton secret (dans `config.json`) : une page web quelconque ne peut pas
  changer ta chaîne.

## Clips Twitch (F8)

F8 crée un clip Twitch des dernières secondes du live, et Medal fait le sien avec la même touche.
Le lien du clip est noté dans `data/clips.txt`. Hors live, rien n'est fait. Il faut l'autorisation
`clips:edit` : relance `./strim --twitch` une fois.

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
  - compresseur (4:1 à −18 dB), avec +14 dB de gain pour que ta voix porte ;
  - limiteur (−3 dB).
- **Son du jeu** : seul le son du jeu part sur le stream. La source « Son du jeu » (capture audio
  d'application) suit le même .exe que la capture vidéo, et l'audio du bureau est coupé : Discord,
  navigateur et notifications ne s'entendent pas. Elle est à −8 dB pour que ta voix passe au-dessus du
  jeu, avec un limiteur à −6 dB contre les pics (explosions, cris de monstres…). Sans jeu précisé
  (capture du premier jeu en plein écran), `./strim` remet l'audio du bureau, sinon le stream serait
  muet. Les volumes ne sont appliqués que si le curseur du mixeur n'a jamais été touché : tes
  propres réglages sont respectés.
- **Clips** : replay buffer de 30 s, avec le même encodage que le stream (aucun coût en plus). F6 sauvegarde.
- **Plein cadre** : sur un écran plus haut que le stream (16:10, comme 2560x1600), l'image du jeu
  laisserait des bandes noires sur les côtés. Le service de fond rogne alors le haut et le bas de
  la capture pour qu'elle remplisse le stream, dès que le jeu est lancé. Ça enlève aussi les bandes
  noires que le jeu ajoute lui-même en 16:9. Un rognage fait à la main dans OBS n'est pas touché.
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

## Service de fond

`./strim` lance `service.py` en arrière-plan, sans fenêtre, avant d'ouvrir OBS. Il sert la page
de la musique sur `http://localhost:17385` (YouTube refuse de jouer depuis un fichier local), répond
au panneau Stream, compte les morts et crée les clips F8. Il s'arrête tout seul quand OBS se ferme :
lance toujours `./strim` avant de streamer. Journal : `data/service.log`.

Le panneau Stream est un fichier local : il s'affiche toujours, même si OBS est ouvert sans
`./strim`, et se connecte au service dès qu'il répond (« En attente du service de strim… » en
attendant, avec un nouvel essai toutes les 3 s).

## Fichiers

| Fichier | Rôle |
|---|---|
| `strim.py` | Script principal (pilote OBS via obs-websocket). |
| `twitch_api.py` | Catégorie et titre Twitch (API Helix). |
| `service.py` | Service de fond : pages web locales, morts automatiques, clips F8, panneau Stream. |
| `death_watch.py` | Morts automatiques : repère l'écran YOU DIED dans la capture du jeu. |
| `strim.cmd`, `strim` | Lanceurs pour Windows et pour Git Bash. |
| `obs/strim.lua` | Script à charger dans OBS : raccourcis, compteur de morts, coupure du son. |
| `overlays/countdown.html` | Compte à rebours du Starting soon, et relais des raccourcis F10 / Shift+F10. |
| `overlays/alerts.html` | Alertes vidéo (subs, gifts, bits, raids, follows). |
| `overlays/music.html`, `overlays/music.json` | Lecteur de musique piloté par le chat, et ses styles. |
| `overlays/stream.html` | Panneau Stream d'OBS : titre et jeu Twitch. |
| `overlays/webcam_frame.html` | Cadre autour de la webcam. |
| `overlays/chat.html`, `overlays/screen.html` | Overlay du chat et Starting soon par défaut. |
| `assets/` | Image du Starting soon et vidéos des alertes. |
| `games.json` | Catalogue des jeux. |
| `config.json` | Réglages locaux (chaîne, image, titres, jetons Twitch, jeton du panneau). Non versionné. |
| `data/` | Compteurs de morts, état partagé avec le script OBS, journal du service, liens des clips. Non versionné. |
