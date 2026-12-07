# BMCA dans libmtl — plan (2026-11-11)

Les nœuds DPDK full-PF (dl360-1) tiennent leur horloge avec le PTP intégré à libmtl. Ce client n'a
**pas de BMCA** : il se verrouille sur le premier `Announce` reçu et ne le relâche qu'au redémarrage du
démon. Ce chantier lui en donne un. Il est distinct de la recherche de cause des épisodes de dl360-1,
mais il en reprend deux résultats : le bornage du servo, et la leçon de l'essai à un seul écrivain.

**Décision du 2026-11-11 : on patche libmtl.** L'alternative, `ptp4l` sur un port tenu par le noyau
(MTL lisant l'heure par `ptp_get_time_fn`), exigerait un port et un VLAN PTP dédiés sur chaque nœud
DPDK : écartée pour cette raison.

---

## 1. Ce qu'est le BMCA

Le *Best Master Clock Algorithm* (IEEE 1588-2008, §9.3) décide, sur chaque horloge, **quel maître
suivre et dans quel état mettre chaque port**. Il tourne aussi sur un esclave pur : un esclave doit
choisir son maître, ignorer les autres, et en changer quand le sien disparaît ou qu'un meilleur
apparaît.

### Ce que porte un `Announce`

| champ | rôle |
|---|---|
| `grandmasterIdentity` | le grand maître réel, au bout de la chaîne |
| `grandmasterPriority1` / `Priority2` | priorités administratives (plus petit = meilleur) |
| `grandmasterClockQuality` | `clockClass` (6 = verrouillé GNSS, 7 = holdover, 248 = défaut, 255 = esclave seul), `clockAccuracy`, `offsetScaledLogVariance` |
| `stepsRemoved` | nombre d'horloges frontières entre le GM et l'émetteur |
| `sourcePortIdentity` (en-tête) | le port qui nous parle, c'est-à-dire le **maître direct** |
| `currentUtcOffset` + drapeaux | TAI − UTC, et s'il est valide |
| `timeSource`, `logMessageInterval` | origine du temps, cadence des annonces |

### Les quatre mécanismes

**Qualification.** Un maître étranger ne compte qu'après **2 `Announce` reçus en 4 intervalles
d'annonce**. Une annonce isolée ne déplace rien.

**Comparaison** (§9.3.4). Deux candidats se départagent dans cet ordre, le premier écart l'emporte :
1. s'ils annoncent des **GM différents** : `priority1`, puis `clockClass`, puis `clockAccuracy`, puis
   `offsetScaledLogVariance`, puis `priority2`, puis `grandmasterIdentity` (plus petit gagne) ;
2. s'ils annoncent le **même GM** : le moins de `stepsRemoved`, puis l'identité du port émetteur.

**Décision d'état** (§9.3.3). Le meilleur candidat de chaque port est confronté au meilleur de tous les
ports. Pour une horloge esclave seule : le port qui reçoit le meilleur devient **SLAVE**, les autres
**PASSIVE** ou **LISTENING**. **Un seul port SLAVE par horloge.**

**Expiration.** Sans `Announce` du maître pendant `announceReceiptTimeout` × l'intervalle d'annonce,
le maître est perdu : le port repasse en LISTENING et le BMCA choisit le suivant.

### Le profil SMPTE ST 2059-2

| attribut | défaut | plage |
|---|---|---|
| domaine | 127 | 0-127 |
| intervalle d'`Announce` | 250 ms (log −2) — **modifié en 2021**, à relire au §6.5 | 125 ms-1 s |
| intervalle de Sync | 125 ms (log −3) | 1/128 s-500 ms |
| `announceReceiptTimeout` | 3 | 2-10 |
| intervalle de `Delay_Req` | **non confirmé**, à relire au §6.5 | — |

Le BMCA ST 2059-2 est celui d'IEEE 1588, sans modification. Pour rester juste entre les éditions,
**les intervalles sont lus dans les messages reçus**, jamais codés en dur.

Sources : [SMPTE ST 2059-2:2021](https://pub.smpte.org/latest/st2059-2/st2059-2-2021.pdf) (§6.5,
qui fait foi), [résumé Wikipédia](https://en.wikipedia.org/wiki/SMPTE_2059),
[profil SMPTE chez Juniper](https://www.juniper.net/documentation/us/en/software/junos/time-mgmt/topics/topic-map/configure-ptp-media-profiles.html).

---

## 2. Ce que fait libmtl aujourd'hui

Lu dans `lib/src/mt_ptp.c`, au `MTL_REF` épinglé `32b1b4e9` :

| attendu | libmtl | où |
|---|---|---|
| choisir le meilleur maître | prend le **premier** `Announce` | `ptp_parse_announce`, `if (!master_initialized)` |
| relâcher un maître perdu | **jamais** ; seul `ptp_init` remet `master_initialized` à faux | l. 1452 |
| filtrer le domaine | **non** : adopte le domaine du Sync reçu ; notre `ptp_domain` n'est jamais transmis | `t1_domain_number`, l. 1167 |
| un seul port esclave par horloge | **non** : un servo complet par port, les deux écrivent le PHC partagé | `mt_ptp_init` |
| `currentUtcOffset` à jour | figé à la première annonce (d'où `−88`) | l. 1188 |
| publier le vrai GM | `master_port_id` est le maître **direct** (le switch), pas le GM | notre `patch_ptp_gm_export` |

Aujourd'hui, seul notre chien de garde TX ré-élit un maître, en relançant tout le démon. La doc de MTL
oriente d'ailleurs la production vers `ptp4l` (`doc/design.md` §5.4) ; c'est le passage en DPDK full-PF
qui nous en a privés.

---

## 3. Ce que nous construisons

**Une horloge à deux ports.** La paire 2022-7 partage un timer source : c'est **une** horloge PTP à
deux ports, au sens de la norme. Le BMCA tourne sur les deux ports et désigne **un seul SLAVE**. L'autre
port reste **PASSIVE** : il reçoit, mesure et publie son écart, mais **n'écrit jamais le PHC**. C'est la
réponse standard à la question « un seul écrivain », que `patch_ptp_single_servo.py` tranchait à tort
par un port fixe.

**Par port** : une table de maîtres étrangers (8 entrées), alimentée par les `Announce` du **bon
domaine** uniquement. Chaque entrée garde le jeu de données de l'annonce, ses deux derniers instants de
réception (qualification) et le dernier vu (expiration). Les Sync, Follow_Up et Delay_Resp ne sont
acceptés que du maître direct choisi, comme aujourd'hui.

**À l'échelle de l'horloge** : le meilleur des deux ports (Ebest), réévalué à chaque `Announce` et à
chaque Sync (8/s, soit une expiration détectée à 125 ms près). Si les deux ports se taisent, il n'y a
rien à choisir : l'horloge passe en holdover et on le **publie**.

**Changement de maître** : le servo du nouveau port SLAVE est réinitialisé et refait son acquisition
(deux mesures, estimation, saut, verrouillage). Les sauts restent bornés par le patch de bornage
(étape 0).

**phc2sys** n'est plus attaché au port primaire : il lit le PHC partagé, quel que soit le port SLAVE.

**Domaine** : `node_interfaces.ptp_domain` passe de l'orchestrateur à `mtl_rx` (variable
`PTP_DOMAIN`), puis à libmtl par un setter exporté, avant le premier paquet.

**Télémétrie**, publiée sur `:8080` : état de chaque port, maître direct, **GM réel**, `stepsRemoved`,
`clockClass`, offset UTC courant, nombre de maîtres qualifiés, compteur et instant des changements.
Côté orchestrateur : une alarme « changement de maître », une alarme « horloge en holdover », et le
`ts-refclk` des SDP construit sur le **GM réel**.

---

## 4. Étapes

Chacune se livre seule, se mesure, et peut s'arrêter là.

| # | étape | taille | pourquoi dans cet ordre |
|---|---|---|---|
| 0 | **bornage du servo** (`patch_ptp_phc_servo_bound.py`) | câblé en 0.108.4 | un seul écrivain n'est sûr qu'avec une barrière qui marche et un servo borné : c'est la leçon de 0.108.3 |
| 1 | **filtre de domaine** + offset UTC du maître courant (`patch_ptp_domain_utc.py`, `PTP_DOMAIN`) | câblé en 0.108.4 | ferme la capture par un appareil d'un autre domaine ; corrige `−88` |
| 2 | **BMCA en ombre** : tables, comparaison et choix calculés, **publiés**, sans agir (`patch_ptp_bmca_shadow.py`, `:8080` `ptp.bmca_shadow`) — câblé dans le Dockerfile le 2026-11-11, **pas encore construit ni déployé** | moyenne | voir sur le terrain ce que le BMCA aurait décidé, sans risque pour l'horloge |
| 3 | **BMCA actif par port** : choix et expiration (`patch_ptp_bmca_active.py`) — câblé le 2026-11-11, **pas construit** | moyenne | le cœur |
| 4 | **un seul port SLAVE** sur la paire, l'autre PASSIVE (même patch) — câblé le 2026-11-11, **pas construit** | petite après 3 | supprime la bagarre des deux servos |
| 5 | télémétrie, alarmes, `ts-refclk` sur le GM réel — écrit le 2026-11-11 (section 10), **pas déployé** | moyenne | côté orchestrateur |

---

## 5. Validation

**Au banc** (`tools/bancs/banc_phc_servo/`, vrai code C, PHC partagé), étendu à des `Announce`
simulés :
- deux maîtres, le meilleur annonce **en second** : bascule sur lui après qualification ;
- perte du maître : bascule sur le suivant en `announceReceiptTimeout` × intervalle ;
- même GM via deux ports, `stepsRemoved` égal : départage par identité de port, déterministe ;
- maître dans un autre domaine : ignoré ;
- paire 2022-7 : un seul port écrit le PHC, vérifié en comptant les écritures par port ;
- non-régression : les scénarios A à H d'aujourd'hui, à l'identique.

**Sur le terrain** : l'étape 2 tourne au moins 24 h en ombre avant l'étape 3. Le vrai test de bascule
exige un second maître sur le VLAN : un `ptp4l` en maître sur un hôte du réseau média, ou la coupure du
PTP sur un port du switch par son administrateur.

---

## 6. Décisions à prendre

- **Hystérésis** : la norme n'en prévoit pas au-delà de la qualification. Recommandation du 2026-11-11 :
  rester conforme, sans hystérésis ; le nombre de changements est publié, on rouvrira si le terrain bat.
- **Signaler à Intel** : décidé le 2026-11-11, une Issue sur MTL **une fois la solution parfaitement
  fonctionnelle**, pas avant.
- **Second maître pour l'essai de bascule** : par qui, et sur quel hôte.

## 7. Risques

- Toucher au choix du maître touche à **tout** le PTP du nœud, et ce nœud n'a pas d'horloge de repli.
  D'où l'étape en ombre, et un déploiement sous garde de retour automatique à l'image précédente.
- La version de libmtl est épinglée : chaque montée de `MTL_REF` doit rejouer le banc, puisque nos
  ancres de patch peuvent bouger.
- L'écart PASSIVE / SLAVE sur une même horloge mesure l'**asymétrie entre les deux chemins**. C'est
  une information utile, à ne pas confondre avec une erreur d'horloge.

## 8. Étape 2 au banc (2026-11-11)

33 vérifications vertes sur le vrai code, dont : le meilleur maître entendu en second n'est retenu
qu'une fois qualifié ; perte détectée entre 700 et 800 ms à 250 ms d'intervalle ; même GM sur les deux
ports départagé par l'identité du port émetteur, sans battement ; `priority1` avant `clockClass` ;
autre domaine ignoré ; table pleine stable. Mutation : 17 mutants sur 18 attrapés, le 18e équivalent.

Deux défauts trouvés par le banc avant tout déploiement : la limite d'une ligne de journal par seconde
taisait le choix final après un battement, et 9 sources sur 8 places s'évinçaient tour à tour sans
qu'aucune ne se qualifie. Corrigés : le choix en attente est journalisé dès la seconde écoulée, et une
place n'est reprise qu'à une entrée sortie de la fenêtre de qualification.

**Ce qu'il faut regarder sur le terrain** : `bmca_shadow.agrees`. Sur dl360-1 aujourd'hui, un seul
maître (le switch), donc `true` attendu. `false` dirait que libmtl suit un autre maître que celui qu'un
BMCA choisirait, ce qui est le cas que l'étape 3 doit corriger.

## 9. Étapes 3 et 4 au banc (2026-11-11)

`patch_ptp_bmca_active.py`, après l'ombre. Chaque port suit le meilleur maître **qualifié** qu'il
entend, le lâche dès qu'il expire ou est battu. Seul le port SLAVE écrit l'horloge, et seulement tant
que son maître est bien le parent choisi. Le rôle d'écrivain **se déplace avec son état** : dérive du
servo et état complet de `phc2sys`, pour que l'horloge garde son rythme au lieu de repartir au nominal.
Sans maître nulle part, personne n'écrit : l'horloge garde sa dernière fréquence.

**Interrupteur** : réglage `ptp_bmca` (`shadow` par défaut, `active`), surchargeable par nœud, passé au
moteur en `PTP_BMCA`. Une même image porte l'ombre et l'actif : passer de l'un à l'autre est un
redémarrage du moteur, pas une reconstruction, et toute autre valeur que `active` laisse l'horloge à
libmtl.

Banc combiné (vrai servo sur une horloge partagée + vrai BMCA, écritures comptées par port) :
- en mode `shadow`, les scénarios A à H donnent **au caractère près** les chiffres d'avant le patch ;
- un seul écrivain en nominal (4 800 écritures sur le rouge, 0 sur le bleu), horloge à 203 ns au pire ;
- jambe rouge coupée 60 s puis rendue : bascule vers le bleu et retour, horloge sous 150 ns, `phc2sys`
  suivi sans perdre son verrou ;
- 10 s sans aucun maître : aucune écriture, 389 ns au pire ;
- un meilleur GM sur le seul bleu, l'ancien décalé de 5 µs : l'horloge ne le suit jamais (775 ns au pire) ;
- un maître n'est adopté qu'après qualification (l'amont prenait la première annonce entendue).

Mutation : 9 mutants sur 11 attrapés ; les 2 survivants sont expliqués dans `mutate_combo.py`. Sans
la transmission de la dérive, la bascule coûte 2,9 µs au lieu de 125 ns.

**Avant le terrain** : rien de cela ne se construit avant la fin de la mesure de 0.108.5. Ordre proposé :
une 0.108.6 qui porte les deux patches, en `shadow` 24 h ; puis `ptp_bmca=active` sur dl360-1 seul, sous
garde de retour automatique ; puis un essai de bascule avec un second maître.

## 10. Étape 5, côté orchestrateur (2026-11-11)

**Lecture** (`app/ptp.py`, `_bmca_view`) : le bloc `ptp.bmca_shadow` du moteur est relayé dans le statut
PTP du nœud (`bmca`). Une image sans ce bloc ne change rien ; une image sans `mode` (ombre seule) est lue
comme `shadow`.

**Grandmaster** : c'est désormais celui du **corps** de l'`Announce`, tant que libmtl suit le maître choisi
par le BMCA (`agrees`). Sinon, ou sans bloc BMCA, on garde le maître immédiat (le switch en frontière),
seule identité disponible ; il reste visible en `parent_id`. Le passage d'une source à l'autre, à la
mise à jour de l'image, ne déclenche pas d'alarme « grandmaster changé ».

**Alarmes** :
- maître suivi par un autre port que le 0, en mode `active` : avertissement `alert.ptp.maitre_change`,
  refermé par `alert.ptp.maitre_nominal` au retour sur le port 0. En `shadow`, journal seulement ;
- aucun maître qualifié sur aucun port, en mode `active` : l'horloge est déclarée absente quelles que
  soient les valeurs encore publiées, puis l'escalade dit `alert.ptp.sans_maitre` ;
- en `shadow`, un désaccord entre libmtl et le BMCA est journalisé (`bmca_agree`), sans alarme.

**SDP** : `a=ts-refclk:ptp` est réactivé, sur le grandmaster du corps de l'`Announce`, et seulement si libmtl
suit le choix du BMCA. Sans bloc BMCA, toujours aucune ligne : le switch ne doit jamais être annoncé.

**Offset publié** (`mtl_rx.c`) : lu sur le port qui écrit l'horloge (`mt_bobi_ptp_clock_port`, ajouté au
patch actif), plus sur le port 0 en dur. Jambe rouge coupée en mode actif, l'offset, le délai et le
verrou viennent du bleu au lieu de rester figés. Le garde-fou TX suit le même port. En `shadow`, c'est
toujours le port 0, comme l'amont.

Validation : `tests/verif_ptp_bmca_orchestrator.py` (19 cas, 7 mutants sur 7 attrapés) ; banc combiné
vert avec trois vérifications de plus sur le port publié (N2, N7). L'interface n'affiche pas encore le
port suivi ni le maître immédiat.

**Interface (2026-11-11, option A retenue sur maquette)** : sous le bandeau PTP du nœud
(Réglages → Réseau 2110 - PTP), une ligne BMCA (mode, jambe suivie, maître immédiat, qualité,
maîtres qualifiés par jambe, bascules) et un dépliant « Élection BMCA » : phrase, échelle des
critères de la norme, tableau de tous les maîtres entendus avec la colonne décisive surlignée.
Pour cela le moteur publie en plus, dans `ptp.bmca_shadow` : `candidates` (chaque maître entendu,
qualifié ou non, `elected`, `runner_up`), `decided_by` (le critère entre l'élu et le second, rendu par
LA fonction de comparaison du BMCA, jamais recalculé ailleurs) et `truncated` ; et dans `ptp` :
`port_ifaces` (interface de chaque port libmtl), que l'orchestrateur relie au `pair_role` des
interfaces du nœud pour parler en jambes rouge/bleu, y compris dans les alarmes. Tampon du bloc
porté à 8 Ko dans `mtl_rx.c`. Gardes : banc ombre 40 vérifications, mutation 21/22 (le 22e
équivalent) ; `tests/verif_ptp_bmca_orchestrator.py` ; `tests/verif_ptp_bmca_panel.js` (14 cas, 5/5
mutants).

## 11. Point d'arrêt (2026-11-13)

dl360-1 est réaffecté à un autre projet ; un autre nœud le remplacera. État au départ du nœud :

- 0.108.5 mesurée 24 h sous garde, sans retour arrière. Une seule excursion en régime : un échange de
  la jambe rouge faux de 66,7 µs, accepté par le filtre de libmtl (plancher 100 µs) et appliqué
  (12/11 10:23:30, heure du nœud).
- **0.108.6 pas construite.** Elle porte le BMCA ombre complet (candidats, `decided_by`), le port qui
  écrit l'horloge, `exchange_age_s` et le repli sur la dernière fenêtre de stats. L'image se construit
  sur le nœud lui-même : à faire sur le prochain.
- Restent à faire sur le nouveau nœud : 24 h en ombre, puis `ptp_bmca=active` et l'essai de bascule
  (second maître : `ptp4l` ou coupure d'un port du commutateur, à choisir).
- Les bancs hors ligne (`tools/bancs/banc_phc_servo/`) ne dépendent d'aucun nœud.
