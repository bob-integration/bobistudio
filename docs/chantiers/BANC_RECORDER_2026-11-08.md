# Banc recorder — HP Z8, 07-08/11/2026

Demande de la session Médias : quels profils d'enregistrement tiennent sur des cœurs partagés,
et lesquels exigent des cœurs dédiés. Mesuré sur la Z8 (tout-en-un, 52 fils, Debian 13), recorder
0.27.5 (compteur `late_reads`), source = player « banc-mire » en boucle.

## Méthode

- Un cas = un enregistrement de 10 min (≈ 30 200 trames à 50 i/s), relevé toutes les 30 s
  (`video_repeated`, `late_reads`, `dropped_frames`, latence de capture), puis `ffprobe
  -count_packets` du fichier et décodage de 2 s à 5, 300 et 590 s. Fichier supprimé ensuite.
- Niveaux : **dédié N** = N cœurs réservés par `core_pool` ; **partagé** = pool commun
  (`cpu_weight normal`), soit 17 fils au moment des cas partagés
  (`11-12,14,20-24,26,37-38,40,46-50`).
- Source : clip ProRes 4444 1080p50 pour les formats HD (mis à l'échelle par le player), clip
  natif 2160p50 généré pour l'UHD. 1080i50 = 25 i/s, `interlaced_tff`.
- Validité : un cas ne compte que si la mire livre 50 images fraîches par seconde (25 en 1080i50)
  au début ET à la fin. Sinon il est marqué « source dégradée ».
- Les sondes du banc tournent sous `taskset -c 21-24,47-50 nice -n 19`, hors des cœurs de la
  console son (9, 35).

## Résultats

`drop` = trames jetées par le recorder ; `rép.` = trames répétées (trou de la source) ;
`trames fichier` = paquets vidéo comptés par ffprobe.

### 1080p50

| Profil | Niveau | drop | rép. | trames fichier | CPU moyen | Verdict |
|---|---|---|---|---|---|---|
| proxy | dédié 4 | 0 | 0 | 30 213 | 135 % | OK |
| mezzanine | dédié 4 | 0 | 0 | 30 214 | 108 % | OK |
| prores_hq | dédié 4 | 0 | 0 | 30 213 | 172 % | OK |
| dnxhd_hq | dédié 4 | 0 | 0 | 30 213 | 74 % | OK |
| dnxhd_hqx | dédié 4 | 0 | 0 | 30 211 | 180 % | OK |
| prores_hq | dédié 1 | **11 210** | 0 | 19 001 (380 s) | 101 % | ✗ |
| mezzanine | dédié 1 | **558** | 0 | 29 652 | 101 % | ✗ |
| prores_hq | partagé | 0 | 0 | 30 212 | 190 % | OK |
| mezzanine | partagé | 0 | 0 | 30 212 | 118 % | OK |
| prores_hq ×2 | partagé | 0 / 0 | 0 | 30 217 / 30 222 | ≈ 200 % chacun | OK |
| prores_hq ×4 | partagé | 0 ×4 | 0 | 30 226 à 30 240 | ≈ 220 % chacun | OK |

### 1080i50 (dédié 4)

| Profil | drop | trames fichier | Verdict |
|---|---|---|---|
| proxy | 0 | 15 108 | OK |
| mezzanine | 0 | 15 107 | OK |
| prores_hq | 0 | 15 083 | OK |
| dnxhd_hq | 123 | — fichier illisible | ✗ combinaison refusée par l'encodeur |
| dnxhd_hqx | 123 | — fichier illisible | ✗ combinaison refusée par l'encodeur |

### 720p50 (dédié 4)

| Profil | drop | trames fichier | Verdict |
|---|---|---|---|
| proxy | 0 | 30 212 | OK |
| mezzanine | 0 | 30 213 | OK |
| prores_hq | 0 | 30 198 | OK |
| dnxhd_hq | 214 | — fichier illisible | ✗ combinaison refusée par l'encodeur |
| dnxhd_hqx | 0 | 30 200 | OK |

### 2160p50 natif (mémoire du recorder portée à 6 Gio)

| Profil | Niveau | drop | rép. | trames fichier | CPU moyen | Pic anon | Verdict |
|---|---|---|---|---|---|---|---|
| prores_hq | partagé | 0 | 0 | 30 215 | 1 111 % | — | OK, mais source dégradée (mire 50 → 40) |
| mezzanine | partagé | 0 | 4 | 30 217 | 778 % | — | OK, mais source dégradée (mire 50 → 37) |
| prores_hq | dédié 1 | **26 894** | 4 | — illisible | 100 % | — | ✗ |
| prores_hq | dédié 1, mire 5 cœurs | **26 988** | 0 | — illisible | 101 % | 2 532 Mio | ✗ |
| mezzanine | dédié 1, mire 5 cœurs | **26 251** | 0 | — illisible | 101 % | 3 005 Mio | ✗ |
| proxy | dédié 4, mire 5 cœurs | **13 863** | 1 | 16 335 (327 s) | 350 % | 4 037 Mio | ✗ |
| mezzanine | dédié 4, mire 5 cœurs | **13 261** | 1 | 16 938 (339 s) | 375 % | 4 794 Mio | ✗ |
| prores_hq | dédié 4, mire 5 cœurs | **16 298** | 0 | 13 901 (278 s) | 398 % | 4 970 Mio | ✗ |
| dnxhd_hq | dédié 4, mire 5 cœurs | 468 | 0 | — illisible | — | 3 610 Mio | ✗ combinaison refusée par l'encodeur |
| dnxhd_hqx | dédié 4, mire 5 cœurs | **19 854** | 0 | 10 345 (207 s) | 362 % | 5 944 Mio | ✗ |

Le premier passage 2160p50 (source 1080p50 mise à l'échelle par le player, recorder à 2 Gio) est
**invalide** et n'apparaît pas ici : la mire ne livrait que 26 à 31 images fraîches par seconde, et
le recorder a été tué par l'OOM (cf. anomalies).

## Conclusions par profil

- **HD (1080p50, 1080i50, 720p50) : les cœurs partagés suffisent** pour proxy, mezzanine et
  prores_hq, y compris quatre prores_hq 1080p50 simultanés (≈ 2,2 cœurs chacun). Un seul cœur
  dédié ne suffit pas : prores_hq jette 37 % des trames, mezzanine 2 %.
- **Dédié 4 tient tous les profils HD** qui démarrent. Le coût mesuré va de 0,5 cœur (mezzanine
  720p50) à 1,8 cœur (dnxhd_hqx 1080p50).
- **UHD 2160p50 : 4 cœurs dédiés ne suffisent pour AUCUN profil.** prores_hq consomme ≈ 11 cœurs,
  mezzanine ≈ 8. Seul le pool partagé (17 fils) a tenu, et encore avec une mire qui fléchit. Il
  faut soit un profil de ressources UHD (≥ 12 cœurs dédiés), soit annoncer l'UHD comme non tenu.
- **dnxhd_hq ne marche qu'en 1080p** (comme le dit le commentaire du profil), et **dnxhd_hqx ne
  marche pas en entrelacé**. L'interface les propose pourtant pour tous les formats.

## Anomalies relevées

Demandées par la session Médias : fichiers illisibles, désynchronisation A/V, plantages.

1. **Le recorder lance une combinaison que l'encodeur refuse, puis produit un fichier illisible.**
   dnxhd_hq en 1080i50, 720p50 et 2160p50, et dnxhd_hqx en 1080i50 : ffmpeg répond
   `video parameters incompatible with DNxHD` (code -22), le recorder reste « bloqué 10 s sur le
   tube vidéo », tue ffmpeg (code -9), et laisse un `.mov` sans index (`moov atom not found`).
   L'erreur remonte dans `record_error` ; il manque un refus AVANT de démarrer.
2. **Fichier illisible SANS aucune erreur** : les trois cas 2160p50 en dédié 1 se terminent avec
   `record_error` vide et un `.mov` sans index (2,8 à 2,9 Go). Cause probable : l'encodeur, très en
   retard, n'a pas fini dans les 30 + 10 s de `_finish_ffmpeg` et a été tué. Non vérifié : les
   journaux du conteneur ont été perdus à sa recréation (passage à 2 Gio). C'est un **échec
   silencieux** : l'opérateur croit avoir un fichier.
3. **`fps` affiche 50 alors que 89 % des trames sont jetées** (2160p50, dédié 1). Le seul témoin
   juste est `dropped_frames`.
4. **OOM à 2 Gio en UHD** : #238 tué par le noyau le 08/11 à 10:11:19. Avec 6 Gio, `memory.peak`
   atteint la limite à chaque cas UHD sans OOM : le cache de pages du fichier écrit compte dans la
   limite. La part anonyme croît avec le retard de l'encodeur (2,5 Gio en dédié 1, jusqu'à
   5,9 Gio en dnxhd_hqx dédié 4) : à 6 Gio, le dernier cas est passé à 200 Mio de l'OOM.
   En HD, la part anonyme reste sous 0,8 Gio, mais la limite de 2 Gio est atteinte aussi (cache).
5. **Câblage perdu après le redémarrage automatique** consécutif à l'OOM : le conteneur repart
   sans entrée vidéo, alors que la base garde `video_shm=banc-mire`.
6. **Boucle à 813 i/s sur une source morte** : sans signal sur l'entrée DeckLink (aucun signal
   depuis le 06/11 17:05), un enregistrement de 60 s a produit 188 s de fichier (52 352 répétées,
   42 948 jetées). `sess.k0 = h+1` part d'une tête vieille de 39 h et n'est jamais ramené à
   l'instant présent.
