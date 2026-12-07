# Agent-nœud Bobi.Studio — contrat d'API & modèle de capacités

> **Statut : IMPLÉMENTÉ (en production)** — ce document est le **contrat d'API** d'une
> implémentation vivante. Version courante : la constante `VERSION` de `node_agent/agent.py`
> (qui porte aussi l'historique des versions). Code : `node_agent/agent.py` (côté nœud) ; client
> côté contrôleur : `app/node_driver.py`. Origine : la séparation control-plane / node-plane — le
> contrat ci-dessous fait foi et suit le code.

## 1. Rôle & positionnement

L'**agent-nœud** (`bobi-node-agent`) est un **daemon unique par machine**, seul composant à
installer sur un hôte Linux nu pour en faire un nœud Bobi.Studio **sans Proxmox**. Il offre au
contrôleur une **API HTTP scopée par token** qui a remplacé l'accès **root-SSH + API Proxmox**
d'origine (le backend Proxmox a été retiré).

Il **absorbe** tout ce que le contrôleur faisait en `ssh_run` sur l'hôte :
- `docker run/stop/rm/inspect` (cf. `docker_compute.deploy_compute`, `docker_driver.deploy_docker`) ;
- services hôte : `ip link … xdp off` (teardown MTL), `mkdir` de binds, montage `/dev/hugepages` ;
- **PTP** (`ptp4l`/`phc2sys`), piloté par `app/ptp.py` via l'agent.

### Ce qu'il N'EST PAS (garde-fou de périmètre)
- **≠ agent par-conteneur** (`script_templates/agent.py`, `:8081 deploy/start/stop/status`,
  `:8080` métriques) : celui-ci reste **dans** chaque conteneur et exécute le `script.py` du
  plugin. L'agent-nœud ne rend/exécute **aucun** script de plugin.
- **≠ contrôleur MTL** (`plugins/2110_io/docker/controller.py`, `:8080`/`:8081/nmos/subscribe`)
  qui vit **dans** le conteneur MTL.
- L'agent-nœud ne prend **aucune décision de routage broadcast** : il exécute des ordres de
  cycle de vie + expose santé/capacités. La logique reste au contrôleur.

## 2. Modèle de capacités

Un nœud = un **hôte** + un **ensemble de capacités** choisies **à l'installation** (et
ré-éditables en relançant l'installeur). L'agent ne provisionne et n'expose que le sélectionné.

| Capacité  | Provisionne (hôte) | Image(s) | Réseau conteneur | Notes |
|-----------|--------------------|----------|------------------|-------|
| `io2110`  | E810/ice, file queues, **hugepages**, bpffs, **PTP** (ptp4l+phc2sys sur PHC E810), MtlManager | `bobi-mtl` | `host` (`--privileged`) | 1 conteneur MTL/nœud (`--network host`). Requiert NIC compatible. |
| `compute` | réseau **macvlan** | `bobi-compute` | macvlan | plugins numpy (color_corrector, mixer, multiview, udc, avsync, delay, split, pyramide…) |
| `media`   | macvlan + dossier média (`/mnt/media`) | `bobi-media` | macvlan | player/recorder/transcoder/stills (GStreamer+ffmpeg) |
| `webrtc`  | macvlan | `bobi-webrtc` | macvlan | passerelle MediaMTX (binaire pré-baké) |
| `gpu`     | pilote NVIDIA **choisi selon la génération du GPU** (§4.6 : dépôt NVIDIA + modules ouverts pour Turing et plus récent, installeur `.run` 580 pour Maxwell/Pascal/Volta) + `libcuda` + `nvidia-container-toolkit` + runtime docker `nvidia` | `bobi-compute-gpu` (buildée SUR le nœud) | macvlan | **REBOOT requis** (chargement du module). Rattrapable après coup, cf. ci-dessous. Le pilote Debian 13 (550) n'est **plus** posé : trop vieux pour le runtime CUDA 12.8 de l'image (>= 570). |

| `decklink` | **rien** (déclaration seule) | — | — | « ce nœud porte une carte DeckLink » : ouvre le panneau du pilote Desktop Video (kind `blackmagic`, §4.6) dans Réglages → Nœuds ; l'archive du pilote se DÉPOSE, elle n'est pas récupérée automatiquement. |
| `gui`     | **rien** (déclaration seule) — exige `compute` | `bobi-gui` (couche fine FROM `bobi-compute`, buildée SUR le nœud : Réglages → Images) | macvlan | interfaces natives des plugins LV2 des consoles (plugin `plugin_gui`). Sans elle, la création d'un `plugin_gui` sur le nœud est refusée. |

- **PTP** est rattaché à `io2110` (le nœud qui fait du 2110 doit être PTP-locké). Un futur drapeau
  pourra distinguer « source PTP » vs « esclave ».
- Les capacités macvlan (`compute`/`media`/`webrtc`) partagent le même réseau macvlan du nœud.
- `io2110` (host-net) et les capacités macvlan **coexistent** sur la même machine (nœud tout-en-un).
- **Réseau containers différé (phase 2)** : le macvlan n'est plus figé à l'install. `install-node.sh`
  saute sa création si parent/subnet absents ; l'orchestrateur l'assigne APRÈS l'enrôlement en
  choisissant la carte parent dans l'inventaire `nics` de `/v1/capabilities`, puis crée le réseau via
  `/v1/host/networks/ensure`. subnet/passerelle = pool d'IP cluster ; VLAN = `net_vlan_tag`.
- **Deux MODES de réseau des conteneurs (agent ≥ 0.30.0)**, choisis par nœud via `driver` :
  - `macvlan` — « **réseau du site** » : chaque conteneur est une machine du LAN, avec son IP
    dessus. C'est l'historique, et le défaut quand `driver` est absent. ⚠ Le noyau isole une
    interface parente de ses enfants macvlan : sur un nœud qui porte AUSSI l'orchestrateur
    (tout-en-un), l'hôte ne joint pas ses propres conteneurs sans interface macvlan côté hôte.
  - `bridge` — « **réseau interne** » : subnet privé (172.30.0.0/24 par défaut), joint
    nativement par l'hôte, sortie par NAT. L'agent fixe le nom du pont hôte
    (`com.docker.network.bridge.name`, borné à 15 caractères) : sans ça Docker invente
    `br-<12 hex>`, qui change à chaque recréation — ni le pare-feu ni un diagnostic ne peuvent
    alors nommer deux fois la même interface.

  Un réseau du nom demandé déjà présent **sous un autre pilote** donne un **409** qui nomme le
  pilote en place : l'agent ne détruit rien de lui-même (lui seul ignore quels conteneurs
  tombent avec le réseau), et il ne répond jamais « created: false » sur un mode qui n'est pas
  celui qu'on lui a demandé. La réponse porte toujours `driver` — c'est là-dessus que le
  contrôleur vérifie ce qui a RÉELLEMENT été posé, un agent antérieur à 0.30.0 ignorant le
  champ et créant un macvlan en répondant « ok ». Garde : `tests/verif_node_agent_reseau_mode.py`.
- L'inventaire `networks` de `/v1/capabilities` liste **tous** les réseaux non intégrés (plus de
  liste blanche de pilotes, qui cachait un réseau interne), avec `driver`, `subnet` et `parent`.

### Rattraper une capacité oubliée à l'enrôlement (`--add-caps`)

Le profil d'enrôlement est **consommé une fois** : une capacité non cochée n'était pas rattrapable
sans réinstaller. Une liste `capabilities` périmée n'est pas cosmétique — elle est MUETTE et
structurante : `node_health` ne sonde pas le PTP d'un nœud sans `io2110` déclaré,
`images._node_needs_image` ne le compte pas comme cible de build, `node_recovery` s'y réfère.

