# Composants tiers

Bobi.Studio est distribué sous **GPL-3.0-or-later** (cf. [`LICENSE`](LICENSE)). Il s'appuie
sur les composants tiers listés ci-dessous, qui restent soumis à **leur propre licence** et
au copyright de leurs auteurs respectifs.

Ce fichier est une aide à la conformité, pas un avis juridique.

---

## Composants intégrés aux images d'exécution

Compilés ou installés dans les images Docker distribuées avec le produit.

| Composant | Version épinglée | Rôle | Licence | Source |
|---|---|---|---|---|
| **MXL SDK** (`libmxl`) | `v1.1.0` | Bus vidéo/audio en mémoire partagée — transport interne | **Apache-2.0** | <https://github.com/dmf-mxl/mxl> |
| **Intel Media Transport Library** (`libmtl`) | `v26.09` (`9762c314`) | Émission/réception ST 2110 en kernel-bypass | **BSD-3-Clause** | <https://github.com/OpenVisualCloud/Media-Transport-Library> |
| **DPDK** | `26.07`, via MTL | Pilotes réseau en espace utilisateur | BSD-3-Clause | <https://www.dpdk.org/> |
| **FFmpeg** | `7:7.1.5` (Debian trixie) | Encodage, décodage, conversion (processus séparé) | **GPL-2.0+** — voir ci-dessous | <https://ffmpeg.org/> |
| **GStreamer** | `1.26.2` / `1.26.3` (Debian trixie) | Pipelines média (player, recorder) — jeux `base`, `good`, `bad`, `ugly`, `libav` | **LGPL-2.0+** pour l'essentiel — voir ci-dessous | <https://gstreamer.freedesktop.org/> |
| **bmx** (BBC, avec libMXF / libMXF++) | `v1.6` | Écriture du MXF « lisible pendant l'enregistrement » du recorder (`raw2bmx`) — image média | **BSD-3-Clause** — texte copié dans l'image (`licenses/BSD-3-Clause-bmx.txt`) | <https://github.com/bbc/bmx> |
| **x264** | `0.164.3108` (Debian trixie) | Encodage H.264 | **GPL-2.0+**, *Copyright 2003-2022 x264 project* | <https://www.videolan.org/developers/x264.html> |
| **x265** | `4.1-2` (Debian trixie) | Encodage H.265 / HEVC | **GPL-2.0+** | <https://www.videolan.org/developers/x265.html> |
| **libsrt** | paquet Debian | Transport SRT | **MPL-2.0** | <https://github.com/Haivision/srt> |
| **libheif** (avec **libde265** et **libaom**) | paquets Debian trixie | Décodage des photos HEIC/HEIF du plugin Images fixes (`heif-dec`, processus séparé) — image compute | **LGPL-3.0+** (libheif, libde265), **BSD-2-Clause** (libaom) | <https://github.com/strukturag/libheif> |
| **CuPy** (`cupy-cuda12x`) | `13.4.1` | Calcul GPU (image `_compute_gpu_runtime`) | **MIT** — ⚠️ voir ci-dessous | <https://github.com/cupy/cupy> |
| **NumPy** | via pip | Calcul numérique dans les scripts de plugin | BSD-3-Clause AND 0BSD AND MIT AND Zlib AND CC0-1.0 | <https://numpy.org/> |

### Mentions à conserver

**Intel Media Transport Library** — BSD-3-Clause, *Copyright (c) 2022, Intel Corporation.*
Cette licence impose de reproduire la mention de copyright, la liste des conditions et
l'avertissement de garantie dans toute redistribution, **source comme binaire**. Le texte
intégral est fourni dans `licenses/BSD-3-Clause-MTL.txt`.

