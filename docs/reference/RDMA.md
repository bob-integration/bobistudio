# Réplication RDMA : règles de transport

Service `services/rdma` : un flux MXL d'un nœud est recopié dans le domaine MXL d'un autre nœud par
`libmxl-fabrics` (RoCEv2). Ce document dit ce qui fait foi sur le TRANSPORT. Le cycle de vie des
liens est décrit dans le code du service.

## 1. RDMA et ST 2110 sur des cartes séparées

**Règle : une interface de rôle `rdma` ne partage pas sa carte avec une interface `media2110`.**
Si c'est inévitable, la qualité de service du switch est OBLIGATOIRE : PFC, ECN, DSCP, ETS, DCBX
et CNP.

Pourquoi : au Media Technology Summit (11/2026, ConnectX-5 100G, Nexus 9000, RoCEv2), 20 % de
trafic 2110 en fond font sauter les grains MXL dès 7 flux vidéo au lieu de 9. Le 2110 est
continu et ne se retient pas. Sans PFC, le RDMA perd des paquets et retransmet.

Contrôle : `rdma_shares_card_with_2110()`. Il compare l'adresse PCI sans la fonction, et un nom
d'interface identique. L'avertissement s'affiche dans l'état du nœud (onglet RDMA). Le code ne voit
pas la configuration du switch : une carte partagée est TOUJOURS signalée, QoS posée ou pas.

Au 2026-11-28, aucune carte du cluster ne mélange les deux rôles.

## 2. Plafond de charge par chemin

Un lien n'est posé que si son chemin reste sous **85 %** de son débit (réglage
`rdma_path_max_load_pct`, 0 = pas de plafond).

Pourquoi : sur le même banc, les grains vidéo sautent vers 90 % de charge du lien, sans aucune
erreur côté switch. Avant le plafond, l'allocateur alertait au-delà de 100 % et posait le lien
quand même.

L'allocateur prend le chemin le moins chargé qui tient encore sous le plafond. Si aucun ne tient,
le lien est refusé, avec les chiffres. La charge est DÉDUITE des formats, pas mesurée sur le fil
(`_flow_bitrate_gbps`).

## 3. Audio : MXL v1.1.0 perd 193 ms toutes les ~11 s, release/v1.1 non

Mesuré le 2026-11-28 (banc `tools/bancs/rdma_audio_n`, r620-2 bnxt → dell-1 mlx4, flux 8 canaux,
48 kHz) :

| Liens | v1.1.0 — réplique p50 / p99,9 | release/v1.1 (a45b647) — p50 / p99,9 |
|---|---|---|
| 1 | 92 / 193 ms | 0 / 0,7 ms |
| 16 | 100 / 194 ms | 0 / 2,9 ms |
| 32 | 94 / 194 ms | 0,3 / 60 ms (producteurs du banc saturés) |

- **v1.1.0** : l'émetteur ne tient que ~98 transferts/s au lieu de 100. Son retard monte jusqu'à
  ~194 ms, puis il saute à la tête (`Too late!`) : **193 ms d'audio perdus toutes les ~11 s**,
  dès un seul lien. La boucle de `demo.cpp` est la même dans les deux versions : le défaut est
  dans la bibliothèque.
- **release/v1.1** : 100,0 transferts/s, aucun saut. **Ne plus répliquer d'audio en v1.1.0.**
- L'émetteur transfère par lots égaux au `maxSyncBatchSizeHint` du flux SOURCE (480 = 10 ms par
  défaut). Ce lot est un plancher de latence de la réplique audio.

### Largeur des flux audio