`install-node.sh --add-caps <csv>` provisionne **la seule capacité demandée** puis sort. Il
**FUSIONNE** la capacité dans `config.json` — le reste du fichier est préservé à l'octet près. C'est
la raison d'être du mode : une install complète relancée **réécrit `config.json` en entier**
(`mtl_iface`, `lcores`, `macvlan_network` blanchis si les arguments d'origine ne sont pas tous
reproduits — or le parent macvlan n'est pas en base) et, **sans `--token`, régénère le token de
l'agent**, ce qui fait perdre le nœud au contrôleur.

- **Depuis l'UI** : Réglages → nœud → ligne « Capacités » — elle n'affiche que les capacités
  PRÉSENTES ; le bouton « ＋ Ajouter » ouvre un menu listant les manquantes (avec la mention du
  redémarrage quand la capacité l'impose). `POST/GET /api/nodes/<id>/capabilities` — le contrôleur pipe le script
  sur `stdin` de `/v1/host/exec` (aucune dépendance à un payload présent sur le nœud), puis rappelle
  `node_driver.register` pour resynchroniser la base depuis `/v1/capabilities`.
- **Les sept capacités sont rattrapables.** Chacune est une fonction `provision_<cap>()` du script,
  appelée aussi bien par l'install complète que par `--add-caps` — un seul chemin de code. `gui`
  (2026-10-18) n'a rien à provisionner : elle est seulement fusionnée dans `config.json`, refusée si
  `compute` manque (script et contrôleur), et l'image `bobi-gui` se construit ensuite sur le nœud.
  `decklink` est, comme `gui`, une déclaration seule. Un nom hors des sept **refuse net**.
- **Les réglages amenés par la capacité voyagent avec elle** : `_add_cap_args()` reconstruit
  `--mtl-iface`/`--lcores`/`--hugepages`/`--ptp-domain`/`--kernel-pkg` (io2110, depuis `nodes` +
  `enroll_profile` + réglages cluster) et `--media-mount` (media). Ce qui n'est pas en base est
  **omis**, jamais deviné : le script bascule alors dans son mode différé et le dit.
- **`io2110` : le blob DDP E810 est déposé séparément** (`/v1/host/exec` + `base64 -d`, puis
  `DDP_SRC=…`) — 1,4 Mo vendorés dans le dépôt qui ne voyagent pas avec un script pipé sur stdin.
  Sans DDP, `ice` démarre en Safe Mode (ni PTP matériel ni steering) → dépôt raté = rattrapage
  **annulé sans toucher à l'hôte**, plutôt qu'une capacité 2110 muette.
- **★ `io2110` DÉSACTIVE chrony sur le nœud.** L'horloge d'un nœud 2110 porte du TAI, posée par le
  client PTP interne de libmtl (§2a bis) ; sur un nœud qui devient io2110 *après coup*, chrony est
  déjà installé et deux disciplines battraient sur la même horloge — chrony ramènerait REALTIME vers
  l'UTC, soit **37 s d'erreur pour le moteur**, sans que rien ne le signale. Conséquence assumée et
  annoncée : tant que le moteur MTL ne tourne pas, ce nœud n'a plus de discipline d'horloge.
- **Réseau containers absent ≠ échec.** Le macvlan est différé par conception (la carte parente se
  choisit, ne se devine pas) : le script **avertit** sans lever son drapeau d'échec, et
  l'orchestrateur relaie l'étape restante dans ses « Suites » — sortir en `rc≠0` pousserait à
  ré-appuyer sur le bouton alors que l'action utile est ailleurs.
- **Ajout seulement, jamais retrait** : on ne désinstalle pas un pilote, on ne rend pas des
  hugepages, on ne détruit pas un macvlan. Un « décocher » qui n'éditerait que la déclaration
  laisserait la base mentir sur l'état de l'hôte.
- **L'échec est porté par le code de sortie.** Les étapes restent best-effort (une install pilote
  ratée ne doit pas bloquer l'agent) mais posent un drapeau `<CAP>_FAIL` qui devient le `rc`. Sans
  ça, l'UI afficherait « ✓ fait » sur un stack absent — exactement le mensonge dell-1
  (`gpu_capable=1` alors que CUDA était cassé). Le vert GPU reste conditionné à la **sonde réelle**
  (`_probe_gpu` : nvidia-smi + runtime + CUDA userspace), jamais au succès du bouton.
- **Suites automatiques** : après un rattrapage `compute`/`media`/`webrtc` réussi, le contrôleur
  pousse les images runtime PARTAGÉES (`_provision_shared_images`, appelé **après** le resync
  puisqu'il lit les capacités relues) et signale si le réseau containers manque encore.

## 3. Modifications du schéma `nodes`

Ajouts (migrations idempotentes dans `init_db`, motif existant) :

| Colonne          | Type | Rôle |
|------------------|------|------|
| `capabilities`   | TEXT (JSON array) | ex. `["io2110","compute"]` — **source de vérité** de l'éligibilité |
| `agent_url`      | TEXT | `http://<host>:<port>` de l'agent |
| `agent_token`    | TEXT | secret partagé (ou réf. settings) |
| `agent_version`  | TEXT | version de l'agent (compat) |
| `last_seen`      | TEXT | horodatage du dernier heartbeat OK |

- Les champs ad hoc actuels (`compute_image`, `media_image`, `docker_network`, `mtl_iface`,
  `mtl_capable`, `lcores`, `mxl_mount`) **restent** (rétro-compat) mais sont **dérivés/peuplés par
  l'agent** via `/capabilities`. L'éligibilité (`docker_compute.pick_compute_node`,
  `_eligible_docker_nodes`…) migre vers un test sur `capabilities`.
- `kind` conserve sa valeur (`docker`) ; un nœud à agent ⇒ `kind`
  reste mais le dispatch passe par le client agent (cf. §7). Le kind `proxmox-lxc` n'existe plus
  (backend Proxmox retiré).

## 4. API HTTP — contrat `/v1`

- **Base** : `http://<host>:<port>/v1` (port par défaut **9100**, configurable).
- **Auth** : en-tête `X-MXL-Node-Token: <token>` sur **toutes** les routes (sauf `/v1/ping`).
  Comparaison à temps constant (`hmac.compare_digest`), cf. modèle `_update_token_ok`.
- **Erreurs** : JSON `{ "ok": false, "error": "<msg>" }` + code HTTP (400 requête, 401 token,
  403 certificat client qui n'est pas celui d'un contrôleur (§8), 404 introuvable, 409 conflit, 500 hôte/docker, 503 capacité non provisionnée).
- **Idempotence** : `POST /containers` avec un `name` existant **réconcilie** (recrée si la spec
  diffère, no-op sinon) — pas d'erreur 409 par défaut.

### 4.1 Découverte & santé (non authentifié : `/ping` seulement)
```
GET /v1/ping            → { "agent": "bobi-node-agent", "version": "x.y.z" }   (liveness, no token)
GET /v1/capabilities    → (cf. §5) alimente la ligne nodes
GET /v1/health          → (cf. §6) heartbeat riche pour le dashboard
```

### 4.2 Cycle de vie des conteneurs
```
POST /v1/containers                      → crée+démarre (spec §4.4) ; idempotent
GET  /v1/containers                      → [ {name,status,image,started_at} ]
GET  /v1/containers/{name}/status        → { status: running|exited|absent, exit_code, ... }
POST /v1/containers/{name}/start
POST /v1/containers/{name}/stop          → { timeout_s? }
POST /v1/containers/{name}/destroy       → { } (rm -f ; + xdp-off si conteneur io2110)
GET  /v1/containers/{name}/logs?tail=N   → { lines: [...] }   (diagnostic crash, cf. audit B3)
```
**Mémoire locale des specs (agent ≥ 0.20.0)** : `POST /v1/containers` écrit la spec reçue dans
`/var/lib/bobi-node-agent/specs/<name>.json` (dossier `0700`, fichier `0600`) ; `stop` et `destroy`
l'**oublient** — dans les deux cas l'intention devient « arrêté », et recréer derrière un arrêt
volontaire ferait de l'agent un second décideur. Sert au seul cas que Docker ne couvre pas : un
conteneur en `--rm` (moteur MTL) qui a DISPARU (cf. §4.5). ⚠ La spec contient le matériel mTLS du
conteneur et son jeton d'agent ; la portée d'une fuite reste ce conteneur-là, dont l'identité
(`bobi://container/<vmid>`) est justement celle que les agents refusent.

### 4.5 Chien de garde de script (agent ≥ 0.20.0)

**Transport : l'espace RÉSEAU du conteneur, pas le réseau du nœud.** Nos conteneurs sont en macvlan, et une
interface macvlan enfant ne parle **jamais** à la pile de son interface parente : un nœud joint les
conteneurs de ses voisins, jamais les siens (mesuré sur dl360-1 : 100 % de perte vers son propre
conteneur, 0 % vers celui d'en face). L'agent-nœud lance donc une sonde Python qui appelle
`127.0.0.1:8081` **depuis l'espace de noms réseau du conteneur**, avec le matériel du conteneur
(`/etc/bobi-tls`, `$MXL_AGENT_TOKEN`).

**Depuis 0.31.0, par `nsenter -t <pid> -n`, plus par `docker exec`** (0.21.0 à 0.30.x). `docker exec`
fait tourner runc, qui rejoint le cgroup du conteneur et donc **son cpuset** : toutes les 15 s, sur chaque
conteneur, un démarrage de processus atterrissait sur ses cœurs, dédiés compris. Mesuré sur la Z8 le
2026-11-08 (ftrace sur le CPU 9 de la console audio à 48/72) : 36 des 52 blocages > 1,6 ms de son fil
temps réel. Avec `nsenter`, la sonde reste dans le cgroup de l'agent et sur ses cœurs de service
(§4.3 bis) ; le TLS est lu par `/proc/<pid>/root/etc/bobi-tls` (la vue du conteneur), le jeton dans
l'environnement d'init du conteneur, et les PID sont relus en UN `docker inspect` par tour. Sans
`nsenter` sur le nœud, repli sur `docker exec`, signalé une fois par conteneur dans le journal du
chien de garde. Côté conteneur, ce chemin est ouvert par l'exemption **loopback** (§8), bornée
aux deux mêmes endpoints. Rien à router, rien à distribuer, et le mécanisme reste valable en
bridge, en ipvlan et en topologie séparée. L'ouverture par cert de nœud (`bobi://node/<id>`) reste
en place pour les topologies où l'hôte peut joindre ses conteneurs.

Boucle de fond, période 15 s. Couvre **un seul cas** : un script mort à l'intérieur d'un conteneur
qui, lui, tourne toujours (`script_stopped`). Docker ne le voit pas — son `--restart` surveille le
PID 1, l'agent par-conteneur, qui va très bien — et c'est le contrôleur qui relève normalement ce
cas (`app/metrics.py`). Le chien de garde prend le relais **quand le contrôleur est absent**.

Garde-fous, dans l'ordre où ils s'appliquent :
1. **Inhibition** — n'agit que si aucune requête authentifiée du contrôleur depuis 60 s
   (`LAST_CONTROLLER`, déjà tenu par `_auth_ok`). Il **observe** en permanence, il n'**agit** que
   dans le silence.
2. **Intention** — ne relance que ce qu'il a vu tourner au tour précédent. Un script arrêté avant la
   coupure reste arrêté. C'est ce qui remplace un drapeau `supervise` qu'il faudrait persister.
3. **Plafond** — backoff exponentiel (10 s doublés, plafond 300 s) puis abandon définitif à 5
   tentatives. Un script qui meurt en boucle est un diagnostic, pas une chose à relancer.
4. **Périmètre** — conteneurs `bobi-*` en réseau macvlan uniquement. Les `--network host` (moteur
   2110) sont ignorés : leur `:8081` est hors de ce contrat, et relancer un moteur DPDK à l'aveugle
   masquerait une panne matérielle.

Ce qu'il ne fait **pas** : redéployer (rendre un script exige `deploy_config` et le registre de
plugins, donc la base — `/status.path` vide ⇒ il constate et attend), recâbler, réallouer, décider.

Coût maîtrisé (0.20.1) : réseau/IP/jeton sont figés au `docker run` → `docker inspect` **mémoïsé
pour la vie du conteneur** (les relire à chaque tour faisait ~3 processus docker par seconde sur un
nœud à 47 conteneurs, en permanence, sur la machine qui compose en direct) ; et un conteneur qui ne
répond jamais — image antérieure à l'ouverture d'identité, donc notre cert refusé — est **espacé
jusqu'à 10 min** au lieu d'être re-sollicité toutes les 15 s pour toujours.

Réglages `config.json` : `watchdog` (défaut **actif**), `watchdog_recreate` (défaut **inactif** —
recréation d'un conteneur `--rm` disparu depuis la spec locale, UNE tentative ; à armer site par
site en connaissance de cause). Tout ce qu'il fait est journalisé et remonté dans `/v1/health`.

### 4.3 Services hôte (gatés par capacité → 503 si absente)
```
POST /v1/host/xdp-off          { iface }                 (io2110)
POST /v1/host/images/ensure    { image, source? }        → pull/load si absente
GET  /v1/host/ptp              → { running, locked, gm_id, offset_ns, iface }   (io2110)
POST /v1/host/ptp/{start|stop|restart}                   (io2110)
POST /v1/host/networks/ensure  { name, driver?, parent, subnet, gateway, vlan?, ip_range? }
                               → réseau des conteneurs idempotent, dans le MODE demandé
GET  /v1/host/core-snapshot    → charge instantanée par cœur (mesure sans effet de bord, ~0,5 s) ;
                               alimente le constat de placement (`app/placement.py`)
```

### 4.3 ter Horloge (`/v1/host/clock`, agent ≥ 0.18.0) — le seul endpoint où le TEMPS DE RÉPONSE FAIT PARTIE DU CONTRAT
```
GET  /v1/host/clock  → { ok, version, recv_utc_ns, recv_tai_ns, send_utc_ns, send_tai_ns }
```
`recv_*` sont lues à l'entrée du handler, `send_*` juste avant l'écriture de la réponse : le
contrôleur en tire un offset par le **modèle NTP à quatre estampilles** (`app/clocks.py`,
`_echange_clock`), ce qui **retire de la mesure le temps passé dans le nœud**.

Trois propriétés font la précision de cet endpoint. Les casser ne provoque aucune erreur — juste
une page Horloges qui remesure sa propre latence, ce qu'elle a fait pendant des mois :

1. **Deux appels système, rien d'autre.** Ni `subprocess`, ni lecture de fichier, ni journalisation
   dans le chemin. `CLOCK_TAI − CLOCK_REALTIME` **est** le `tai_offset` du noyau : le dériver évite
   un `adjtimex`.
2. **Tête et corps en UN SEUL `write`.** En deux écritures, la seconde attend l'ACK de la première
   (Nagle) : jusqu'à 40 ms de retard, soit l'ordre de grandeur qu'on prétend mesurer.
3. **`send_*` lue au plus tard**, juste avant l'écriture — ce qui la suit n'est que du formatage.

Côté contrôleur, symétriquement : la connexion (TCP + poignée de main TLS) est établie **avant**
le démarrage du chronomètre. Sinon son coût, entièrement à l'aller, redevient un biais.

Agent < 0.18.0 → 404, et le contrôleur retombe sur sa sonde shell (`host/exec`), avec ±25 ms
d'incertitude annoncée. C'est le champ `mesure` (`agent_natif` / `sonde_shell`) qui le dit.

### 4.3 bis Images & exec hôte (non gatés par capacité)
```
GET  /v1/host/images/export?tag=…   → stream binaire `docker save <tag>` (application/octet-stream)
POST /v1/host/images/load           corps = archive binaire (docker save) → `docker load`
POST /v1/host/images/build?tag=…    corps = contexte tar.gz (Dockerfile à la racine) → `docker build` local
POST /v1/host/exec                  { cmd, input?, timeout? } → { rc, stdout, stderr }
POST /v1/host/housekeeping          { cpus } → { ok, cpus, applied, error }        (≥ 0.31.0)
POST /v1/host/isolation             { containers: {nom: cpus} } → { ok, wanted, state, error }  (≥ 0.32.0)
```
- **`housekeeping`** (≥ 0.31.0) : les **cœurs de service** — où l'agent, et TOUT ce qu'il lance
  (`host/exec`, docker, sonde du chien de garde), a le droit de tourner. Posés sur tous les fils de
  l'agent (les enfants en héritent), gardés dans `/var/lib/bobi-node-agent/housekeeping.json` et
  reposés au démarrage avant le premier fil ; `""` = aucune frontière (comportement d'avant). Le
  contrôleur y pousse `node_health.housekeeping_cpus` — tous les processeurs du nœud moins les
  réservés (dédiés, lcores du moteur 2110), moins ce que le pool ferme (jumeaux HT, cartes d'E/S),
  moins la bande isolée — depuis le relevé de santé, seulement quand elle diffère de `housekeeping.cpus` dans
  `/v1/health`. Pourquoi : sur la Z8 le 2026-11-08, le `nvidia-smi` du relevé GPU, lancé par l'agent
  sur n'importe quel processeur, a bloqué jusqu'à 8,8 ms le fil temps réel de la console audio sur
  son cœur dédié. `400` sur une liste mal formée ou sans aucun processeur en ligne (rien n'est changé).
  **Depuis 0.31.1**, la même frontière borne aussi `docker.service` et `containerd.service`
  (`systemctl set-property --runtime … AllowedCPUs=`, reposé au démarrage ; `housekeeping.services`
  dans `/v1/health` dit le résultat par service) : `dockerd` et les `containerd-shim` lancent `runc`
  depuis LEUR affinité. Leurs cgroups ne sont pas ceux des conteneurs (`docker-<id>.scope`, à côté sous
  `system.slice`) : aucun cpuset de conteneur n'est touché. Mesuré sur dell-1 le 2026-11-08 (ftrace sur
  le CPU 13 d'une console à 32 échantillons) : les 20 blocs en retard en 20 min suivaient tous un `runc`
  lancé par `dockerd` — le `runc --version` que provoque chaque `docker version`, que l'agent appelait à
  chaque relevé de santé. La version de Docker n'est plus relue que toutes les 10 min.
- **`isolation`** (≥ 0.32.0) : les cœurs dédiés deviennent des **partitions cpuset** du noyau
  (cgroup v2, partition « distante », noyau ≥ 6.7). Le contrôleur pousse
  `node_health.isolation_wanted` — `{nom docker: cœurs réservés}` de chaque conteneur vivant du nœud
  qui tient une réservation, **moteur 2110 exclu** (ses autres fils partagent le cpuset des lcores) —
  depuis le relevé de santé, seulement quand elle diffère de `isolation.wanted`. Pour chaque conteneur,
  l'agent isole SON cpuset, qui doit tenir dans la réservation (une console réserve son jumeau HT mais
  n'en utilise qu'un) : `system.slice/cpuset.cpus.exclusive` = l'union, puis sur le `docker-<id>.scope`
  `cpuset.cpus.exclusive` et `cpuset.cpus.partition` — `isolated` pour un seul CPU, `root` pour
  plusieurs (l'ordonnanceur répartit encore DANS la partition). Ces CPU sortent alors de TOUS les autres
  cgroups, présents ou futurs, avec ou sans liste : un `docker run --rm` sans `--cpuset-cpus`, le worker
  udev réveillé par sa veth n'y vont plus. Le noyau refuse (`… invalid (Cpu list in cpuset.cpus not
  exclusive)`) tant qu'un voisin MEMBRE liste un de ces CPU explicitement : l'agent les retire de sa
  liste — une partition valide les lui prendrait de toute façon, il tourne donc au même endroit — sauf
  s'il n'en resterait aucun ; ce voisin est alors nommé dans `isolation.state.<nom>.blockers`, et le
  contrôleur lève `alert.resource.isolation_refused` (une fois par cause). Fil de rattrapage toutes les
  10 s (un conteneur recréé change de cgroup) ; une partition plus voulue est rendue ; carte gardée dans
  `/var/lib/bobi-node-agent/isolation.json`. Réglage `dedicated_cpu_isolation` = `0` → carte vide, tout
  est rendu. Mesuré sur dell-1 (console audio à 32/72, ftrace sur son CPU, 45 min) : cœur seulement
  réservé, 9 réveils > 300 µs, pire 1,09 ms (conteneurs jetables, udev) ; cœur isolé, ~170 conteneurs
  jetables provoqués exprès, 0 retard, pire réveil 227 µs (2026-11-09).
  **Depuis 0.32.1**, la carte porte aussi les jumeaux HT que le pool partagé FERME à cause d'une
  réservation (une console réserve 13 et ferme 57) ; les CPU réservés qu'aucun conteneur n'utilise
  vont dans une partition VIDE, `system.slice/bobi-reserved` (`isolated`, retirée quand il n'en reste
  plus). Mesuré sur dell-1 : jumeau 57 chargé, le bloc de la console sur 13 passait de 107 µs à 174 µs
  (calcul) et 216 µs (mémoire). Un jumeau OUVERT au partage n'est pas gardé : c'est la règle des cœurs
  qui en décide, pas l'agent.
  **Depuis 0.32.2**, les interruptions de périphériques sont écartées des CPU partitionnés : une
  partition arrête les tâches, pas les IRQ. L'agent ne fait que RÉTRÉCIR l'affectation de chaque IRQ
  (et `/proc/irq/default_smp_affinity`, pour les IRQ créées plus tard), ce qui garde l'aiguillage posé
  au démarrage sur un nœud 2110 ; une IRQ posée seulement sur des CPU isolés part sur les CPU ni isolés
  ni partitionnés. À la libération, chaque IRQ retrouve son affectation d'origine. **Depuis 0.32.9**, ce
  qui a été retiré est gardé dans `/var/lib/bobi-node-agent/irq_taken.json`, lié au démarrage
  (`boot_id`) : un redémarrage de l'agent entre les deux (sa mise à jour) ne laisse plus l'affectation
  rétrécie, et un fichier d'un autre démarrage n'est jamais rejoué. Les IRQ gérées par le noyau
  (une file par CPU, ex. `megasas`) refusent l'écriture : elles servent les E/S lancées depuis ce CPU,
  elles sont listées dans `irq_unmovable`. Mesuré sur dell-1 (2026-11-09, 60 s) : la garde recevait
  `eno3` (16/s) et `mlx4` (0,5/s), le CPU 42 d'un mélangeur `ahci` (1/s) ; le CPU de la console, rien.
  **Depuis 0.32.3**, le corps accepte `mce_off` (booléen, gardé avec la carte). Vrai ET au moins un CPU
  partitionné → le sondage MCE du noyau est coupé (`/sys/devices/system/machinecheck/…/check_interval`
  à 0, réglage GLOBAL du nœud) ; la valeur d'origine est gardée dans
  `/var/lib/bobi-node-agent/mce_check_interval.saved` et rendue dès que la condition tombe, même après un
  redémarrage de l'agent. Un sondage déjà à 0 avant nous n'est pas touché (`off_by_host`). Le contrôleur
  l'envoie selon le réglage `mce_polling` (`keep` par défaut | `off_when_isolated`, Réglages → CPU), et
  seulement à un agent qui remonte `mce_off`. Mesuré sur dell-1 (2026-11-09) : `mce_timer_fn` 340 µs sur
  le CPU d'une console toutes les ~5 min, seule cause de ses 4 retards en 45 min à 16/16 (333 µs par bloc).
  **Depuis 0.32.5**, deux gardes contre une partition qui tombe sans se relever. (1) Un voisin allégé de
  ses CPU l'est aussi dans systemd (`systemctl set-property --runtime <unité> AllowedCPUs=…`) : systemd
  garde sa propre copie et la réécrit au prochain `daemon-reload`. (2) Une partition lue `… invalid` est
  repassée par `member` puis reposée : le noyau ne la revalide jamais seul, et réécrire le même mode ne
  fait rien. Mesuré sur dell-1 (2026-11-09 → 11) : un conteneur lancé à la main avec
  `--cpuset-cpus 0-12,14-87`, un `daemon-reload` → 9 partitions sur 10 invalides pendant 36 h (seule
  celle du CPU 13, absent de la liste, a tenu) ; les conteneurs « dédiés » tournaient sur le pool partagé,
  leurs cœurs restaient vides.
  **Depuis 0.32.7**, une partition n'est plus jamais LAISSÉE `invalid`. Refusée par le noyau, elle est
  rendue aussitôt à `member` (exclusifs vidés), le refus reste signalé (`status: invalid`, `partition` = le
  texte du noyau, `retry_in_s`) et elle n'est retentée qu'après 5 min. Et la partition d'un conteneur est
  défaite AVANT `docker stop`, `docker rm` et la recréation, sans être reposée pendant. Constat sur un HPE
  DL360 Gen10 en 6.12.117 (2026-11-15) : une partition refusée, retentée toutes les 10 s, puis réécrite
  par systemd → avertissements du noyau (`cpuset.c` `update_parent_effective_cpumask`, puis
  `partition_xcpus_del`) ; le nœud s'est figé à la destruction suivante d'un conteneur, reprise par l'iLO.
- **`images/export`** (GET, `?tag=` requis) : streame `docker save <tag>` en
  `application/octet-stream`. L'agent est en HTTP/1.0 → **corps délimité par la fermeture de
  connexion** (ni Content-Length ni chunked ; le client lit jusqu'à EOF). `400` sans tag, `404`
  si l'image est absente. Usage : relais **build-on-node → distribution** — l'orchestrateur
  buffer l'archive en fichier temporaire puis la POST vers les autres nœuds via `images/load`
  (évite tout registry).
- **`images/load`** (POST) : corps **binaire** (archive `docker save`), `Content-Length`
  requis (`400` sinon), lu par morceaux (pas de 2 Go en mémoire) et pipé dans `docker load`.
  Retour `{ ok, output }` (queue de la sortie, 300 caractères ; `500` si `docker load` échoue).
- **`images/build`** (POST, `?tag=` requis) : corps **binaire** = contexte de build `tar.gz`
  (avec `Dockerfile` à la racine), extrait dans un répertoire temporaire puis
  `DOCKER_BUILDKIT=1 docker build -t <tag>` **local** (timeout 2400 s). Retour toujours `200` :
  `{ ok, rc, output }` (sortie BuildKit, queue 2000 caractères — pas de live stream). Ferme le
  dernier besoin de root-SSH pour les builds sur nœud.
- **`exec`** (POST) : exec hôte générique token-gated — exécute `bash -c <cmd>` **localement**
  sur le nœud (`timeout` en secondes, défaut 300 ; `input` optionnel passé sur stdin). Retour
  `200` avec `{ rc, stdout, stderr }` (même contrat que `host_ops.ssh_run`). Les endpoints
  structurés (containers/images/networks/ptp/xdp) restent préférés ; `exec` couvre le reste
  des host-ops (MTL/VF/binds) sans énumérer chaque commande.

### 4.3 quater Fichiers du volume média (agent ≥ 0.24.0 / 0.25.0 / 0.26.0 / 0.27.0)
Tous les chemins `dest` sont RELATIFS au volume média (`media_mount`, défaut `/srv/mxl-media`) ;
un chemin qui en sort (`..`, lien symbolique) est refusé (`400`). Aucune route n'écrit jamais
par-dessus un fichier existant (`409`, `exists: true`). Écriture en priorité disque « idle ».
```
POST /v1/host/transfer/fetch     { id, url, dest, size?, mtime?, rate? }   (0.24.0) copie nœud → nœud
GET  /v1/host/transfer/status?id=  /  POST /v1/host/transfer/cancel { id }
POST /v1/host/transfer/upload?dest=&mtime=                    (0.25.0) corps entier → `.partial` → renommé
POST /v1/host/transfer/upload?dest=&offset=&total=            (0.26.0) un MORCEAU d'un envoi reprenable
GET  /v1/host/transfer/upload/state?dest=                     (0.26.0) → { partial_size, exists, free }
POST /v1/host/transfer/upload/finish  { dest, size, mtime? }  (0.26.0) → { ok, size }
POST /v1/host/transfer/upload/abort   { dest }                (0.26.0) → { ok, removed }
```
- **Envoi reprenable** (fichier du poste d'un utilisateur relayé par le contrôleur, cf.
  `app/media_upload.py`) : chaque morceau est AJOUTÉ à `<dest>.partial` seulement si
  `offset` = taille actuelle du `.partial` ; sinon `409` avec `partial_size` = la taille RÉELLE
  — c'est d'elle que repart toute reprise, jamais du compte de l'appelant. Un morceau coupé en
  route laisse ce qui est arrivé (préfixe exact, `400` + `partial_size`). Un seul morceau à la
  fois par destination (`409 busy`). Corps d'un refus vidé avant la réponse.
- **Espace libre** : avec `total`, refus `507` (`no_space`, `free`, `needed`) si le volume n'a pas
  `total − offset + 1 Gio`.
- **Finalisation** : taille du `.partial` = `size` exigée (`409` + `partial_size` sinon), puis
  lien dur vers `dest` (atomique, échoue si la cible existe), `.partial` retiré, date reposée.
- **Abandon** : supprime le `.partial` ; le fichier final n'est jamais touché.
- Contrôleur : `node_driver.upload_capable` (0.25.0, corps entier) / `upload_resumable`
  (`RESUMABLE_UPLOAD_MIN_AGENT` = 0.26.0, morceaux). Le `.partial` n'a pas d'extension média :
  le relevé du volume l'ignore.

**Port de transfert** (`transfer_port`, défaut `9101`, ouvert seulement avec le TLS) — LECTURE
seule d'un fichier du volume, en mTLS : certificat de NŒUD ou de contrôleur, jamais de conteneur.
```
GET /v1/transfer/read?g=<autorisation>      Range: bytes=a-b | bytes=a- | bytes=-n
```
- `g` = `<b64url(json {p, sz, exp})>.<hex HMAC-SHA256(jeton du nœud)>` (`node_driver.transfer_grant`) :
  UN fichier, sa taille (`409` si elle a changé), une échéance (`403` au-delà).
- Sans `Range` : `200`, fichier entier. `bytes=a-` (0.24.0) : `206` à partir de `a` ; `a` égal à la
  taille rend `206` vide (reprise d'un `.partial` déjà complet par `curl -C -`), au-delà `416`.
- **0.27.0** : `bytes=a-b` (fin INCLUSE, bornée à la taille) → `206` + `Content-Range: bytes a-b/T`
  + `Content-Length` exact ; `bytes=-n` = les n derniers octets ; début ≥ taille → `416` +
  `Content-Range: bytes */T`. La connexion est **gardée ouverte** (HTTP/1.1, chaque réponse a sa
  longueur) : le contrôleur enchaîne les plages d'un proxy sur la même connexion mTLS. Inactivité
  bornée à 120 s côté agent ; le contrôleur ferme les siennes plus tôt (30 s).
- Contrôleur : `transfer_capable` (0.24.0, lecture en flux, export / copies) ;
  `transfer_range_capable` (`TRANSFER_RANGE_MIN_AGENT` = 0.27.0) → plages exactes sur un pool
  de connexions par nœud (`media_registry.read_node_range`) ; agent plus ancien : `bytes=a-` coupé
  par le contrôleur (connexion perdue à chaque lecture).

### 4.6 Pilotes hôte (agent ≥ 0.28.0) — job long, journal, action en attente

Mécanisme **générique** : l'agent ne connaît aucun pilote. Un « *kind* » est un script
`/opt/bobi-node-agent/host_drivers/<kind>.py` (source : `node_agent/host_drivers/`, posé par
`install-node.sh`, poussé avec l'agent par « Mettre à jour l'agent », et redéposé par le contrôleur
quand son empreinte diffère). Aujourd'hui quatre kinds : **`nvidia`** (pilote GPU), **`blackmagic`**
(pilote Desktop Video DeckLink + micrologiciel des cartes ; fin de job `11` — arrêt complet — quand
du micrologiciel a été flashé), **`rt_kernel`** (noyau PREEMPT_RT) et **`irq_managed`** (interruptions
gérées des contrôleurs disque), tous deux ci-dessous.

**Contrat d'un kind** (stdlib seule, exécuté en root par l'agent) :

| Appel | Attendu |
|---|---|
| `<kind>.py state` | UN document JSON sur stdout : `kind`, `version`, `status`, `plan:{status,code,params,steps[]}`, `rows:[{key,value}]`, `can_run`, `upload_dir?`, `warnings?:[{code,params}]` (affichés AU-DESSUS du plan quel que soit son statut, clé `settings.hostdrv.<kind>.warn.<code>`). `status`/`code`/`key`/ids d'étape sont des **CODES** que l'interface traduit (`settings.hostdrv.<kind>.*`) — jamais une phrase. |
| `<kind>.py run` | Fait le travail. Journal **lisible, en anglais**, sur stdout/stderr (l'agent le capture). Code de sortie : `0` fini · `10` **redémarrage** requis · `11` **arrêt complet** (hors tension) requis · autre = échec. |

```
GET  /v1/host/drivers                          → { kinds:[{kind, script_sha256}] }
GET  /v1/host/drivers/<kind>/state             → document du script + { ok, script_sha256, job }
POST /v1/host/drivers/<kind>/run               → 200 { job } · 409 job_running · 404 host_driver_missing
GET  /v1/host/drivers/<kind>/job?offset=N      → { job, log, next_offset }   (journal par morceaux de 64 Ko)
POST /v1/host/drivers/<kind>/upload?name=F     corps BINAIRE (Content-Length) → { ok, name, size, sha256 }
POST /v1/host/poweroff                         { confirm:true } → arrêt complet différé de 3 s
```

- `job` = `{status: none|running|done|error, started, ended, elapsed, rc, pending}`. `pending` =
  `""` · `"reboot"` · `"shutdown"` : l'**action en attente**, calculée à chaque lecture.
  **`reboot`** est levée dès que le `boot_id` du noyau change. **`shutdown` ne l'est PAS par un
  simple redémarrage** (le micrologiciel d'une carte ne se recharge qu'à la remise sous tension) :
  seulement si `/v1/host/poweroff` a lui-même été demandé pendant ce boot (marqueur
  `poweroff_from_boot`) **et** que le `boot_id` a changé depuis.
- Le job est lancé détaché (`start_new_session`) derrière un shell qui écrit le code retour dans
  `<state>/<kind>.rc` : **l'état survit à un redémarrage de l'agent** (finalisation paresseuse à la
  lecture ; un job disparu sans code retour est un **échec**, jamais un succès supposé). Un seul
  job à la fois par kind. Fichiers : `/var/lib/bobi-node-agent/host-drivers/<kind>.{json,log,rc}`.
- `upload` : nom `[A-Za-z0-9._+-]` avec extension `.run/.deb/.tar/.gz/.tgz/.zip/.bin/.rpm`, ≤ 2 Go,
  place disque vérifiée **avant** d'écrire, écriture `.part` puis renommage ; dépose dans
  `/var/lib/bobi-node-agent/drivers/<kind>/`. C'est là que les scripts cherchent leurs installeurs
  (téléversement depuis l'interface, ou `vendor/<kind>/` du bundle hors-ligne copié par l'installeur).
- Contrôleur : `app/routes/host_drivers.py` (relais générique, permission `settings.edit`) —
  `/api/nodes/<id>/host-drivers/<kind>/{state,run,job,upload}`, `/api/nodes/<id>/host-poweroff`. Le
  **redémarrage** réutilise la route existante de la préparation MTL (`/api/mtl/reboot?node_id=`,
  `confirm:true`) : jamais automatique. Un agent antérieur à 0.28.0 répond 404 → code `agent_too_old`.
- UI : panneau générique de la page Réglages → nœud (`hostDrv*` dans `templates/settings.html`),
  libellés `settings.hostdrv.*` (commun) et `settings.hostdrv.<kind>.*` (propre au kind).

**Brancher un nouveau kind** (le kind `blackmagic` en est l'exemple, avec sa sortie `11` pour l'arrêt
COMPLET) : (1) écrire `node_agent/host_drivers/<kind>.py` selon le contrat ci-dessus et sortir en
`11` quand une remise sous tension est nécessaire ; (2) ajouter les libellés
`settings.hostdrv.<kind>.{title,run,open,license,upload_hint,row.*,status.*,plan.*,step.*}` dans
`i18n/{fr,en}.json` ; (3) ajouter un bouton `hostDrvToggle(id,'<kind>')` et son conteneur
`hostdrv_<kind>_<id>` à la carte du nœud. Rien à changer dans l'agent, le relais contrôleur ni le
panneau. Un test du type `tests/verif_nvidia_driver.py` (décision pure, sondes rejouées) est attendu.

#### Kind `rt_kernel` (`node_agent/host_drivers/rt_kernel.py`)

Même script pour `install-node.sh` (`provision_rt`) et pour le bouton « Noyau temps réel » de la fiche
du nœud. Depuis le 2026-11-23, c'est le DÉFAUT d'un nouveau nœud : `install-node.sh` part en « auto »
(`resolve_rt_kernel`) — temps réel, sauf carte DeckLink (fournisseur PCI 0xbdbd ou capacité
`decklink` : le pilote Blackmagic 16.4a1 plante sous PREEMPT_RT) et sauf réinstallation (un
`config.json` déjà présent : le noyau ne change pas). `--rt-kernel` / `--no-rt-kernel` l'imposent ;
le profil d'enrôlement (champ `rt_kernel` : `"auto"`, `true`, `false`) les passe.
Pourquoi : sur dell-1 (2026-11-11 → 12, même charge les deux nuits), une console audio sur cœur isolé
a manqué 7 360 blocs sur le noyau normal et 0 sur 217 M sous `linux-image-rt-amd64`. Le sondage MCE
(softirq) et le sondage d'écran DRM (kworker) y deviennent des fils que le fil FIFO de la console
devance.

Étapes : `linux-image-rt-amd64` + `linux-headers-rt-amd64` → pour CE noyau, tout module hors arbre
que le noyau EN COURS utilise : DKMS (`dkms autoinstall -k`), NVIDIA (par DKMS s'il y est inscrit,
sinon compilé depuis `/usr/src/nvidia-<version chargée>` dans `updates/nvidia/`), ice Kahawai 2.6.6
patché MTL (mêmes sources que `app/mtl.py`) — en-têtes pris dans `/lib/modules/<noyau>/source`,
jamais « le premier `*-common` » → `GRUB_DEFAULT=saved` + `grub-set-default` sur l'entrée EXACTE
de ce noyau → sortie `10`. Jamais de redémarrage automatique.
Toute compilation NVIDIA sur un noyau PREEMPT_RT passe `IGNORE_PREEMPT_RT_PRESENCE=1` (ici, et dans
`nvidia.py run` quand le nœud tourne déjà dessus) : non pris en charge par NVIDIA, 20 h sans un Xid
sur une Quadro P5000 (580.105.08).
Décision (`decide`, pure, `tests/verif_rt_kernel_driver.py`) : `ok` · `install` (`rt_not_installed`,
`modules_missing`, `set_default`) · `pending_reboot` · `refused` (`not_debian`, `arch`,
`secure_boot_modules` — les modules compilés sur place ne seraient pas signés —, `no_grub_entry`,
`decklink` — une carte DeckLink est sur le bus : les pilotes Blackmagic 16.4a1 et 16.5a1 plantent sous
PREEMPT_RT dès l'ouverture de la carte, mesuré sur dell-1 le 2026-11-23). Le refus DeckLink ne vise
qu'un CHANGEMENT (un nœud déjà en RT reste `ok`) ; seul `install-node.sh --rt-kernel`, explicite,
passe outre (`run --allow-decklink`).
La cible est le noyau RT le PLUS RÉCENT installé : un noyau RT arrivé par apt apparaît donc ici en
`modules_missing`, sans jamais être démarré avant d'avoir ses modules.
Hors temps réel, `install-node.sh` fixe aussi le noyau de démarrage (`pin_boot_kernel`) : celui de
`--kernel-pkg` s'il est fourni, sinon le noyau courant — plus jamais `GRUB_DEFAULT=0`.

#### Kind `irq_managed` (`node_agent/host_drivers/irq_managed.py`)

Rend DÉPLAÇABLES les interruptions que le noyau GÈRE pour les contrôleurs disque : une file MSI-X par
CPU, affectation non inscriptible, donc l'agent ne peut pas les écarter d'un cœur Dédié
(`isolation.irq_unmovable`). Mesuré sur dell-1 le 2026-11-25 : 25 IRQ/s megasas sur les cœurs Dédiés
d'un player. Même script pour le bouton de la ligne « Interruptions » de la fiche Aptitude (action
`irq_managed` quand `fixable`), le panneau « Interruptions gérées » de la carte du nœud et
`install-node.sh` (`provision_irq_managed`).

| Pilote chargé (et ayant des IRQ dans `/proc/interrupts`) | Paramètre posé |
|---|---|
| `megaraid_sas` (IRQ `megasas*`) | `megaraid_sas.smp_affinity_enable=0` |
| `mpt3sas` (IRQ `mpt3sas*`, `mpt2sas*`) | `mpt3sas.smp_affinity_enable=0` |
| `smartpqi` | `smartpqi.disable_managed_interrupts=1` |
| `nvme` | **rien** : toujours gérées, aucun paramètre ; une file ne sert que les E/S lancées depuis son cœur. Signalé (`others`), jamais modifié. |

Où : GRUB → `GRUB_CMDLINE_LINUX` de `/etc/default/grub` (jamais `_DEFAULT`, qui appartient à la
préparation MTL : `isolcpus`, hugepages…), `update-grub`, puis relecture de CHAQUE entrée de la section
`10_linux` de `grub.cfg` (un `/etc/default/grub.d/*.cfg` qui écraserait la variable est vu là) ;
systemd-boot → `/etc/kernel/cmdline` + `proxmox-boot-tool refresh`. Chargeur choisi par l'OUTIL présent,
même règle que `app/mtl.py`. Copie `<fichier>.bak.irq_managed.<date>` avant toute écriture.
**Pas d'initramfs à refaire** ni de fichier `/etc/modprobe.d` : modprobe (kmod) lit `<module>.<param>=`
dans `/proc/cmdline` au chargement d'un module, initramfs compris (dell-1 : disque système sur megasas,
pilote chargé depuis l'initramfs). Un seul endroit écrit, un seul relu.
Décision (`decide`, pure, `tests/verif_irq_managed_driver.py`) : `ok` (`none`, `nvme_only`, `active` =
paramètre lu dans `/sys/module/<mod>/parameters/`) · `install` (`apply`, `regenerate`) ·
`pending_reboot` (posé, pas encore démarré) · `refused` (`not_honoured` — sur la ligne en cours mais
ignoré —, `no_bootloader`, `param_unreadable`). Sortie `10` ; jamais de redémarrage.
Retour arrière : `python3 /opt/bobi-node-agent/host_drivers/irq_managed.py revert` (retire les paramètres
de la table, régénère, sortie `10` s'ils étaient actifs) puis redémarrage.
`install-node.sh` : appliqué par défaut sur un NOUVEAU nœud, jamais sur une réinstallation
(`resolve_irq_managed`) ; `--irq-managed` / `--no-irq-managed` l'imposent.
Après le redémarrage, l'agent (≥ 0.32.2) écarte ces IRQ des cœurs Dédiés comme les autres, et la ligne
« Interruptions » de la fiche Aptitude repasse à `ok`.

#### Kind `nvidia` (`node_agent/host_drivers/nvidia.py`)

Même script pour `install-node.sh` (`provision_gpu` → `nvidia.py run`) et pour le bouton
« Installer / mettre à jour le pilote » : les deux chemins ne peuvent pas diverger.

| Génération du GPU (détectée **sans pilote** : sysfs + `lspci -nn` → nom de puce ; `compute_cap` de `nvidia-smi` si dispo ; plage d'ID PCI en dernier recours) | Méthode | Paquet / branche |
|---|---|---|
| Turing et plus récent (cc ≥ 7.5 : T4, Quadro RTX 4000, Ampère, Ada, Hopper, Blackwell) | dépôt apt NVIDIA (Debian), **modules noyau OUVERTS**, mises à jour par apt | `nvidia-open` (+ `libcuda1`), branche ≥ 590 du dépôt |
| Maxwell, Pascal, Volta | installeur `.run` NVIDIA, `--dkms --kernel-module-type=proprietary` | branche **580** (`580.105.08`), la dernière qui les gère |
| Turing+ sans accès au dépôt NVIDIA (hors-ligne) | le même `.run`, modules ouverts (`--kernel-module-type=open`) | `580.105.08` |
| Kepler et plus ancien, génération inconnue | **refus** (aucune modification) | — |
| Plusieurs GPU | la génération la plus ancienne décide | — |

Décision (`decide(facts)`, pure, rejouée par les tests sur des sondes réelles) : `no_gpu` ·
`ok` (**rien n'est touché**, quelle que soit l'origine du pilote : paquets Debian, dépôt NVIDIA ou
`.run` — dell-1, Quadro P5000 en 580.105.08, est `ok`) · `pending_reboot` (installé, pas chargé) ·
`toolkit_only` (pilote conforme, toolkit/runtime manquant : seulement cela, sans redémarrage) ·
`install` / `upgrade` · `refused` (Kepler, GPU inconnu, **Secure Boot activé** — le module DKMS ne
serait pas signé —, pas d'apt, pas de source hors-ligne).
**Minimum** : `MIN_DRIVER_MAJOR = 570` (UNE constante, liée au pin `cupy-cuda12x==13.4.1` = CUDA 12.8 de
`plugins/_compute_gpu_runtime/Dockerfile`). Plafond des anciennes générations : une branche ≥ 590 ne
sait plus piloter Maxwell/Pascal/Volta → retour à la 580.
Étapes (rapportées une à une dans le journal) : composants apt `contrib`/`non-free`/`non-free-firmware`
(lignes actives seulement : la ligne `#deb cdrom:…` commentée ne compte pas) → index apt →
prérequis (`dkms`, `build-essential`, `curl`, `gnupg`, en-têtes du noyau EN COURS, existence testée par
`apt-cache show` + `grep "^Package: <nom>$"`) → purge propre de l'ancien pilote (jamais le container
toolkit) → blacklist nouveau → dépôt/installeur → vérification du module construit
(`modinfo nvidia`) → toolkit + `nvidia-ctk runtime configure` (rechargement de dockerd, pas de
redémarrage : il interromprait les conteneurs) → `update-initramfs`. Sortie `10` : redémarrage requis ;
ensuite « Détecter GPU » valide (CUDA userspace compris).
Hors-ligne : `vendor/nvidia/NVIDIA-Linux-x86_64-*.run` (bundle `tools/build_dist.py --nvidia-driver`)
ou téléversement depuis l'interface. Licence : cf. INSTALL.md §8.3.

### 4.4 Spécification de conteneur (corps de `POST /v1/containers`)
Doit exprimer **fidèlement** les deux `docker run` actuels :
```json
{
  "name": "bobi-cmp-2003",
  "image": "bobi-media:0.1",
  "network": "host" | "<macvlan-name>",
  "privileged": false,
  "autoremove": false,            // MTL: true (--rm) ; compute: false
  "restart_policy": "unless-stopped" | "no",
  "mounts": [
    { "host": "/dev/shm", "container": "/dev/shm" },
    { "host": "/dev/hugepages", "container": "/dev/hugepages" },   // io2110
    { "host": "/srv/mxl-media/<proj>", "container": "/mnt/media" }, // media
    { "host": "/srv/bobi-ext/views/p12", "container": "/mnt/ext", "options": "ro,rslave" } // partages réseau
  ],
  "env": { "...": "..." },        // MTL e_args
  "resources": { "cpus": 4, "memory_mb": 1024, "cpuset": "2,3", "cpu_shares": 128 },
  "gpus": "device=0",             // optionnel (chantier multiview-GPU) ; ex. "all", "device=0,1"
  "entrypoint": "mxl-fabrics-demo",            // optionnel (chantier RDMA) : override --entrypoint
  "command": ["-d", "/dev/shm/mxl", "..."],    // optionnel : argv passé après l'entrypoint
  "devices": ["/dev/infiniband"],              // optionnel : --device par entrée
  "cap_add": ["IPC_LOCK"],                      // optionnel : --cap-add par entrée
  "ulimits": { "memlock": -1 },                // optionnel : --ulimit memlock=-1 (-1 = unlimited)
  "log": { "driver": "journald", "opts": { "tag": "{{.Name}}" } }   // optionnel : pilote de log
}
```
- **RDMA (chantier RDMA, `services/rdma`)** : **implémenté côté agent en 0.10.0** (`_docker_run_argv`).
  Le conteneur de réplication `mxl-fabrics-demo` exige
  `entrypoint`+`command` (override de l'agent.py de l'image runtime), `network:"host"` (RoCE adresse
  le device verbs, pas le macvlan), `devices:["/dev/infiniband"]`, `cap_add:["IPC_LOCK"]` et
  `ulimits:{memlock:-1}` (enregistrement mémoire RDMA épinglée). Un agent qui ignore ces champs ne
  pourra pas établir de lien RDMA (le conteneur n'aura pas accès au device verbs).
- **Options de bind (`mounts[].options`, agent ≥ 0.22.0)** : liste blanche `ro`, `rw`, `rslave`,
  `slave`, `rshared`, `shared`, `rprivate`, `private` → `-v hôte:conteneur:<options>`. Une option
  hors liste fait REFUSER la spec AVANT le `docker rm` (le conteneur en place n'est pas perdu).
  Sert aux partages réseau du service `storage` : `ro,rslave` fait apparaître dans un conteneur
  déjà démarré un dossier accordé après lui. Un agent antérieur ignore le champ → bind rw sans
  propagation : le conteneur ne voit que ce qui était monté à son démarrage (une alerte le dit).
- **GPU** : si `gpus` (string non vide) est fourni → `--gpus "<valeur>"`. Absent → inchangé. Nécessite
  `nvidia-container-toolkit` + runtime nvidia sur l'hôte (n'émettre que pour un nœud GPU, ex. dl360-2).
  **Depuis 0.32.6**, les périphériques NVIDIA suivent aussi en `--device` (`nvidiactl`, `nvidia-uvm*`,
  `nvidia-modeset` et `/dev/nvidia<mineur>` de chaque carte choisie ; un sélecteur par UUID n'a que les
  premiers). Par `--gpus` seul, le hook NVIDIA les ouvrait sans que systemd le sache : la liste
  `DeviceAllow` du scope ne les portait pas, et le moindre `daemon-reload` ou `set-property` les retirait.
  Mesuré sur dell-1 (2026-11-12) : 7 conteneurs GPU sur 7 en « Failed to initialize NVML: Unknown Error ».
  **Implémenté côté agent en 0.9.0.** Un agent plus ancien qui IGNORE ce champ ne casse rien : le
  conteneur démarre sans GPU, cupy est absent et le script de plugin retombe sur numpy (repli silencieux).
- **Journal (`log`, agent ≥ 0.17.0)** : `{driver, opts}` → `--log-driver <driver> --log-opt k=v …`.
  Le contrôleur envoie `journald` (+ `tag={{.Name}}`) pour que le journal du conteneur vive dans
  systemd-journald de l'**hôte** : il survit à la destruction du conteneur (`--rm`, redéploiement)
  et au reboot du nœud, et reste interrogeable par `journalctl CONTAINER_NAME=<nom>` (cf.
  `app/journal.py`). Un agent ANTÉRIEUR ignore la clé → pilote par défaut du daemon (`json-file`,
  NON durable) : dégradé, pas cassé, et la route `/api/containers/<vmid>/logs` l'annonce
  (`source: "docker"`). Le pilote est figé à la CRÉATION : il ne s'applique qu'aux conteneurs recréés.
- **mTLS par-conteneur (`tls` = `{cert, key, ca}` PEM, non montré ci-dessus)** : l'agent matérialise
  le trio dans `CONTAINER_TLS_ROOT = /run/bobi-tls/<nom>/` et le bind-monte `:/etc/bobi-tls:ro` →
  l'agent PAR-CONTENEUR sert `:8081` en mTLS. **`/run` est un tmpfs, et c'est ASSUMÉ** : la clé
  privée d'un conteneur ne doit pas se retrouver sur disque (elle porte EKU `clientAuth`, cf. §8).
  **Conséquence à connaître — elle a causé une panne de prod** : au reboot du nœud, `/run` est vidé
  *avant* que Docker relève les conteneurs `--restart unless-stopped` ; la source du bind-mount
  n'existant plus, Docker la **recrée VIDE**, l'agent du conteneur ne trouve aucun cert et sert en
  **HTTP clair** — alors que le contrôleur parle mTLS : conteneur vivant, injoignable, sans alerte.
  Le moteur 2110 y échappe (`--rm` → recréé, donc re-provisionné). La réparation est côté
  contrôleur : `app/node_recovery.py` sonde chaque conteneur compute après un reboot (verdict
  `ok` / `clair` / `injoignable`, cf. `deploy.diagnostiquer_schema_agent`) et **re-provisionne** ceux
  dont l'agent répond en clair, en effaçant leur `runtime_spec_sig` puis en redéployant (seul chemin
  qui re-matérialise le trio). Aucun repli HTTP silencieux côté contrôleur.
- **Mapping compute** : `--network <macvlan> --restart unless-stopped [--cpus|--cpuset-cpus|--memory|--cpu-shares] [--gpus <val>] -v shm:/dev/shm [-v media:/mnt/media] <image>`.
- **Mapping io2110** : `--rm --network host --privileged -v shm:/dev/shm -v /dev/hugepages:/dev/hugepages <env> <image>`.
- L'agent lit l'**IP macvlan attribuée** (IPAM Docker) et la renvoie dans `status` (remplace
  `docker_compute._read_container_ip`).

### 4.7 Disques locaux (`/v1/host/disks`, agent ≥ 0.29.0)

Gestion des disques du nœud depuis l'interface (Réglages → Médias → Stockage), sans ligne de commande.
Non gaté par capacité. **L'agent est la seule autorité** : le contrôleur relaie, et tout est
re-vérifié ICI à l'exécution depuis un `lsblk` frais. Un plan est un aperçu, jamais un jeton :
`execute` le recalcule. Aucune commande ne passe par un shell ; `device` doit être un disque entier
de l'inventaire (toute autre chaîne → `disk_not_found`). Code : section `_dsk_*` de `agent.py`.

| Route | Rôle |
|---|---|
| `GET /v1/host/disks` | Inventaire : `{ok, disks[], media_mount, archive_mount, tools{}}`. Par disque : `path`, `by_id`, `size`, `model`, `serial`, `transport`, `rotational`, `removable`, `read_only`, `partitions[]` (`path`, `size`, `fstype`, `uuid`, `label`, `mountpoints`, `role`, `fstab_target`, `usage`), `mountpoints`, `system`, `in_use`, `held`, et pour un rotatif `power_state` (`hdparm -C`, ne réveille pas) + `spindown_value` (valeur `-S` persistée). |
| `POST /v1/host/disks/plan` | Ce qui se passerait : `{ok, action, refusals[], warnings[], steps[], disk, requires_confirmation, target, label, destroys[]…}`. N'exécute rien. |
| `POST /v1/host/disks/execute` | Exécute. Même corps que `plan` + `confirm_serial` (série SAISIE par l'opérateur) et `confirm_size` (octets). Réponse : `{ok, steps_done[], changed, reboot_required, warnings[], restart_containers[], disk}` ; refus : `{ok:false, error:"refused", refusals[], disk}` (`disk` porte la série RÉELLE, que le journal cite — jamais la série saisie) ; échec : `{ok:false, error:<code>, detail}`. |

Corps : `action` (`format` · `mount` · `unmount` · `spindown`), `device` (`/dev/sdb`), `partition`
(mount/unmount, requis si plusieurs systèmes de fichiers), `role` (`media` · `archive` · `data`),
`mountpoint` (`archive`/`data` ; sous `/srv`, `/mnt`, `/media`, `/data`), `label` (≤ 16, `[A-Za-z0-9_-]`),
`minutes` (spindown), `allow_non_empty`, `ack_media_containers`, et la confirmation (cf. plus bas).

**Gardes (toutes rejouées à l'exécution)** — codes de refus, jamais des phrases :
`system_disk` (le disque porte `/`, `/boot`, `/boot/efi`, `/usr`, `/var`, `/etc` ou un swap ACTIF,
y compris sous LVM/md/crypt : on parcourt tous les descendants) ; `in_use` (une partition montée) ;
`held` (membre LVM/RAID/LUKS/ZFS : pas de formatage d'un clic) ; `serial_missing` (format : le DISQUE n'expose aucune série, il n'y a donc rien à faire saisir — une série non saisie donne `serial_mismatch`) ; `serial_mismatch` ;
`size_mismatch` ; `confirm_required` ; `read_only` ; `bad_mountpoint` ; `mount_busy` (cible déjà tenue par un autre volume,
ou volume déjà monté ailleurs : jamais de remplacement discret) ; `target_not_empty` (le montage
masquerait le contenu : accord explicite requis) ; `fstab_conflict` (ligne de l'exploitant déjà sur la
cible) ; `media_containers_running` (cf. ci-dessous) ; `not_rotational`, `bad_minutes`, `tool_missing`,
`nothing_to_do`. **Confirmation** : `format` exige `confirm_serial` (série SAISIE, comparaison exacte) + `confirm_size` ;
`mount` et `unmount` exigent `confirm: true` (booléen strict, sans série) ; `spindown` rien (réversible).
Le plan l'annonce dans `confirmation` (`serial` · `confirm` · `null`).

**Formatage** : `sfdisk` (GPT, une partition alignée 1 MiB) → `mkfs.ext4 -F -m 0 -L <label>` → ligne
fstab → montage. **Montage persistant** : `/etc/fstab` par UUID, options
`defaults,nofail,noatime,x-systemd.device-timeout=10s 0 2` (un disque absent ne bloque jamais le boot),
précédée d'un commentaire `# bobi-storage role=<rôle>` qui marque NOS lignes (seules celles-là sont
retirées ou remplacées). Écriture atomique, sauvegardes `/etc/fstab.bobi-orig` (le fstab d'avant notre PREMIÈRE écriture, jamais réécrit, agent ≥ 0.29.2) et `/etc/fstab.bobi-bak` (celui d'avant la dernière), `mkdir` de la cible,
`mount <cible>` puis vérification par `findmnt`. Idempotent : rejouer ne change pas le fichier (le plan rend `already_mounted: true`, l'exécution `changed: false` et l'étape `already_mounted`).
Le démontage retire la ligne ; si `umount` échoue (occupé), la ligne est conservée.
⚠ Pas de `systemctl daemon-reload` (il révoque le GPU des conteneurs en cours).

**Rôles** : `media` → toujours `media_mount` de la config de l'agent (défaut `/srv/mxl-media`) ;
`archive` → `/srv/archive` ou le chemin choisi. **Conteneurs média** : un bind-mount garde l'ancien
dossier. Si des conteneurs en cours montent le volume média, le plan l'annonce
(`media_containers`) et l'exécution est REFUSÉE tant que `ack_media_containers` n'est pas posé ; la
réponse rend `restart_containers[]` (à recréer pour voir le nouveau volume).

**Mise en veille (disques rotatifs)** — exige `hdparm`, qu'`install-node.sh` n'installe qu'avec la capacité `media` (sinon refus `tool_missing`, rien d'écrit) : `hdparm -S <valeur>` appliqué tout de suite, persisté dans
`/etc/hdparm.conf` par chemin `by-id` (bloc `# bobi-storage begin/end`). `minutes` : 0 (jamais) ;
1–20 (×5 s ⇒ `-S` = minutes×12) ; au-delà, multiples de 30 jusqu'à 330 (`-S` = 240 + minutes/30).

**Redémarrage** : jamais automatique. Si le noyau ne relit pas la table de partitions
(`reboot_required: true`, erreur `partition_not_visible`), le contrôleur affiche « redémarrage
nécessaire » et l'opérateur le déclenche par un bouton explicite.

Test : `tests/verif_disques_noeud.py` (faux système, aucun effet de bord).

## 5. Charge utile `/v1/capabilities` (→ table `nodes`)
```json
{
  "capabilities": ["io2110", "compute", "media"],
  "host": "node-a.lan",
  "mxl_mount": "/dev/shm",
  "networks": [ { "name": "bobimacvlan", "driver": "macvlan", "subnet": "x.x.x.x/24" } ],
  "nics": [ { "name": "eno1", "physical": true, "mac": "…", "up": true, "driver": "ice", "speed_mbps": 25000, "addrs": ["x.x.x.x/24"] } ],
  "images": [ { "tag": "bobi-mtl:0.22.15", "present": true }, { "tag": "bobi-compute:0.2", "present": true } ],
  "nic": { "iface": "ens1f0np0", "model": "E810", "lcores": "2-9" },   // si io2110
  "lcores": "2-9",
  "gpus": [ { "index": 0, "name": "Tesla T4", "mem_mb": 15360 } ],     // [] si pas de GPU (nvidia-smi)
  "agent_version": "x.y.z"
}
```

## 6. Charge utile `/v1/health` (heartbeat / dashboard)
```json
{
  "ok": true, "agent_version": "0.12.0", "uptime_s": 1234,
  "docker": { "ok": true, "version": "27.x" },
  "resources": { "cpu_pct": 14.0, "mem_used_mb": 8192, "mem_total_mb": 65536 },
  "machine": {                                                  // inventaire (ajout 0.30.2)
    "vendor": "HP", "product": "HP Z8 G4 Workstation", "cpu_model": "Intel(R) Xeon(R) Gold 6230R CPU @ 2.10GHz",
    "cores": 26, "threads": 52, "sockets": 1, "gpus": ["Quadro RTX 4000"],
    "cards": [ { "pci": "0000:3b:00", "kind": "nic2110", "vendor": "0x8086", "device": "0x159b",
                 "subsystem": "0x0003", "driver": "ice", "ports": ["ens1f0np0", "ens1f1np1"] } ],  // 0.32.10
    "decklink": [ { "model": "DeckLink Duo 2", "id": "A1B2C3D4" } ]                            // 0.32.10
  },
  "sensors": {                                                  // hwmon (ajout 0.12.0)
    "temps": [ { "chip": "coretemp", "label": "Package id 0", "c": 52.0 } ],
    "fans":  [ { "label": "fan1", "rpm": 4200 } ],
    "power_w": 118.3
  },
  "membw": { "gbps": 6.1, "ts": 1751700000.0, "sample_mb": 128 },  // canary RAM (ajout 0.14.0)
  "hugepages": { "total": 2048, "free": 1900 },                 // io2110
  "nic": { "iface": "ens1f0np0", "link": true, "queues": { "max": 48, "current": 4 } }, // io2110
  "ptp": { "running": true, "locked": true, "gm_id": "00:09:0D:FF:FE:01:14:D9", "offset_ns": 42 }, // io2110
  "containers": [ { "name": "bobi-cmp-2003", "status": "running" } ],
  "watchdog": {                                                 // chien de garde (ajout 0.20.0)
    "enabled": true, "recreate_enabled": false,
    "controller_silent": false, "grace_s": 60,
    "containers": { "bobi-cmp-2003": { "tries": 1, "note": "relancé (tentative 1)" } },
    "events": [ { "ts": 1786000000.0, "msg": "bobi-cmp-2003 : script relancé…" } ]
  }
}
```
- **`machine`** (ajout **0.30.2**) : ce que la fiche de nœud affiche sous « Machine ». `vendor` /
  `product` viennent du DMI (`/sys/class/dmi/id`), `null` quand le micrologiciel n'y met qu'un
  bouche-trou (« To be filled by O.E.M. »). `cores` / `sockets` viennent de `/proc/cpuinfo` et
  valent `null` sans topologie (machine virtuelle) — jamais déduits des fils. `gpus` : noms
  `nvidia-smi`, `[]` sans pilote. Relu toutes les 5 min (pas à chaque relevé). Aussi dans
  `/v1/capabilities`. ⚠ `nodes.cpu_model` n'est PAS rempli d'ici : c'est la clé de
  qualification CPU (`app/cpu_qualify.py`), posée par la qualification seule.
  **`memory_qos`** (ajout **0.32.4**, en lecture seule — rien n'est monté ni réservé) : ce que le
  processeur offre pour protéger la mémoire d'un cœur dédié. `cache_alloc` (CAT : réserver des parts du
  L3, Xeon E5 v4 et +), `bw_limit` (MBA : plafonner la bande passante d'un groupe de cœurs, Xeon
  Scalable et +), `monitor` (CMT/MBM), `kernel` (resctrl compilé), `mounted`, `l3_kb` / `l3_ways` /
  `l3_domains` ; si resctrl est monté, ce que le noyau accorde : `groups`, `min_ways`,
  `io_shared_mask` (parts partagées avec les E/S des cartes), `bw_step_pct`, `bw_min_pct`. Mesuré le
  2026-11-09 : dell-1 CAT 20 parts sans MBA ; dl360-1 et Z8 CAT 11 parts + MBA ; r620 rien.
  **`cards`** (ajout **0.32.10**) : les cartes de SIGNAL du bus PCI, lues dans sysfs (jamais `lspci`,
  absent d'un nœud minimal) — `kind` `sdi` (Blackmagic `0xbdbd`, AJA `0xf1d0`), `nic2110` (Intel E810)
  ou `rdma` (ConnectX `0x15b3`). Une entrée par carte PHYSIQUE : les fonctions d'une carte à deux ports
  n'en font qu'une, `ports` liste leurs interfaces. L'agent ne donne que les identifiants ; le contrôleur
  les nomme (`app/signal_cards.py`). **`decklink`** : les modèles listés par `DesktopVideoUpdateTool
  --list`, présent seulement si une carte Blackmagic est sur le bus ; `null` = outil absent (pilote non
  installé), donc « modèle inconnu », jamais « aucune carte ».
- **`housekeeping`** (ajout **0.31.0**) : `{cpus, applied, error}` — la frontière demandée, celle
  effectivement posée (∩ processeurs en ligne) et la raison d'un refus (§4.3 bis). Absent = agent
  antérieur : le contrôleur ne lui pousse rien.
- **`isolation`** (ajout **0.32.0**) : `{wanted, state, error, freed?, irq_moved?, irq_unmovable, mce_off, mce}` — la carte demandée ; par
  conteneur `status` (`isolated` | `root` | `invalid` | `cpuset_mismatch` | `not_running`), `cpus`,
  `partition` (le texte du noyau), `blockers`, `retry_in_s` (0.32.7 : partition refusée, rendue à `member`) ; `freed` = les dernières listes de voisins allégées
  (§4.3 bis) ; `irq_moved` = les dernières IRQ déplacées ou rendues, `irq_unmovable` = les IRQ gérées
  par le noyau qui restent sur un CPU partitionné (0.32.2) ; `mce_off` = le choix reçu, `mce` =
  `{status: on | off | off_by_host | error | absent, check_interval, saved?}` (0.32.3). Absent = agent antérieur : le contrôleur ne lui pousse rien.
- **`watchdog`** (ajout **0.20.0**) : ce que le chien de garde (§4.5) a vu et fait. `events` est
  borné à 50 lignes. C'est le canal par lequel le contrôleur découvre **à son retour** ce qui a été
  décidé en son absence — une action muette serait pire que pas d'action.
- **`membw`** (ajout **0.14.0**) : bande passante mémoire mesurée par un canary memcpy
  mono-thread embarqué dans l'agent (thread de fond, défaut toutes les 60 s sur 128 Mo ;
  config `membw_interval_s` — ≤ 0 désactive — et `membw_sample_mb`). Débit BRUT en Go/s :
  la référence par nœud, le ratio et les alertes restent côté contrôleur (`app/membw.py`).
  Champ absent si le canary est désactivé ou n'a pas encore tourné ; pour un agent < 0.14.0
  le contrôleur retombe sur son canary one-shot via `/v1/host/exec`.
- **`sensors`** (ajout **0.12.0**) : santé matérielle lue dans `/sys/class/hwmon` (sans
  dépendance, lm-sensors non requis) — températures (°C), ventilateurs (RPM), puissance
  instantanée (W, somme des `power*_input`). Best-effort : `{}` si rien d'exploitable ; sur
  certains serveurs (ex. HPE) ventilateurs/conso passent par l'IPMI/BMC et n'apparaissent pas
  en hwmon → seules les températures coretemp/k10temp sont remontées.

## 7. Intégration contrôleur & migration
- `app/node_driver.py` : pour un nœud à agent → **client HTTP** (`agent_url`+token) ; pour un nœud
  `docker` sans agent → chemin `ssh_run` legacy. **Coexistence, pas de big-bang.** Il n'y a plus de
  chemin Proxmox (backend retiré).
- `docker_compute`/`docker_driver`/`ptp` : leurs appels `ssh_run` deviennent des appels au client
  agent quand le nœud a un `agent_url`.
- **Enregistrement** : l'opérateur saisit `host`+`port`+`token` (Réglages → Déploiement → Ajouter un nœud)
  → le contrôleur appelle `/v1/capabilities` → upsert de la ligne `nodes` (capacités, images,
  réseaux, NIC). Heartbeat `/v1/health` périodique → `last_seen`/`status` (a remplacé le sondage
  Proxmox/SSH dans `surveillance()`). Le nœud peut aussi **s'annoncer** lui-même
  (`POST /api/nodes/enroll`, authentifié par un jeton d'enrôlement à usage unique) : c'est le
  chemin des nœuds installés par PXE, USB ou l'installeur unifié.

### 7b. Retrait — `node_agent/uninstall-node.sh` et `uninstall-controller.sh`
Pendant de l'installeur : ce que l'install (et l'orchestrateur via l'agent) a posé sur l'hôte, ce
script l'enlève. **Autonome** — ni contrôleur, ni agent, ni archive requis : il tourne encore sur un
nœud dont le contrôleur a disparu.

| | |
|---|---|
| `--dry-run` | inventaire seul de ce qui est RÉELLEMENT présent, ne touche à rien |
| (défaut) | conteneurs, unités systemd (`bobi-*`, `mxl-*`, `rdma-netns-exclusive`, VLAN), agent + config + mTLS, `/etc/bobi`, réglages hôte (journald, sysctl, tmpfiles, modules-load, chrony, ptp4l), réseau containers, domaine MXL, cmdline noyau, restitution des ports `vfio-pci` au noyau |
| `--purge-images` | + les images Docker `bobi-*` |
| `--purge-media` | + le CONTENU de la racine média (données, irréversible) |
| `--purge-packages` | + docker, pilote NVIDIA, container-toolkit, linuxptp, chrony |

Trois choix de conception qui expliquent le reste :
- **Confirmation obligatoire** : `RETIRER` à taper en interactif, `--yes` sinon. En non-interactif
  sans `--yes`, le script REFUSE — il est appelable à distance, le défaut doit être « ne rien faire ».
- **L'agent est retiré en DERNIER et dans un processus détaché** : le script peut avoir été lancé
  PAR l'agent (`/v1/host/exec`) ; s'arrêter soi-même en cours de route laisserait le retrait à
  moitié fait.
- **Ce qu'il ne sait pas, il le dit** : la clé SSH du contrôleur n'est identifiable avec certitude
  que si on la fournit (`--controller-key`) — son commentaire dépend de l'époque où elle a été
  générée. Sans elle et sans commentaire reconnu, le résumé final SIGNALE les clés restantes plutôt
  que d'effacer au hasard une ligne de `authorized_keys` (qui couperait l'accès d'un tiers) ou de
  laisser croire à un retrait complet alors qu'un accès root du contrôleur survit.

Ce script ne fait QUE l'hôte : **retirer le nœud dans Réglages → Nœuds** reste
nécessaire côté contrôleur (c'est ce geste qui défait les liens RDMA et libère les emplacements).

**`uninstall-controller.sh`** est son pendant pour l'orchestrateur (`/opt/bobistudio`, service
`bobistudio`, VIP keepalived si la conf porte notre marqueur, partages montés sous `/mnt/ext`
démontés sans jamais toucher au distant, `/opt/bobi-node-src`). Il ajoute une règle que le nœud
n'a pas : **on ne détruit pas la base sans en laisser une copie** — par défaut il écrit une archive
`/root/bobistudio-retrait-<horodatage>.tar.gz` (base + WAL, `config_local.py`, sauvegardes, CA du
plan de contrôle, téléversements) AVANT d'effacer, et un échec d'archivage interrompt tout ;
`--purge-data` pour s'en passer sciemment. Sur une machine « tout-en-un » il enchaîne lui-même
`uninstall-node.sh` (avant d'effacer `/opt/bobistudio`, d'où ce dernier vient). Deux détails qui
ont leur importance : il **se recopie hors de `$APP_DIR` et se relance** (bash lit son script au
fil de l'exécution — s'effacer soi-même en route ferait dérailler la fin), et il **ne supprime
`/root/.ssh/id_ed25519` que s'il peut l'attribuer à Bobi.Studio** (commentaire `bobistudio-controller`)
ou sur `--purge-key` ; sinon il le SIGNALE, cette clé ouvrant encore un accès root aux nœuds.

Les deux sont accessibles sans ligne de commande : menu de l'installeur → **Désinstaller**
(cf. INSTALL.md §2.1).

## 8. Sécurité
- Token par-nœud (≥ 24 octets urlsafe), en-tête `X-MXL-Node-Token`. Stockage : `nodes.agent_token`
  (ou settings chiffrés). **Supprime le besoin de root-SSH du contrôleur vers chaque nœud** (item
  D de l'audit fiabilité).
- L'agent tourne en **root** sur le nœud (docker, hugepages, xdp, ptp) ; surface réduite à l'API.
- TLS : l'agent sert en **mTLS dès que son matériel (clé, certificat, CA) est présent**, et **se
  replie en HTTP clair** (le token reste requis) s'il est absent ou si l'activation échoue — un
  push de certificat raté ne doit pas rendre le nœud injoignable. La migration à chaud est pilotée
  par le contrôleur sur le canal HTTP+token : `POST /v1/tls/init` (l'agent génère clé et CSR et
  renvoie le CSR) puis `POST /v1/tls/install` `{cert, ca_cert}` (écrit le matériel, redémarre
  l'agent en HTTPS/mTLS). Recommandé partout, indispensable hors segment de confiance.
- **Identité du client mTLS sur `:9100` (agent ≥ 0.23.0)** : la même CA signe contrôleurs, nœuds
  et conteneurs ; la chaîne seule laissait donc un conteneur compromis — code de plugin tiers, clé
  posée dans le conteneur — passer la poignée de main de TOUS les agents-nœuds, avec le seul jeton
  par-nœud pour l'arrêter. L'agent vérifie désormais le **rôle** : URI SAN `bobi://controller/…`
  acceptée ; URI `bobi://node/` ou `bobi://container/` refusée en **403**, quel que soit le CN ;
  `CN=bobi-controller` sans aucune URI `bobi://` acceptée comme contrôleur d'avant le marqueur
  (transition — le contrôleur pose son marqueur à son démarrage). Ce repli est sûr parce que le
  contrôleur **refuse de signer un CSR demandant `CN=bobi-controller`** (`app/ca.py:sign_csr`) : un
  nœud ne peut plus l'obtenir, ce qui protège aussi le contrôle par CN de `:8081` ci-dessous.
  `/v1/ping` reste ouvert. Échappatoire : `"verify_controller_identity": false` dans
  `config.json` (chaîne seule, comportement historique).
- **Identité du client mTLS sur `:8081` (agent par-conteneur)** : les certs de conteneur sont émis
  avec EKU `serverAuth` **+ `clientAuth`** (`app/ca.py`) — vérifier seulement « signé par la CA »
  laisserait la clé privée d'UN conteneur piloter TOUS les agents de la flotte. `script_templates/
  agent.py` vérifie donc l'**identité du pair** : `CN=bobi-controller` (celui du cert contrôleur) ou
  l'URI SAN `bobi://controller` ; les certs de conteneur (`CN=mxl<vmid>`) sont refusés en **403**.
  **TROISIÈME IDENTITÉ (images compute ≥ 0.26.0 / média ≥ 0.15.0 / webrtc ≥ 0.3.0)** : l'agent-NŒUD
  (URI SAN `bobi://node/<id>`) est accepté, mais **restreint à `GET /status` et `POST /start`**
  (liste `NODE_ALLOWED`) — c'est le strict nécessaire à son chien de garde (§4.5). `/deploy`,
  `/stop` et `/nmos/subscribe` restent réservés au contrôleur, et les certs de conteneur
  (`bobi://container/<vmid>`) restent refusés : la barrière anti-mouvement-latéral est intacte.
  L'URI SAN est **fixée par le contrôleur** (`app/ca.py:_san_list`), jamais recopiée d'un CSR — un
  CN qui imiterait `bobi://node/1` ne passe pas. Échappatoire supplémentaire :
  `MXL_TLS_ALLOW_NODE=0` referme cette porte sans rien désarmer d'autre.
  **EXEMPTION LOOPBACK (images compute ≥ 0.27.0 / média ≥ 0.16.0 / webrtc ≥ 0.4.0)** : une connexion
  venant de `127.0.0.1`/`::1` est acceptée sur ces deux mêmes endpoints **sans vérification
  d'identité client**. C'est le chemin réel du chien de garde (§4.5) : en macvlan, l'agent-nœud ne
  peut pas nous joindre par le réseau, il entre dans notre espace réseau (`nsenter -n`, `docker exec`
  avant 0.31.0) et n'a sur place que NOTRE cert de
  conteneur — celui que `_peer_role` refuse, à raison, quand il vient du réseau. Sûr parce que
  atteindre notre loopback exige d'exécuter du code DANS ce conteneur, donc d'être root sur l'hôte,
  qui peut déjà tout nous faire : l'exemption n'accorde aucun pouvoir nouveau. Un paquet venu du
  réseau avec une source 127.0.0.1 n'arrive pas là (sources martiennes jetées par le noyau).
  Échappatoire : `MXL_TLS_ALLOW_LOOPBACK=0`.
  Échappatoires (env, injectées par `docker_compute` depuis les réglages `agent_tls_client_cn` /
  `agent_tls_verify_client_cn`) : `MXL_TLS_CLIENT_CN=<cn>` pour un CN différent,
  `MXL_TLS_VERIFY_CLIENT_CN=0` pour revenir au comportement historique. Le token
  `X-MXL-Agent-Token` reste le second facteur, indépendant. **Ce contrôle est baké dans les images
  runtime** : effectif seulement après rebuild + redéploiement.
- **Token de l'agent par-conteneur `X-MXL-Agent-Token`** (à ne PAS confondre avec le token
  par-**nœud** ci-dessus, `:9100`/`X-MXL-Node-Token`/`nodes.agent_token`) : valeur **aléatoire par
  conteneur**, stockée en `containers.agent_token`, **injectée en `MXL_AGENT_TOKEN` au `docker run`**
  par `docker_compute` (chemin agent-nœud *et* chemin ssh legacy) et `docker_driver`. Sans cette
  injection l'agent (`script_templates/agent.py`) n'exige **rien** : le contrôle existait des deux
  côtés du code sans être appliqué nulle part (corrigé 2026-07). Aucun rebuild d'image n'est
  nécessaire (la variable est déjà lue). Repli : un conteneur sans token stocké (créé avant la
  migration) est joint avec le token **dérivé** historique `HMAC(flask_secret_key, "agent:<vmid>")`
  — donc `flask_secret_key` n'est rotable que lorsque toute la flotte est passée au token stocké
  (traçabilité : champ `agent_auth` de `/api/containers`, agrégat `database.db_agent_token_etat()`).
  **Échappatoire** : réglage `agent_token_inject=0` → plus aucune injection au run (agent ouvert,
  comportement historique) dès le redéploiement du conteneur concerné.

## 9b. Topologies de déploiement (co-location autorisée)

La séparation control-plane / node-plane est **logique** (deux rôles, deux contrats), **pas**
une obligation de deux machines. Les rôles se **co-localisent ou se séparent** librement :

- **Tout-en-un (1 box)** : contrôleur (Flask `:5000`) **+** `bobi-node-agent` (`:9100`) **+**
  capacités (`io2110`/`compute`/…) sur la même machine. Le contrôleur pilote l'agent **local via
  loopback** (`agent_url = http://127.0.0.1:9100`) — **exactement le même chemin** que pour un
  nœud distant, sans cas particulier. C'est le mode « collapse 1 box » prévu par la vision cluster.
- **Contrôleur dédié + N nœuds** : le contrôleur n'a aucune capacité ; les nœuds n'ont pas de rôle
  contrôle. Topologie de production.
- **Paire HA** : 2 contrôleurs (actif + warm-standby, VIP) sur des box distinctes des nœuds
  broadcast critiques.

Le fait que les rôles soient découplés est précisément **ce qui rend ces trois topologies
possibles** sans changer le code : rien n'oblige le contrôleur à être ailleurs que sur une
machine qui est aussi un nœud, ni à y être seul.

**Points de vigilance en co-location** (choix de déploiement, pas blocage) :
- *Isolation ressources* : le temps réel broadcast (cœurs épinglés, hugepages) ne doit pas être
  affamé par le contrôleur → pour un site critique, on **sépare** ; pour un labo/petit site, on
  **collapse**.
- *HA* : si le contrôleur partage la box d'un nœud et que la box tombe, on perd les deux → la
  standby vit **ailleurs**.

## 9. Décisions & questions ouvertes
**Décidé :**
- **Packaging agent = Python + systemd sur l'hôte** (venv + unit `bobi-node-agent.service`,
  `Restart=on-failure`). Réutilise les helpers existants ; accès direct docker/hugepages/xdp/
  ptp/ethtool. Même modèle que l'agent par-conteneur (`script_templates/agent.py`).
- Multi-conteneurs io2110 : **1 MTL/nœud** (`--network host`) pour v1.
- Versionnement d'API : **`/v1` figé** ; compat via champ `agent_version`.

**Tranché (anciennement ouvert) :**
- Enregistrement : **pull** (le contrôleur sonde `/capabilities`) **et push** (le nœud s'annonce par
  `POST /api/nodes/enroll`, cf. §7).