7. **Pool partagé réduit à un fil** avant le banc : avec `pin_reserve_physical=1`, chaque cœur
   dédié réserve aussi son frère HT, et le pool commun n'était plus que le fil 26. Les nouveaux
   conteneurs partagés recevaient le cpuset `26`. Il a fallu supprimer le multiview #219 et
   libérer les deux pyramides pour mesurer.
8. **Alerte « cadence NON TENUE … cause non identifiée »** levée 60 s après chaque arrêt du
   recorder entre deux cas (12:06, 12:41, 14:27) : un recorder ARRÊTÉ est pris pour un recorder
   qui ne tient pas sa cadence.
9. **Désynchronisation A/V** : aucune mesurée. `audio_silence_ms` est resté à 0 dans tous les cas
   valides, et l'écart de durée audio/vidéo vaut 0 ms dans tous les fichiers lisibles, y compris
   ceux qui jettent des trames (l'audio est raccourci d'autant : la synchro tient, la durée non).
10. **Incident de banc** (pas du produit) : le pilote du banc a planté à la reprise d'un SIGSTOP ;
    les cas 720p50 prores_hq / dnxhd_hq / dnxhd_hqx ont été refaits en fin de banc.

## État remis

Conteneurs de banc #238 à #242 détruits, fichiers de banc et clip 2160p50 supprimés.
Pyramides #224 et #225 rendues aux cœurs dédiés (4 et 3 cœurs ; les numéros de CPU diffèrent de
ceux d'avant, choisis par `core_pool`). Leur niveau est désormais un réglage propre au conteneur
(`dedicated`) au lieu du défaut du manifeste, qui vaut la même chose. #227 inchangé (0.27.5,
cœur 13). Le multiview #219, supprimé pendant le banc, n'est pas recréé.