La limite « 31 canaux au plus » (lue dans [dmf-mxl/mxl#736](https://github.com/dmf-mxl/mxl/pull/736))
**ne se reproduit pas chez nous** : un flux de 32 canaux passe en v1.1.0 comme en release/v1.1, sans
régler la file. Un flux de 64 canaux passe en release/v1.1 avec `cqDepth` 64 (p99,9 7,5 ms).

`mxl-fabrics-demo` amont passe `nullptr` comme options à l'émetteur et au récepteur. Notre correctif
`mxl-fabrics-demo-options.patch` ajoute `--fabrics-options '<json>'` (ex. `{"cqDepth": 64}`).
Suite amont : [#737](https://github.com/dmf-mxl/mxl/issues/737), [#572](https://github.com/dmf-mxl/mxl/pull/572).

## 4. Vidéo : latence d'un saut RDMA, tranché contre image entière

Mesuré le 2026-11-28 : banc `tools/bancs/rdma_tranche/banc_rt.sh`, release/v1.1, 1080p50 planaire
8 bits, r620-2 (bnxt 25G) ↔ dell-1 (mlx4 10G). La mesure est un ALLER-RETOUR S → dell-1 → S',
lu par un seul processus : une seule horloge, aucun écart entre nœuds dans le résultat. Instant
mesuré : la bande k validée côté source, puis la même bande lisible au retour.

| Mode | Aller-retour p50 / p99,9 | Un saut ≈ | En trame (20 ms) |
|---|---|---|---|
| Tranché (30 bandes, lot de 2), trame entière | 0,73 / 1,04 ms | 0,37 ms | 0,02 |
| Tranché, première bande | 1,41 / 1,97 ms | 0,7 ms | 0,035 |
| Image entière | 7,51 / 7,65 ms | 3,75 ms | 0,19 |

En image entière, chaque saut paie la sérialisation des 4 Mo de la trame. En tranché, les bandes
partent pendant que la source écrit encore : un saut coûte environ dix fois moins. Repère
mxl-k8s (Media Technology Summit, 100G, images entières) : 6,7 ms au p50 par miroir.

Condition : le lot de synchronisation (`mxl_sync_batch`) doit être posé sur la SOURCE et sur la
RÉPLIQUE. Sans lui, la réplique prend le défaut du SDK (= la trame entière) et le gain disparaît.

## 5. Défaut connu : Oops bnxt_re à l'établissement de connexions en série

Le 2026-11-28, r620-2 (BCM57414 / bnxt_re, noyau 6.12.117-rt) s'est figé deux fois pendant
l'établissement de liens en série (au 6ᵉ lien, puis vers le 62ᵉ) :
`BUG: kernel NULL pointer dereference` dans `ib_cq_poll_work` → verrou jamais rendu → les demandes
de connexion suivantes (`ib_send_mad`) s'empilent → blocage RCU → plus aucune session. dell-1
(mlx4) n'a jamais rien eu. Une connexion PAR LIEN multiplie l'opération qui déclenche le défaut.

Sous noyau NON temps réel (6.12.117, même nœud, même banc, le 2026-11-28 l'après-midi) : **le même
Oops**, au ~72ᵉ lien. Le nœud tient encore quelques liens (le fil mort ne bloque pas tout de
suite), puis se fige au 80ᵉ. Le noyau temps réel n'est donc pas la cause : il rend seulement le
défaut fatal plus tôt. Mesures avant le figement, flux 8 canaux, réplique p50 / p99,9 :

| Liens | Temps réel | Non temps réel |
|---|---|---|
| 16 | 0,13 / 0,34 ms | 0,31 / 0,62 ms |
| 32 | 0,3 / 60 ms (producteurs Python saturés) | 0,16 / 0,52 ms |
| 48 | — (figé) | 0,43 / 0,79 ms |
| 64 | — (figé) | 0,57 / 1,64 ms |

Sens inversé (dell-1 mlx4 émetteur, r620-2 bnxt CIBLE, noyau temps réel) : **128 liens montent et
tiennent, sans aucun Oops**. Réplique p99,9 : 0,9 ms (16), 1,3 (32), 1,2 (48), 1,25 (64), 1,2
(96), 1,1 ms (128). Le p50 n'est pas lisible (horloge de r620-2 en recalage après redémarrage).
Coût : ~0,009 cœur par lien côté émetteur mlx4, ~0,0055 côté cible. En revanche, r620-2 s'est
figé au DÉMONTAGE, avec deux Oops :
- à la seconde où les 128 initiateurs se coupent : le même `ib_cq_poll_work` → NULL ;
- à la fermeture d'une cible : `ucma_close` → `cm_send_dreq_locked` → `ib_send_mad` →
  `bnxt_re_post_send` → faute de page dans `ib_pack`.

Conclusion : le rôle n'y est pour rien. Le défaut est dans le trafic de gestion de connexion
(messages CM) de bnxt_re : une rafale de connexions OU de déconnexions le déclenche, sous noyau
temps réel ou non. Sous charge établie, 128 liens tiennent.

**Étaler ne suffit pas** (même soir, démon `bobi-rdmad`, une connexion toutes les 200 ms au plus,
r620-2 émetteur, temps réel) : même Oops `ib_cq_poll_work` vers le 63ᵉ lien. Points de rupture
relevés côté émetteur : 6, 20, 62, 63, 72 liens. Ce n'est donc ni la cadence ni le rôle : c'est le
NOMBRE d'échanges de connexion passés par bnxt_re (cumulé depuis le démarrage ? non vérifié).
Pilote du noyau Debian 6.12.117, micrologiciel 23.11 (pkg 23.11.16.22) ; aucun correctif amont
trouvé. Après ce premier Oops, le démontage CADENCÉ par le démon a figé le nœud à son tour (second
Oops dans `rdma_disconnect → cm_send_dreq_locked → bnxt_re_post_send → ib_pack`, trois minutes
après) : un nœud qui a fait l'Oops ne se démonte plus, il se réinitialise.

**Le micrologiciel n'y est pour rien** (même soir) : carte de r620-2 passée de 23.11.16.22 à
**23.21.14.14** (RoCE 232.0.164.4, paquet Dell `Th57414_2x25.pkg` du DUP DRJDR, flashé par
`devlink dev flash`), même série par le démon → même Oops vers le 65ᵉ lien, même adresse fautive
`0000100000000001`. Le seuil revient toujours autour de 64 connexions (62, 63, 65, 72) : piste
d'une table de taille fixe du pilote bnxt_re du noyau. Reste à essayer : le pilote Broadcom hors
noyau, ou un noyau plus récent.
**Le pilote Broadcom hors noyau 239.1.170.0 supprime le défaut** (même soir, micrologiciel
23.21) : 128 liens montent par le démon SANS Oops, et le démontage cadencé des 128 passe aussi
(102 s, aucun processus bloqué). Installation sur r620-2 : modules compilés depuis
`netxtreme-bnxt_en-1.10.3-239.1.170.0` dans `/lib/modules/<noyau>/updates/bnxt-239/`, plus le
crochet `/etc/initramfs-tools/hooks/zz-bnxt-oob` (sans lui, l'initramfs charge le `bnxt_en` du
noyau et le `bnxt_re` Broadcom refuse de s'y lier). Retour arrière : supprimer les deux, `depmod`,
`update-initramfs -u`.
Mais la réplique y perd : p50 ≈ 5,5 ms (≈ 0 avec le pilote du noyau, horloges synchronisées NTP
dans les deux cas), p99,9 ≈ p50 + 1 ms, et l'émetteur coûte ~0,019 cœur par lien au lieu de
~0,011. **Cause : le contrôle de congestion DCQCN-P, actif par défaut avec ce pilote**
(`cc_mode=1`, `ecn_enable=1`). Coupé (`ecn_enable=0` + `apply` dans
`/sys/kernel/config/bnxt_re/<dev>/ports/1/cc/`), 16 liens : écart p50→p99,9 0,54 ms (0,9 avec),
émetteur 0,177 cœur (0,31 avec ; 0,168 avec le pilote du noyau). Le p50 restant (2,3 ms) n'est
pas lisible : il varie de −0,4 à +1,9 ms d'un démarrage à l'autre, pilote du noyau compris.
Écartés : la `libbnxt_re` Broadcom à la place de celle de l'image (aucun effet), le mode
`--progress busy` (aucun effet, 13 cœurs). Réglage configfs NON persistant : sur r620-2, le
service `bnxt-re-cc-off` (`/usr/local/sbin/bnxt-re-cc-off`, posé le 2026-11-28) le repose à chaque
démarrage sur tous les ports bnxt_re.
Série 16 → 128 liens refaite ainsi (démon, 8 canaux, grain 48, 2026-11-28) :

| liens | écart p50→p99,9 avec CC | sans CC | CPU émetteur avec CC | sans CC |
|---|---|---|---|---|
| 16 | 0,91 ms | 0,47 ms | 0,31 | 0,18 |
| 64 | 1,01 ms | 0,46 ms | 1,18 | 0,89 |
| 128 | 1,02 ms | 0,49 ms | 2,31 | 1,69 |

Sans CC, à 128 liens : 0 flux manquant, max 5,1 ms, démontage cadencé propre (0 Oops, 0 état D).
Mesure sur UNE horloge (banc `RT=1` : r620-2 → dell-1 → r620-2, retour lu sur r620-2, 2026-11-28,
sans CC). Un saut ≈ (retour − source) / 2 :

| liens (par sens) | source p50 | retour p50 / p99,9 / max | un saut p50 | décalage d'horloge déduit |
|---|---|---|---|---|
| 16 | 0,26 ms | 0,91 / 1,51 / 2,1 ms | 0,32 ms | 1,34 ms |
| 64 | 0,63 ms | 1,01 / 1,60 / 4,6 ms | 0,19 ms | 1,14 ms |
| 128 | 0,64 ms | 1,16 / 2,03 / 8,9 ms | 0,26 ms | 1,17 ms |

Un saut RDMA coûte donc ~0,2-0,3 ms au p50 : les 1,5 à 2,3 ms lues sur la réplique étaient le
décalage d'horloge entre les nœuds (~1,2 ms ce soir-là). À 128 liens par sens (256 connexions,
r620-2 émetteur ET récepteur) : 0 flux manquant, 0 Oops, démontage propre.

**Lot de synchro audio (2026-11-28).** Sans option, le SDK prend 10 ms d'échantillons
(`Instance.cpp`, « Default to 10ms worth of samples ») : la réplique avance par paquets de 480
échantillons, le plus ancien attend ~10 ms de plus que le saut. Le réglage `mxl_sync_batch` est
UNIQUE (tranches pour la vidéo, ÉCHANTILLONS pour l'audio) : réglé pour la vidéo, il fixerait un
lot absurde à l'audio. Mesures aller-retour r620-2 ↔ dell-1, 8 canaux :

| lot | liens par sens | un saut p50 | CPU r620-2 / dell-1 | limite |
|---|---|---|---|---|
| 480 (10 ms, défaut) | 16 | 0,32 ms | 0,26 / 0,64 | — |
| 48 (1 ms) | 16 | 0,28 ms | 2,2 / 3,1 | zones mémoire : échec au 21ᵉ lien par sens |
| 6 (0,125 ms), progression bloquante | 1-5 | — | ~0,1 par lien | NE SUIT PAS : dent de scie 0 → 208 ms, échantillons perdus |
| 6 (0,125 ms), `--progress busy` | 2 | **0,015-0,018 ms**, retour p99,9 0,25 ms | 4,0 / 4,0 | 1 cœur par fil (émetteur ET récepteur) |

Trois limites, toutes croissantes quand le lot rétrécit :
1. **Zones mémoire (MR)** : `libmxl-fabrics` enregistre UNE MR par case du tampon de rebond
   (récepteur) et une par en-tête (émetteur). Cases = historique (19456 échantillons ≈ 405 ms) /
   lot : 41 à 480, 406 à 48, 3243 à 6. bnxt_re : `max_mr` = 16384 → « Failed to register memory
   region: Cannot allocate memory ».
2. **Taille du `target_info`** : une clé par case → ~3 Ko à 480, ~29 Ko à 48, **230 Ko à 6**,
   au-delà des 128 Ko qu'accepte Linux pour UN argument (E2BIG). Le service le passe en argument
   de `docker exec … --ctl` : il casserait. Le banc passe par l'entrée standard (`ctl.py`).
3. **Boucle du démon** : un fil par flux, une écriture en vol, attente de complétion, sommeil
   d'au moins 300 µs quand il est en avance. À 125 µs par lot, il prend du retard jusqu'à la
   limite « trop tard » (~moitié de l'historique) puis saute. En scrutation active il suit — le
   chemin RDMA lui-même coûte ~15 µs — mais au prix d'un cœur par fil.

Pistes : un tampon de rebond enregistré en UNE MR (correctif `libmxl-fabrics`, règle 1 et 2) ; un
démon qui multiplexe tous ses flux sur quelques fils en scrutation active, avec plusieurs
écritures en vol (règle 3).
Sans ECN configuré sur le switch, DCQCN n'a de toute façon rien à
lire ; à reconsidérer si une carte RDMA partage un jour son lien avec le 2110 (§1).

⚠ La carte est un modèle DELL (VPD fabricant 1028, sous-système 14e4:4141 = BCM957414A4141DDT) :
le paquet Broadcom générique (P225p, A4142CC) est refusé par la carte (« Invalid device »). Seuls remèdes : moins de connexions (une par paire de nœuds : évolution de l'API MXL), un
autre pilote ou micrologiciel bnxt_re, ou pas de RDMA sur ces cartes.

Le démon, jusqu'au défaut : réplique p99,9 0,16 ms (16 liens), 0,29 (32), 0,37 ms (48), mieux que
deux conteneurs par lien (0,34 / 0,52 / 0,79 ms). Coût : ~0,013 cœur par lien côté émetteur,
~0,0095 côté cible, un peu plus que `mxl-fabrics-demo`.

## 6. Audio en paquets (côté orchestrateur, brouillon 2026-11-29, non commité)

Les coûts de §5 « Lot de synchro audio » sont PAR FLUX. L'audio d'une paire de nœuds passe donc
dans quelques flux MXL larges (« paquets ») ouverts par le démon, plutôt qu'un flux par lien.
Contrat du démon : `plugins/_compute_runtime/rdmad/PROTOCOL.md` « Audio bundles ». Code :
`services/rdma/bundles.py` ; garde : `tests/verif_rdma_audio_bundles.py`.

- **Famille** = (nœud source, nœud destination, adresses du chemin, fréquence). Un paquet a la
  taille du réglage (32 par défaut, 64/128/256) et son propre lot (`rdma_audio_batch`, 6).
- **Placement** : premier trou assez grand, paquet le plus ancien d'abord, canaux contigus. Un lien
  plus large qu'un paquet garde son flux à lui. La vidéo ne passe jamais en paquet.
- **Paquet d'avance** ouvert quand la famille dépasse 75 % : l'ouverture (MR, connexion) ne se paie
  pas au moment où un lien arrive.
- **Fermeture** d'un paquet vide après 600 s, sauf le premier d'une famille qui a des liens et le
  seul paquet d'avance d'une famille pleine.
- **Compactage à chaud** : le plus récent paquet non premier, à 25 % ou moins, est vidé dans les
  autres. Par signal : la source écrit aux deux places, la destination bascule sa sortie à un
  index déjà présent dans le nouveau paquet (`unbundle.out.move`, chaque échantillon écrit une
  fois), puis l'ancienne place passe au silence. Tout ou rien ; jamais si le résultat exige
  aussitôt un paquet d'avance. Refus du démon → le nouvel emplacement est effacé, on réessaie au
  tour suivant.
- **Source lente** : le démon attend, pour TOUT le paquet, le plus gros lot de commit déclaré par
  ses sources (une source sans indication = défaut SDK, 10 ms). Si `slot.set` répond une marge
  de plus de 4 lots du paquet, l'emplacement est défait et le lien prend son propre flux.
- **Réparation** : un paquet oublié par LES DEUX démons est fermé, ses liens repassent en attente.
  Démons injoignables → rien n'est conclu.

Démon (banc r620-2 → dell-1, 2026-11-29, `plugins/_compute_runtime/rdmad/README.md`) :
- **Cause du retard en dents de scie** : RNR. `libmxl-fabrics` ne reposte qu'un tampon de
  réception par connexion ; un lot arrivé avant est refusé et réessayé 2,5–5 ms plus tard, et le
  flux, en retard, enchaîne les lots et les refus. Correctif : jamais deux envois à moins de 90 µs
  (`--post-gap-us 90`). 4 × 32 canaux : 8178 RNR / 20 s → 25 ; p99,9 181 ms → 4 ms.
- **Mode `hybrid`** (défaut) : émetteurs réveillés par le producteur, UN fil de réception en
  scrutation pour toutes les cibles audio. Lot 6 : 1 × 32 canaux = 0,44 cœur + 1 cœur récepteur,
  p99,9 − p50 = 0,11 ms ; 2 × 64 = 0,94 + 1, 0,15 ms ; 4 × 64 = 1,84 + 1, 2,7 ms.
- **Paquets à l'échantillon près** : 4 × 70 s, 10 sources, 0 faux, 0 perdu ; 8 compactages,
  0 échantillon manquant, doublé ou muet à la bascule. Coût : +20 µs p50 par rapport à un lien.
- **Une zone mémoire par cible** (2026-11-30,
  `plugins/_compute_runtime/patches/mxl-fabrics-audio-one-mr.patch`) : le tampon de rebond
  (3243 cases à lot 6) était enregistré case par case, soit 3243 MR par cible pour une limite de
  16384 par carte. Il l'est désormais en UNE zone, cases adressées par décalage ; les en-têtes de
  l'émetteur aussi. Mesuré (dell-1, lot 6) : `target.add` 145–195 ms → sous le bruit ;
  `target_info` 230 Ko → 283 octets ; latence et CPU inchangés (64 canaux, 1/2/4 flux, côte à
  côte). ⚠ Les DEUX nœuds doivent avoir l'image patchée : un émetteur non patché face à une
  cible patchée n'écrit que dans la case 0 et ne livre rien.
- **Silence dans un paquet = source en retard** : le paquet attend chaque source au plus sa
  « marge » (lot de commit de la plus lente + `--bundle-margin-us`, 225 µs à lot 6), puis met du
  silence dans SES canaux, les autres partent à l'heure. Les trous de 0,1 à 2,5 ms vus à
  l'ouverture, aux déplacements et à la fermeture de paquets venaient du producteur du banc, pas
  temps réel, réveillé en retard par l'activité de contrôle (docker exec, ssh) — pas du réseau
  ni du démon. Producteur en SCHED_FIFO (`PRODRT=50`) : 0 trou sur 4 essais complets, avec la
  bibliothèque d'origine comme avec le patch. Une source réelle doit donc tenir sa marge ; un
  lien direct, lui, attend ses données (en retard, jamais muet).

Limites connues : la vivacité de la source d'un lien en paquet retombe sur la présence du flux ;
aucun essai bout en bout orchestrateur + démon à ce jour.