**MXL SDK** — Apache-2.0, *Copyright 2025 Contributors to the Media eXchange Layer project*
(initiative Dynamic Media Facility de l'EBU et de la NABA, <https://github.com/dmf-mxl/mxl>).
Le dépôt suit la convention REUSE et contient également des éléments sous MIT et CC-BY-4.0.

⚠️ **Sources modifiées.** Apache-2.0 §4(b) impose de signaler de façon bien visible les fichiers
que nous modifions. Les images runtime compilent `libmxl` depuis les sources amont **après
application de nos correctifs**, qui sont versionnés et lisibles dans
`plugins/_compute_runtime/patches/` :

| Correctif | Ce qu'il change |
|---|---|
| `mxl-planar-type.patch` | type d'essence planar |
| `mxl-planar-slices.patch` | lecture/écriture par tranches sur le planar |
| `mxl-fabrics-slice-reset.patch` | remise à zéro de tranche dans `libmxl-fabrics` |
| `mxl-fabrics-fence-notification.patch` | `FI_FENCE` sur l'écriture RMA qui porte la notification d'un lot multi-plans dans `libmxl-fabrics` : la cible ne publie plus des tranches dont les octets sont encore en vol |

Aucun autre fichier du SDK n'est modifié. (`mxl-fabrics-debug-log.patch`, présent dans le même
dossier, n'est appliqué par aucune image : c'est un outil de mise au point, il n'est pas distribué.) Le texte intégral de la licence est fourni dans
`licenses/Apache-2.0.txt`, comme l'exige §4(a).

> Le dépôt amont ne contient pas de fichier `NOTICE` (vérifié le 2026-08-30) : l'obligation
> §4(d) est donc sans objet. À reprendre s'il en ajoute un.

### FFmpeg est en GPL, pas en LGPL

FFmpeg est LGPL-2.1+ à la base, mais le paquet Debian utilisé par les images est construit avec
`--enable-gpl --enable-libx264 --enable-libx265`. Il incorpore donc x264 et x265, tous deux en
GPL-2.0+ : **les binaires qui en résultent sont sous GPL-2.0+**, et non LGPL. C'est compatible
avec la GPL-3.0-or-later de Bobi.Studio, et sans effet sur le reste du produit puisque FFmpeg
est invoqué comme **processus séparé**, jamais lié à notre code.

À noter : le paquet est lié à **GnuTLS** et non à OpenSSL, ce qui évite l'incompatibilité
historique entre la licence OpenSSL et la GPL.

### GStreamer : LGPL pour l'essentiel, et un point de vigilance qui n'est pas la licence

L'image média installe `gstreamer1.0-plugins-{base,good,bad,ugly}` et `gstreamer1.0-libav`.
Le relevé des fichiers de copyright Debian donne, en nombre de déclarations :

| Jeu | Composition |
|---|---|
| `base` (1.26.2) | LGPL-2.0+ quasi exclusivement, plus BSD-2/3-clause et domaine public |
| `good` (1.26.2) | LGPL-2.0+ / LGPL-2.1+, 3 fichiers GPL-2.0+ |
| `bad` (1.26.2) | LGPL-2.0+ majoritaire, 8 fichiers GPL-2.0+ et 5 GPL-3.0+ |
| `ugly` (1.26.3) | LGPL-2.0+ majoritaire, 4 fichiers GPL-2.0+ |
| `libav` (1.26.2) | LGPL-2.0+ / LGPL-2.1+ |

Les fragments sous GPL sont **marginaux et périphériques** : scripts de construction
(`ltmain.sh`, outils de couverture), exemples de test, et quelques éléments de niche
(visualiseur *synaesthesia*, client VNC `librfb`, accès conditionnel DVB, `tta`, `mpegpsmux`).
Tous sont en GPL-2.0+ ou GPL-3.0+, donc compatibles avec la GPL-3.0-or-later.

**Le vrai point de vigilance n'est pas la licence : ce sont les brevets.** Debian décrit le jeu
`ugly` comme « des greffons de bonne qualité qui pourraient poser des problèmes de
distribution » — il s'agit de codecs couverts par des brevets logiciels dans certaines
juridictions, indépendamment de leur licence libre. Cela ne concerne pas le droit d'auteur et
n'a aucun effet sur la GPL de Bobi.Studio, mais c'est à évaluer avant toute **distribution
publique d'images binaires**, en particulier hors d'Europe. Le jeu `ugly` peut être retiré de
l'image média s'il n'est pas requis par les pipelines réellement utilisés.

### ⚠️ `libmtl` et DPDK sont modifiés

L'image du moteur ST 2110 applique des **correctifs** à l'Intel Media Transport Library et à
DPDK avant compilation ; ces correctifs sont versionnés dans ce dépôt. La redistribution de
code BSD-3-Clause modifié reste soumise aux obligations de mention ci-dessus.

### ⚠️ CuPy et les bibliothèques CUDA

CuPy lui-même est sous licence MIT, mais les roues `cupy-cuda12x` embarquent des bibliothèques
**CUDA de NVIDIA**, soumises à l'accord de licence propriétaire de NVIDIA et **non** à une
licence libre. L'image GPU ne doit donc pas être redistribuée publiquement sans vérifier les
conditions de redistribution de NVIDIA. Voir <https://docs.nvidia.com/cuda/eula/>.

---

## Composants téléchargés à l'exécution

Non redistribués avec le produit : récupérés depuis leur source officielle au premier lancement.

| Composant | Rôle | Licence | Source |
|---|---|---|---|
| **MediaMTX** | Passerelle WebRTC / RTSP (ingest et lecture WHEP) | **MIT** | <https://github.com/bluenviron/mediamtx> |
| **Kokoro-82M** (poids du modèle) | Synthèse vocale optionnelle (service `tts`, installé à la demande) | **Apache-2.0** | <https://huggingface.co/hexgrad/Kokoro-82M> |
| **kokoro-onnx** | Exécution du modèle Kokoro | **MIT** | <https://github.com/thewh1teagle/kokoro-onnx> |
| **ONNX Runtime** | Inférence du modèle | **MIT** | <https://github.com/microsoft/onnxruntime> |
| **phonemizer** · **espeak-ng** (via espeakng-loader) | Phonétisation du texte | **GPL-3.0** | <https://github.com/bootphon/phonemizer> · <https://github.com/espeak-ng/espeak-ng> |

**Voix française de la synthèse vocale** : la voix `ff_siwis` de Kokoro est entraînée sur la base
*SIWIS French Speech Synthesis Database*, diffusée sous **CC BY 4.0** — attribution (citation
officielle) : Yamagishi, Junichi; Honnet, Pierre-Edouard; Garner, Philip; Lazaridis, Alexandros. (2017).
*The SIWIS French Speech Synthesis Database, 2016* [dataset]. University of Edinburgh. School of
Informatics. The Centre for Speech Technology Research. <https://doi.org/10.7488/ds/1705>. Les voix françaises de Piper ont été écartées : siwis et
upmc y sont affinées depuis une voix anglaise sous licence de RECHERCHE (Lessac / Blizzard 2013), gilles et
les variantes « low » depuis une voix sous CC BY-NC-SA (non commerciale), tom est sous AGPL-3.0.

---

## Outils de construction

Utilisés pour produire les images ; non embarqués dans le produit distribué.

| Composant | Licence | Source |
|---|---|---|
| **vcpkg** | **MIT** | <https://github.com/microsoft/vcpkg> |

---

## Dépendances Python du contrôleur

⚠️ **Ces paquets sont redistribués.** `app/offline_bundle.py` télécharge les roues de
`requirements.txt` dans `vendor/wheels/` pour permettre l'installation sans accès Internet :
le bundle hors-ligne **contient** ces bibliothèques, ainsi que leurs dépendances transitives
(`cffi`, `pycparser`…). Les licences permissives ci-dessous imposent de conserver les mentions
de copyright et le texte de licence — ils sont présents dans les métadonnées de chaque roue
(`*.dist-info/`), qu'il ne faut donc pas dépouiller.

Licences relevées sur les versions effectivement installées :

| Paquet | Version | Licence |
|---|---|---|
| blinker | 1.9.0 | MIT |
| certifi | 2026.5.20 | MPL-2.0 |
| cffi | 2.0.0 | MIT |
| charset-normalizer | 3.4.7 | MIT |
| cheroot | 11.1.2 | BSD-3-Clause |
| click | 8.4.1 | BSD-3-Clause |
| cryptography | 49.0.0 | Apache-2.0 OR BSD-3-Clause |
| Flask | 3.1.3 | BSD-3-Clause |
| idna | 3.16 | BSD-3-Clause |
| ifaddr | 0.2.0 | MIT |
| itsdangerous | 2.2.0 | BSD-3-Clause |
| jaraco.functools | 4.6.0 | MIT |
| Jinja2 | 3.1.6 | BSD-3-Clause |
| jsonschema | 4.26.0 | MIT |
| Markdown | 3.10.2 | BSD-3-Clause |
| MarkupSafe | 3.0.3 | BSD-3-Clause |
| more-itertools | 11.1.0 | MIT |
| numpy | 2.4.6 | BSD-3-Clause AND 0BSD AND MIT AND Zlib AND CC0-1.0 |
| Pillow | 12.2.0 | MIT-CMU |
| pyasn1 | 0.6.4 | BSD-2-Clause |
| pycparser | 3.0 | BSD-3-Clause |
| pysnmp | 7.1.29 | BSD-2-Clause |
| PyYAML | 6.0.3 | MIT |
| requests | 2.34.2 | Apache-2.0 |
| urllib3 | 2.7.0 | MIT |
| waitress | 3.0.2 | ZPL-2.1 |
| Werkzeug | 3.1.8 | BSD-3-Clause |
| **zeroconf** | 0.149.16 | **LGPL-2.1-or-later** |

`zeroconf` est la seule dépendance Python sous copyleft. Compatible avec la GPL-3.0, mais si
elle venait à être liée statiquement ou modifiée, les obligations de la LGPL s'appliqueraient
séparément.

---

## Spécifications et modèles AMWA NMOS

L'implémentation NMOS s'appuie sur les spécifications **AMWA** (IS-04, IS-05, IS-12, IS-14,
MS-05-02, BCP-002, BCP-004-01, BCP-007-03, BCP-008), publiées par l'Advanced Media Workflow
Association sous **Apache-2.0**. Les modèles de données et les schémas JSON vendorisés dans
`services/nmos/nc_models/` (dont `nc_models/schemas/`) sont repris **verbatim** et conservent
leurs mentions de copyright d'origine ; le commit amont exact de chacun est inscrit dans
`services/nmos/nc_models/NOTICE`. Voir <https://specs.amwa.tv/nmos/>.

## Interfaces de plugins audio : LV2, CLAP, VST3

L'hôte de plugins tiers de la console audio (`plugins/audio_console/host`, Rust) charge des plugins
**LV2**, **CLAP** et **VST3**. **Aucun plugin n'est livré** avec le produit : l'exploitant les installe
lui-même (Réglages › Plugins audio). Aucun SDK n'est lié ni copié : les structures, tables de fonctions
et identifiants d'interface nécessaires sont réécrits à la main dans `host/src/clap.rs` et
`host/src/vst3.rs` à partir des en-têtes publiés, ce qui reste une reprise partielle de leur contenu —
d'où les avis ci-dessous, à conserver.

| Interface | Version de référence | Licence | Source |
|---|---|---|---|
| **LV2** (spécification, via `liblilv` chargée à l'exécution) | 1.18 | **ISC** | <https://lv2plug.in/> |
| **CLAP** (en-têtes C) | 1.2.x | **MIT**, *Copyright (c) 2021 Alexandre BIQUE* — texte : `licenses/MIT-CLAP.txt` | <https://github.com/free-audio/clap> |
| **VST 3** (`pluginterfaces` du VST SDK) | 3.8.0 | **MIT**, *Copyright (c) 2025, Steinberg Media Technologies GmbH* — texte : `licenses/MIT-VST3-SDK.txt` | <https://github.com/steinbergmedia/vst3sdk> |

**VST 3 sous MIT.** Vérifié à la source le 2026-10-18 : le fichier `LICENSE.txt` de l'étiquette
`v3.8.0_build_66` du dépôt `steinbergmedia/vst3sdk` est la licence MIT ci-dessus (la branche principale
porte aujourd'hui « Copyright (c) 2026 »), et le `README.md` précise que les licences GPLv3 et
propriétaire Steinberg « ne sont plus disponibles ». Annonce de Steinberg sur son forum : 21 octobre 2025
(« VST 3 is now open source, released under the MIT license »). L'ancienne « Steinberg VST3 usage
agreement » n'est donc plus requise. Obligation de la MIT : reproduire l'avis de copyright et de licence
dans toute copie ou partie substantielle — fait ici et en tête des deux fichiers sources.

**Marque VST.** « VST » est une marque de Steinberg Media Technologies GmbH. Selon le `README.md` du SDK
(« Trademark and Logo Usage »), l'usage de la marque et du logo est **facultatif** sous la MIT mais, s'il
a lieu, doit suivre les *Steinberg VST Usage Guidelines* ; il est interdit de mettre « VST » dans un nom
de société ou de produit. Le produit **nomme seulement le format** (« VST3 », en texte, dans le sélecteur
de plugins et la bibliothèque, comme « LV2 » et « CLAP ») : aucun logo, aucune mention « VST » dans un
nom de produit ou de module. Toute évolution qui afficherait le logo « VST Compatible » devra suivre les
directives de Steinberg.

**Les plugins eux-mêmes** gardent leur propre licence (GPL, LGPL, MIT, propriétaire…) ; ils tournent
dans un processus séparé et confiné, jamais liés au code du produit.

---

## En-têtes tiers versionnés dans le dépôt

Comme le micrologiciel ci-dessous, ces fichiers sont **versionnés dans le dépôt** et non
construits dans une image.

| Composant | Version | Rôle | Licence |
|---|---|---|---|
| **Blackmagic DeckLink SDK** (en-têtes) | `12.2.2` | Déclarations de l'API DeckLink, nécessaires pour compiler la sonde d'énumération SDI (`plugins/decklink_io/decklink_sdk/`). Repris de la source Debian `gst-plugins-bad1.0` 1.26.2 (`sys/decklink/linux/`), composant `main`. | **Licence Blackmagic Design** — voir ci-dessous |

### La licence autorise cette redistribution, sous condition

Le bloc `-LICENSE-START-` en tête de chaque fichier accorde le droit d'utiliser, reproduire,
distribuer et sous-licencier, ainsi que de préparer des travaux dérivés — selon l'EULA du SDK si
les fichiers viennent de Blackmagic, ou **selon les termes notifiés par le tiers** s'ils viennent
d'ailleurs, ce qui est notre cas (Debian). C'est à ce titre que Debian les publie dans `main`.

La condition à tenir est simple et **doit être respectée** : les mentions de copyright et le
bloc de licence entier sont conservés en tête de chaque fichier. **Ne pas éditer ces fichiers.**

**Correctif du pilote sous PREEMPT_RT** (`node_agent/host_drivers/patches/`) : un patch de
`bmio_client.h`, fichier du pilote placé sous la même licence permissive de Blackmagic Design.
Le patch porte la mention de copyright et le bloc de licence entier, comme elle l'exige. Ni le
pilote, ni sa partie précompilée, ni un module compilé ne sont fournis.

⚠️ Le **pilote** Desktop Video, lui, n'est pas redistribuable et n'est embarqué nulle part : il
s'installe à la main sur le nœud (cf. `docs/chantiers/DECKLINK.md`, §5). Seuls les en-têtes sont ici.

### Marques Blackmagic

**« DeckLink » est une marque de Blackmagic Design Pty. Ltd.** L'EULA du SDK définit les *Marks*
largement (clause 6.3) : toute marque de Blackmagic ou de ses affiliés, « including but not limited
to » DeckLink, Multibridge, Intensity, HDLink, Videohub, UltraScope. « Blackmagic » lui-même en fait
donc partie. ⚠ Contrairement aux clauses 1, 4.3, 4.4, 5, 7 et 8, **la clause 6 n'est pas dans la liste
d'exclusions de la clause 0.1** : elle s'applique pleinement, y compris pour qui ne redistribue que
les en-têtes.

**Ce que la clause 6 autorise.** 6.1 interdit d'adopter ou d'utiliser une marque, une marque de service
ou un nom commercial qui *inclut* une Marque, ou qui prête à confusion avec elle — et cette interdiction
**survit à la fin du contrat**. 6.2 autorise deux désignations, et seulement elles, **pendant la durée du
contrat** : « XXX compatible with Blackmagic Design YYY » et « XXX for Blackmagic Design YYY », où XXX
est notre nom de produit et YYY le leur. Cette autorisation est **révocable** : Blackmagic peut, à sa
seule discrétion, juger un produit non compatible et exiger qu'on cesse d'employer la Marque dessus.

**Ce que le produit fait.** Le libellé présenté à l'exploitant emploie la forme 6.2. Partout ailleurs,
la Marque n'apparaît qu'en **texte descriptif** — pour dire quel matériel un composant pilote, quelle
carte un nœud porte, quel pilote hôte s'installe — jamais comme nom de notre produit, et **sans aucun
logo**.

**Les identifiants techniques l'emploient nominativement, et c'est un choix consigné.** Le type de
plugin `decklink_io`, son dépôt `bobistudio-plugin-decklink_io`, la capacité de nœud `decklink`, le
pilote hôte `blackmagic.py` et l'image `bobi-decklink` nomment la Marque. Ce n'est pas un nom commercial
adopté pour notre produit — qui s'appelle Bobi.Studio — mais un identifiant qui dit, de façon vraie et
vérifiable, quel matériel le composant pilote.

⚠ **Cette distinction entre identifiant technique et nom commercial n'a pas été validée par un conseil
juridique.** Elle doit l'être **avant** que le dépôt du plugin passe en public : 6.2 est révocable et 6.1
survit à la résiliation, donc la Marque ne doit pas être porteuse là où elle coûte cher à retirer — un
libellé se change en une ligne, un identifiant de type publié et un nom de dépôt public, non. Le point à
trancher en priorité est **`bobi-decklink`** : c'est la seule de ces chaînes qui soude notre marque à la
leur, et donc celle qui ressemble le plus à un nom composite adopté.

**Pourquoi la règle diffère de celle de VST, plus haut.** Là, l'interdiction de mettre la marque dans un
nom de produit **ou de module** vient des *Steinberg VST Usage Guidelines*, qui visent explicitement les
noms de module. Ici, la clause 6.1 vise l'adoption d'une marque ou d'un nom commercial. Les deux
paragraphes ne se contredisent pas : ils appliquent deux textes différents.

## Micrologiciel redistribué dans le dépôt

Contrairement à tout ce qui précède, ce fichier est **versionné dans le dépôt lui-même**
(`node_agent/firmware/ice/`), pas construit dans une image ni téléchargé à l'exécution.

| Composant | Version | Rôle | Licence |
|---|---|---|---|
| **Intel Ethernet 800 Series DDP** (`ice_comms-1.3.63.0.pkg`) | `1.3.63.0` | Profil *Dynamic Device Personalization* chargé par le pilote noyau `ice` dans une NIC Intel E810. Sans lui, la carte démarre en **Safe Mode** : pas d'horodatage PTP matériel, pas de *steering* des flux ST 2110. | **Licence propriétaire Intel** — voir ci-dessous |

### ⚠️ Ce fichier n'est PAS sous GPL-3.0

Il est couvert par sa **propre licence**, reproduite intégralement dans
`licenses/Intel-DDP-800-series.txt` et à côté du fichier lui-même
(`node_agent/firmware/ice/Intel_800_series_market_segment_DDP_license.txt`).

*Copyright (c) 2020 Intel Corporation.*

Elle autorise la redistribution **sous forme binaire, sans modification**, à la seule condition
d'être utilisée **avec des produits Intel** — ce qui est le cas ici : le profil ne se charge que
dans une NIC de la série 800. Elle exige en contrepartie que la mention de copyright et
l'avertissement de garantie soient reproduits dans la documentation accompagnant la distribution
— c'est l'objet de cette section. Elle **interdit** la rétro-ingénierie, la décompilation et le
désassemblage, et ne concède **aucun droit sur le matériel**.

Le fichier est distribué **tel qu'Intel le publie** : il n'a jamais été modifié.

**Pourquoi c'est licite dans un dépôt GPL-3.0** : il s'agit d'une *agrégation simple* au sens de
l'article 5 de la GPL. Ce micrologiciel n'est lié à aucun de nos programmes ; il est transmis
tel quel au matériel par le pilote `ice` du noyau. C'est la même construction que celle retenue
par Debian (`non-free-firmware`) et par `linux-firmware`. En revanche, il ne pourrait pas être
*intégré* à un programme sous GPL — d'où cette section séparée plutôt qu'une ligne dans le
tableau du haut.

**AVERTISSEMENT DE GARANTIE.** Ce logiciel est fourni par les détenteurs du copyright et les
contributeurs « EN L'ÉTAT », et toute garantie expresse ou implicite, y compris, sans s'y
limiter, les garanties implicites de qualité marchande et d'adéquation à un usage particulier,
est exclue. En aucun cas le détenteur du copyright ou les contributeurs ne sauraient être tenus
responsables d'un dommage direct, indirect, accessoire, spécial, exemplaire ou consécutif
(y compris, sans s'y limiter, la fourniture de biens ou services de substitution, la perte
d'usage, de données ou de profits, ou l'interruption d'activité), quelle qu'en soit la cause.
*(Le texte anglais faisant foi figure dans `licenses/Intel-DDP-800-series.txt`.)*

## Compatibilité des licences

Toutes les licences libres listées ci-dessus (Apache-2.0, BSD, MIT, MPL-2.0, LGPL, ZPL,
GPL-2.0+) sont compatibles avec une distribution sous **GPL-3.0-or-later**.

Apache-2.0 — la licence du SDK MXL et des spécifications AMWA, c'est-à-dire le cœur du
produit — est compatible avec la GPLv3 mais **incompatible avec la GPLv2 seule**. Le choix de
la version 3 n'est donc pas indifférent : il ne peut pas être rétrogradé sans revoir
entièrement cet inventaire.

Deux réserves, toutes deux hors du champ de la GPL et signalées comme telles :

- les **bibliothèques CUDA de NVIDIA** dans l'image GPU (cf. plus haut), qui ne sont pas libres ;
- le **micrologiciel DDP d'Intel** versionné dans le dépôt (section précédente), sous licence
  propriétaire, présent par *agrégation simple* au sens de l'article 5 de la GPL.

Aucun des deux n'est lié à nos programmes, et aucun ne peut être relicencié sous GPL.

## Signaler un oubli

Un composant manquant ou une licence mal attribuée dans ce fichier est un bug. Merci d'ouvrir
une issue.
