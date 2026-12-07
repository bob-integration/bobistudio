# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
# Auteur : Cyril Mazouer, pour le compte de BOBI SAS
# Distribué sous licence GNU GPL v3 (ou ultérieure) ; voir le fichier LICENSE.

"""Images runtime Docker (build SUR L'HÔTE via ssh + report dans les nœuds).

Même logique que les autres actions Local (ptp4l, prép MTL) : ça s'exécute sur l'HÔTE
(settings.proxmox_host), PAS sur la VM orchestrateur (qui n'a pas Docker). Le repo n'étant pas
sur l'hôte, on STREAME un contexte de build minimal (staging) en tar.gz via stdin ssh.

DEUX régimes de build, à ne pas confondre :
  · images PARTAGÉES (compute/media/webrtc) : build UNE fois sur l'hôte de build global (réglage
    `image_build_node`, cf. `_build_target`) puis DISTRIBUTION des bits aux nœuds (`_distribute_image`) ;
  · images `node_only` (mtl, compute-gpu) : jamais distribuées → construites SUR CHAQUE NŒUD qui en
    a besoin, déduit de la CAPACITÉ requise (`_image_target_nodes` / `_build_node_only_worker`), en
    ignorant le réglage global. Le champ de version `nodes.<field>` n'est écrit que sur un nœud où
    l'image est réellement présente (sinon on annonce « à jour » une image inexistante).
`stage` = (chemin repo, chemin dans le contexte) ; le Dockerfile est toujours stagé en "Dockerfile".

Module FONDATION du domaine nœuds/cluster : `nodes.py`, `enrollment.py` en dépendent
(_IMAGES, _image_tag, _repo_root, _stage_tar, _img_lock, _node_img_build, _image_present…)."""

import logging
import os
import re
import subprocess
import threading

from flask import jsonify, request

from . import bp
from ..auth import require_perm
from ..addressing import primary_host as _primary_host
from ..database import (db_get_node, db_get_nodes, db_get_node_by_host, db_update_node,
                        db_add_alert)

# Conformité de redistribution : Apache-2.0 §4(a) et BSD-3-Clause exigent qu'une COPIE du texte
# de licence accompagne le BINAIRE redistribué. Les images embarquent libmxl et libmtl, donc
# elles doivent embarquer les licences. Cf. licenses/README.md et THIRD-PARTY-NOTICES.md.
_LICENCES = [("licenses/README.md", "licenses/README.md"),
             ("licenses/Apache-2.0.txt", "licenses/Apache-2.0.txt"),
             ("licenses/BSD-3-Clause-MTL.txt", "licenses/BSD-3-Clause-MTL.txt"),
             ("THIRD-PARTY-NOTICES.md", "THIRD-PARTY-NOTICES.md")]

_AGENT = ("script_templates/agent.py", "script_templates/agent.py")
# bobimxl : binding ctypes libmxl, COPY-é dans l'image compute (chantier MXL Phase 0).
_BOBIMXL = ("script_templates/bobimxl.py", "script_templates/bobimxl.py")
# Patch libmxl (type vidéo planar) appliqué dans le builder de l'image compute (Phase 1).
_PLANAR_PATCH = ("plugins/_compute_runtime/patches/mxl-planar-type.patch",
                 "plugins/_compute_runtime/patches/mxl-planar-type.patch")
# Patch libmxl (grain planar en N tranches — slice_height du flowDef → commit progressif, latence
# sous-trame). Appliqué APRÈS mxl-planar-type dans les Dockerfiles compute/media/mtl (chantier slice).
_PLANAR_SLICES_PATCH = ("plugins/_compute_runtime/patches/mxl-planar-slices.patch",
                        "plugins/_compute_runtime/patches/mxl-planar-slices.patch")
# Patch mxl-fabrics : le curseur de tranche n'était pas réinitialisé au changement de grain dans
# l'initiateur → les premières tranches du grain suivant n'étaient jamais transférées, et la cible
# committait quand même le grain comme complet. Bandes venant d'une autre trame sur toute réplique
# de flux TRANCHÉ. Appliqué dans le builder MXL de l'image mtl (cf. MXL_FABRICS_SLICE_CORRUPTION).
_FABRICS_SLICE_PATCH = ("plugins/_compute_runtime/patches/mxl-fabrics-slice-reset.patch",
                        "plugins/_compute_runtime/patches/mxl-fabrics-slice-reset.patch")
# Patch mxl-fabrics : FI_FENCE sur l'écriture qui porte la donnée immédiate d'un lot MULTI-PLANS.
# Rien n'ordonne les écritures RMA (aucun FI_ORDER_WAW demandé) → la notification pouvait précéder
# la charge utile qu'elle annonce, et la cible publiait des tranches encore en vol. SECONDE cause.
_FABRICS_FENCE_PATCH = ("plugins/_compute_runtime/patches/mxl-fabrics-fence-notification.patch",
                        "plugins/_compute_runtime/patches/mxl-fabrics-fence-notification.patch")
# Patch mxl-fabrics-demo: `--fabrics-options` JSON (cqDepth, MXL #736) handed to the initiator and
# target setup — upstream passes nullptr. Compute and media images only (they run the RDMA links).
_FABRICS_DEMO_OPTS_PATCH = ("plugins/_compute_runtime/patches/mxl-fabrics-demo-options.patch",
                            "plugins/_compute_runtime/patches/mxl-fabrics-demo-options.patch")
# Patch libmxl-fabrics: the audio bounce buffer registered as ONE memory region per target (session
# RDMA, 2026-11-30). Compute image only. Both ends of a link must carry it.
_FABRICS_AUDIO_ONE_MR_PATCH = ("plugins/_compute_runtime/patches/mxl-fabrics-audio-one-mr.patch",
                               "plugins/_compute_runtime/patches/mxl-fabrics-audio-one-mr.patch")
# RDMA replication daemon sources (CMake project), COPY-ed whole into the mxl-builder stage of
# the compute image. Without this entry the COPY fails (cf. _NTCOPY).
_RDMAD = ("plugins/_compute_runtime/rdmad", "plugins/_compute_runtime/rdmad")
# Convertisseur v210↔planar (C auto-vectorisé) compilé dans l'étage v210-builder de l'image
# compute → libbobi_v210.so (+ variante AVX2), chargée par bobimxl (chantier interop MXL).
_V210_CONV = ("script_templates/v210convert.c", "script_templates/v210convert.c")
# Kernel compose multiview fusionné (blend/blend_pre/place en 1 passe, chantier fusion numpy→C)
# compilé dans le même étage v210-builder → libbobi_mvk.so (+ variante AVX2), chargé par bobimxl.
_MVK = ("script_templates/mvcompose.c", "script_templates/mvcompose.c")
# Copie non temporelle (chantier « 80 % du coût d'un producteur = déplacement de données ») :
# écrit le grain sans lire d'abord la ligne de cache qu'on écrase (pas de read-for-ownership).
# Compilé en x86-64-v2 dans les DEUX images (compute ET média) → doit figurer dans les deux
# contextes de build, sinon le COPY échoue et l'image entière ne se construit plus.
_NTCOPY = ("script_templates/ntcopy.c", "script_templates/ntcopy.c")
# Kernel CUDA du split (chantier GPU) : source .cu COPY-ée telle quelle dans l'image GPU, compilée
# à chaud côté conteneur. Le plugin `split` la lit à côté de bobimxl (cf. plugins/split/script.py).
# ⚠ Elle DOIT figurer dans le staging de `compute-gpu` : ce contexte ne contenait que le Dockerfile
# (« le reste vient de l'image de base »), et le COPY ajouté au Dockerfile a rendu l'image
# inconstruisible — le contexte n'a pas de dossier script_templates, donc `lstat` échoue au
# calcul de la clé de cache, sans que rien ne désigne la cause. Même piège que _NTCOPY plus haut.
# Noyaux de mesure du plugin `scope` (waveform, vecteur-scope, extrêmes), compilés dans le même
# étage v210-builder → libbobi_scope.so (+ variante AVX2), chargés par bobimxl.charger_noyau().
_SCOPEK = ("script_templates/scopekernel.c", "script_templates/scopekernel.c")
# Noyau du plugin Images fixes (RGBA → Fill/Key planar, 2026-11-15) : même étage, libbobi_stills.so.
_STILLSK = ("script_templates/stillskernel.c", "script_templates/stillskernel.c")
_SPLIT_GPU = ("script_templates/split_gpu.cu", "script_templates/split_gpu.cu")
# Chemin de données du plugin decklink_io. ⚠ CES CHEMINS NE SONT PLUS DANS LA LISTE DE L'IMAGE
# COMPUTE (2026-11-01) : ils alimentent l'image `decklink` seule. Les y remettre rendrait de
# nouveau le SOCLE PARTAGÉ inconstruisible chez qui n'a pas ce plugin — `_stage_tar` lève dès
# qu'un seul chemin manque, et le dépôt public publie la recette sans le sous-module privé
# (défaut signalé de l'extérieur le 2026-09-23 : aucune image, donc aucun produit).
# Les en-têtes du SDK sont un DOSSIER : le garde-fou de COPY ci-dessous les vérifie comme tel.
_DECKLINK = [("plugins/decklink_io/decklink_sdk", "plugins/decklink_io/decklink_sdk"),
             ("plugins/decklink_io/anc_rfc8331.h", "plugins/decklink_io/anc_rfc8331.h"),
             ("plugins/decklink_io/decklink_rx.cpp", "plugins/decklink_io/decklink_rx.cpp"),
             ("plugins/decklink_io/decklink_tx.cpp", "plugins/decklink_io/decklink_tx.cpp"),
             # La sonde : l'inventaire de la carte se lit depuis le CONTENEUR (seul à avoir
             # les périphériques montés), jamais depuis le contrôleur.
             ("plugins/decklink_io/tools/probe/decklink_probe.cpp",
              "plugins/decklink_io/tools/probe/decklink_probe.cpp"),
             # Outil de profil : le changement de profil se fait depuis l'interface, donc le
             # binaire doit être dans l'image — pas seulement sur le poste d'un développeur.
             ("plugins/decklink_io/tools/profile/decklink_profile.cpp",
              "plugins/decklink_io/tools/profile/decklink_profile.cpp")]
# Plugin GStreamer du player natif (Rust) : le dossier de la crate, COPY-é dans l'étage
# playout-builder de l'image média. Sans cette entrée, le COPY échoue (cf. _NTCOPY).
_PLAYOUT = ("plugins/_media_runtime/gst-bobimxl", "plugins/_media_runtime/gst-bobimxl")
_IMAGES = {
    "compute": {"label": "bobi-compute (calcul)", "meta": "plugins/_compute_runtime/meta.json",
                "prefix": "bobi-compute", "field": "compute_image",
                "stage": [("plugins/_compute_runtime/Dockerfile", "Dockerfile"), _AGENT, _BOBIMXL,
                          _PLANAR_PATCH, _PLANAR_SLICES_PATCH, _FABRICS_SLICE_PATCH, _FABRICS_FENCE_PATCH, _FABRICS_DEMO_OPTS_PATCH, _FABRICS_AUDIO_ONE_MR_PATCH, _RDMAD, _V210_CONV, _MVK, _NTCOPY, _SCOPEK, _STILLSK]
                         + _LICENCES},
    # Variante GPU/NVIDIA de l'image compute : fine couche FROM bobi-compute:<ver> + cupy[ctk]
    # (cf. plugins/_compute_gpu_runtime/Dockerfile). node_only = buildée SUR le nœud GPU (image
    # CUDA lourde, locale, pas de push flotte — comme bobi-mtl). Le FROM résout l'image compute
    # présente sur le nœud → stage = Dockerfile seul (agent/bobimxl/libmxl viennent du base).
    "compute-gpu": {"label": "bobi-compute-gpu (calcul GPU/NVIDIA)",
                    "meta": "plugins/_compute_gpu_runtime/meta.json",
                    "prefix": "bobi-compute-gpu", "field": "compute_gpu_image", "node_only": True,
                    # Capacité REQUISE pour ce node_only : la liste `capabilities` OU le drapeau
                    # matériel `gpu_capable` (les deux dérivent, cf. _image_target_nodes).
                    "cap": "gpu", "cap_flag": "gpu_capable",
                    # base_from : le FROM de cette couche fine est RÉÉCRIT au staging vers l'image_tag
                    # COURANT de l'image `compute` (cf. _stage_tar) → plus de bump manuel du BASE_IMAGE à
                    # tenir synchro (la désync silencieuse 0.13→0.16 tentait un pull docker.io = échec).
                    "base_from": "compute",
                    # Dockerfile + les sources qu'il COPY : toute ligne COPY ajoutée au Dockerfile
                    # doit avoir son entrée ICI, sinon l'image ne se construit plus du tout.
                    "stage": [("plugins/_compute_gpu_runtime/Dockerfile", "Dockerfile"),
                              _SPLIT_GPU] + _LICENCES},
    "media":   {"label": "bobi-media (média)", "meta": "plugins/_media_runtime/meta.json",
                "prefix": "bobi-media", "field": "media_image",
                "stage": [("plugins/_media_runtime/Dockerfile", "Dockerfile"), _AGENT, _BOBIMXL,
                          _PLANAR_PATCH, _PLANAR_SLICES_PATCH, _FABRICS_SLICE_PATCH, _FABRICS_FENCE_PATCH, _FABRICS_DEMO_OPTS_PATCH,
                          _NTCOPY, _PLAYOUT] + _LICENCES},
    # Interfaces NATIVES des plugins LV2 (plugin plugin_gui, 2026-10-18) : fine couche FROM bobi-compute (comme
    # compute-gpu : base_from réécrit le FROM vers l'image_tag compute courant), Xvfb + x11vnc + suil + Mesa
    # llvmpipe + bobi_ui_host compilé dans l'étage builder. node_only : construite sur le nœud qui portera le
    # conteneur (capacité « gui » à déclarer), jamais poussée à la flotte — les autres nœuds n'en paient rien.
    # Tag commun dans le réglage `gui_image` (pas de colonne nœud).
    "gui":     {"label": "bobi-gui (interfaces natives LV2, VST3, CLAP)", "meta": "plugins/plugin_gui/image/meta.json",
                "prefix": "bobi-gui", "field": "gui_image", "setting": "gui_image", "node_only": True,
                "cap": "gui", "base_from": "compute",
                # Toute ligne COPY du Dockerfile a son entrée ICI (atom_wire.h manquait depuis la 0.1.1 : la
                # page Images ne pouvait plus construire bobi-gui ; garde tests/verif_capacite_gui.py).
                "stage": [("plugins/plugin_gui/image/Dockerfile", "Dockerfile"),
                          ("plugins/plugin_gui/image/uihost.c", "plugins/plugin_gui/image/uihost.c"),
                          ("plugins/plugin_gui/image/sandbox.h", "plugins/plugin_gui/image/sandbox.h"),
                          ("plugins/plugin_gui/image/atom_wire.h", "plugins/plugin_gui/image/atom_wire.h"),
                          # éditeurs VST3 et CLAP (plugin_gui 0.1.4, image 0.1.3)
                          ("plugins/plugin_gui/image/native_fmt.h", "plugins/plugin_gui/image/native_fmt.h"),
                          ("plugins/plugin_gui/image/vst3_gui.h", "plugins/plugin_gui/image/vst3_gui.h"),
                          ("plugins/plugin_gui/image/clap_gui.h", "plugins/plugin_gui/image/clap_gui.h")]},
    # Passerelle WebRTC (MediaMTX pré-baké). Pas de colonne nœud : le tag est stocké dans le
    # setting `webrtc_image` (commun à tous les nœuds) — cf. _autofill_nodes_image (cas spécial).
    "webrtc":  {"label": "bobi-webrtc (passerelle)", "meta": "plugins/_webrtc_runtime/meta.json",
                "prefix": "bobi-webrtc", "field": "webrtc_image", "setting": "webrtc_image",
                "stage": [("plugins/_webrtc_runtime/Dockerfile", "Dockerfile"), _AGENT]},
    # Chemin de données Blackmagic (plugin decklink_io, 2026-11-01) : fine couche FROM bobi-compute,
    # comme bobi-gui. Il était compilé DANS bobi-compute — donc porté par des nœuds sans carte, et
    # surtout le socle partagé ne se mettait plus en contexte sans les sources de ce plugin optionnel
    # (cf. _DECKLINK). node_only : construite sur les seuls nœuds qui déclarent la capacité
    # « decklink », jamais poussée à la flotte. Tag commun dans le réglage `decklink_image`.
    "decklink": {"label": "bobi-decklink (E/S Blackmagic)",
                 "meta": "plugins/decklink_io/image/meta.json",
                 "prefix": "bobi-decklink", "field": "decklink_image", "setting": "decklink_image",
                 "node_only": True, "cap": "decklink", "base_from": "compute",
                 # Toute ligne COPY du Dockerfile a son entrée ICI, sinon l'image ne se construit
                 # plus du tout (piège récurrent : cf. _NTCOPY, _SPLIT_GPU et atom_wire.h).
                 "stage": [("plugins/decklink_io/image/Dockerfile", "Dockerfile")]
                          + _DECKLINK + _LICENCES},
    # MTL : Dockerfile dans docker/ + mtl_rx.c (racine plugin) + controller/entrypoint.
    # NB : normalement buildé sur le nœud cible (clone MTL Internet + E810).
    "mtl":     {"label": "bobi-mtl (ST 2110 / E810)", "meta": "plugins/2110_io/meta.json",
                "prefix": "bobi-mtl", "field": "image", "node_only": True,
                # Capacité REQUISE : capabilities contient "io2110" OU drapeau `mtl_capable`.
                "cap": "io2110", "cap_flag": "mtl_capable",
                "stage": [("plugins/2110_io/docker/Dockerfile", "Dockerfile"),
                          ("plugins/2110_io/mtl_rx.c", "mtl_rx.c"),
                          ("plugins/2110_io/docker/controller.py", "controller.py"),
                          ("plugins/2110_io/docker/entrypoint.sh", "entrypoint.sh"),
                          # Patch libmtl 2022-7 hitless TX (port au lien mort ⇒ drop, cf. 0.38.0).
                          ("plugins/2110_io/docker/patch_afxdp_tx_link_drop.py", "patch_afxdp_tx_link_drop.py"),
                          # Patch libmtl RX+TX resetting guard (RX+TX pacing RL même port, cf. 0.39.5).
                          ("plugins/2110_io/docker/patch_rx_resetting_guard.py", "patch_rx_resetting_guard.py"),
                          # Patch libmtl TX burst rendezvous (fix racine morts silencieuses TX au
                          # commit RL — compteur atomique per-port autour des bursts RX/TX + spin-wait
                          # borné avant le commit, cf. 0.45.0). DOIT suivre patch_rx_resetting_guard.
                          ("plugins/2110_io/docker/patch_tx_burst_rendezvous.py", "patch_tx_burst_rendezvous.py"),
                          # Patch libmtl garde TX hang au commit RL (stall d'ajout ≠ wedge, cf. 0.39.x).
                          ("plugins/2110_io/docker/patch_tx_hang_resetting_guard.py", "patch_tx_hang_resetting_guard.py"),
                          # Patch libmtl builder famine recovery (vidéo+audio) : session TX déjà vivante
                          # qui perd son mempool hdr au commit RL d'une AUTRE session → alloc-fail muet
                          # (hang detector natif jamais atteint) → déclenche la récupération existante
                          # (queue_fatal_error) après 2 s de famine confirmée (cf. 0.44.0).
                          ("plugins/2110_io/docker/patch_tx_builder_famine_recovery.py", "patch_tx_builder_famine_recovery.py"),
                          # Patch libmtl TX inflight frame reclaim (0.49.0) : 2ᵉ mode de mort du commit RL,
                          # DISTINCT de la famine mempool. Les mbufs perdus sans free au stop de port tiennent
                          # encore une ref extbuf sur la TRAME en vol ⇒ jamais rendue à l'app ⇒ get_next_frame
                          # rend -EBUSY à vie (`build ret -203`) sur une session qui n'échoue jamais à allouer
                          # (donc invisible du filet famine). Rappelle les trames orphelines SANS récupération
                          # de queue (zéro commit TM). DOIT suivre patch_tx_builder_famine_recovery.
                          ("plugins/2110_io/docker/patch_tx_frame_inflight_reclaim.py", "patch_tx_frame_inflight_reclaim.py"),
                          # Patch libmtl TX reset no-drop (0.50.0) : LA FUITE de mbufs du commit TM, À LA
                          # SOURCE. Le PMD ice libère bien les mbufs postés au stop de queue (DPDK 26.03,
                          # ice_rxtx.c:1196 → common/tx.h:360) : la fuite venait de NOTRE hang-guard, qui
                          # retournait nb_pkts (« émis ») pendant la fenêtre de commit — les transmetteurs
                          # vidéo/audio lâchaient alors les mbufs SANS free (mempool vidé = -207 ; ref extbuf
                          # jamais rendue sur la trame = -203 permanent). Fix : retourner 0 (« queue pleine »),
                          # les paquets restent en inflight et sont ré-émis au redémarrage du port.
                          # DOIT suivre patch_tx_hang_resetting_guard / famine / inflight_reclaim.
                          ("plugins/2110_io/docker/patch_tx_reset_no_drop.py", "patch_tx_reset_no_drop.py"),
                          # Patch libmtl hiérarchie TM ramifiée (>8 senders RL/port, cf. 0.39.6).
                          ("plugins/2110_io/docker/patch_tm_hierarchy.py", "patch_tm_hierarchy.py"),
                          # Patch libmtl option IP Router Alert aux reports IGMP (PTP carte-directe, cf. 0.39.12).
                          ("plugins/2110_io/docker/patch_igmp_router_alert.py", "patch_igmp_router_alert.py"),
                          # Patch libmtl répondeur ICMP echo : un port en vfio-pci n'a plus de netdev
                          # kernel — personne ne répond au ping, et libmtl ne connaît que l'ARP.
                          ("plugins/2110_io/docker/patch_icmp_echo.py", "patch_icmp_echo.py"),
                          # Patch libmtl règle rte_flow admettant le mcast PTP sur la queue CNI (E810/ice, cf. 0.39.13).
                          ("plugins/2110_io/docker/patch_ptp_mcast_flow.py", "patch_ptp_mcast_flow.py"),
                          # Patch libmtl getter d'état PTP stable pour le backstop TX de mtl_rx (cf. 0.39.15).
                          ("plugins/2110_io/docker/patch_ptp_stable_getter.py", "patch_ptp_stable_getter.py"),
                          # Patch libmtl export du grandmaster PTP pour a=ts-refclk:ptp du SDP TX (cf. 0.39.19).
                          ("plugins/2110_io/docker/patch_ptp_gm_export.py", "patch_ptp_gm_export.py"),
                          # Patch libmtl export de l'OFFSET PTP (mt_bobi_ptp_offset) → métriques :8080
                          # pour l'onglet PTP en socle DPDK (ptp4l absent). Cf. 0.54.0.
                          ("plugins/2110_io/docker/patch_ptp_offset_getter.py", "patch_ptp_offset_getter.py"),
                          # Patch libmtl : ACTIVE l'asservissement en fréquence du PHC (la branche
                          # existe mais son macro n'est défini nulle part en amont — sans lui le servo
                          # ne fait que sauter la phase à chaque Sync).
                          ("plugins/2110_io/docker/patch_ptp_adjust_freq.py", "patch_ptp_adjust_freq.py"),
                          # Patch libmtl PHC2SYS SERVO BOUND : borne la demande de fréquence de
                          # CLOCK_REALTIME à la plage du noyau, anti-windup, re-saut au-delà de 1 ms
                          # (emballements de dl360-1 du 16 et du 17/10). APRÈS patch_ptp_adjust_freq.
                          ("plugins/2110_io/docker/patch_phc2sys_servo_bound.py", "patch_phc2sys_servo_bound.py"),
                          # Patch libmtl PHC SERVO BOUND : servo du PHC borné (fréquence, anti-windup,
                          # ré-acquisition > 1 ms), barrière à 100 µs minimum, rejet effectif partout.
                          ("plugins/2110_io/docker/patch_ptp_phc_servo_bound.py", "patch_ptp_phc_servo_bound.py"),
                          # Patch libmtl DOMAIN + UTC : filtre de domaine (PTP_DOMAIN), offset UTC du
                          # maître courant. Étape 1 de docs/chantiers/BMCA_LIBMTL.md.
                          ("plugins/2110_io/docker/patch_ptp_domain_utc.py", "patch_ptp_domain_utc.py"),
                          # libmtl BMCA shadow patch: the master a BMCA would choose, computed and
                          # published, never acted on. Step 2 of docs/chantiers/BMCA_LIBMTL.md.
                          ("plugins/2110_io/docker/patch_ptp_bmca_shadow.py", "patch_ptp_bmca_shadow.py"),
                          # libmtl BMCA active patch: best qualified master per port, only the SLAVE
                          # port writes the clock. Steps 3-4 of docs/chantiers/BMCA_LIBMTL.md.
                          ("plugins/2110_io/docker/patch_ptp_bmca_active.py", "patch_ptp_bmca_active.py"),
                          # Patch libmtl DEV LINK WAIT : budget dev_detect_link 90s->120s
                          # (MT_DEV_LINK_POLL_COUNT 300->400) pour l'entraînement autoneg+FEC E810 100G DPDK.
                          ("plugins/2110_io/docker/patch_dev_link_wait.py", "patch_dev_link_wait.py"),
                          # Patch libmtl EPOCH-SHIFT TX (émission décalée après l'epoch, stamp nominal, cf. 0.41.0).
                          ("plugins/2110_io/docker/patch_epoch_shift.py", "patch_epoch_shift.py"),
                          # Re-join multicast groups once the link is back after a TM commit (port
                          # restart): inputs of the port were deaf 15-18 s until the watchdog (2026-12-03).
                          ("plugins/2110_io/docker/patch_mcast_restore_after_commit.py", "patch_mcast_restore_after_commit.py"),
                          # Keep the E810 link up across that port stop (ice link_state_on_close=up):
                          # the 100G link took 6.9 s to come back after each commit (2026-12-03).
                          ("plugins/2110_io/docker/patch_ice_link_up_on_close.py", "patch_ice_link_up_on_close.py"),
                          # Patch DPDK ice_tm move retry (fix RACINE sessions TX mortes en cold-batch,
                          # cf. 0.46.0) : cible ice_tm.c (driver DPDK), pas libmtl — dépose un .patch
                          # dans patches/dpdk/<ver>/ du clone MTL, appliqué par build_dpdk.sh lui-même.
                          # Retry borné (5×20ms) du move admin-queue firmware + dégradation (queue
                          # laissée en place) au lieu de tuer le port entier si le move échoue quand même.
                          ("plugins/2110_io/docker/patch_ice_tm_move_retry.py", "patch_ice_tm_move_retry.py"),
                          # DPDK ice: an already-up link is left alone on port start; each TM commit
                          # renegotiated the 100G link (~7 s of deaf inputs, 2026-12-03).
                          ("plugins/2110_io/docker/patch_ice_keep_link_up.py", "patch_ice_keep_link_up.py"),
                          # One process-wide lock around every PHC access + PHC timer skew witness
                          # (dl-360-1 outputs 76 ms late while the engine said locked, 2026-12-04).
                          ("plugins/2110_io/docker/patch_ptp_phc_lock.py", "patch_ptp_phc_lock.py"),
                          # 2110-21 probe of an RX session judged against the TROFF of its source SDP.
                          ("plugins/2110_io/docker/patch_rx_tp_troff.py", "patch_rx_tp_troff.py"),
                          # Chantier MXL : mtl_rx.c lie libmxl (étage builder identique à compute,
                          # patché planar) et controller.py importe bobimxl pour la simu/txgen.
                          _BOBIMXL, _PLANAR_PATCH, _PLANAR_SLICES_PATCH, _FABRICS_SLICE_PATCH, _FABRICS_FENCE_PATCH]},
}
# ── DISPLAY ORDER, DERIVED FROM `_IMAGES` ───────────────────────────────────────────────
# ★ FOUR HAND-WRITTEN LISTS THAT FILTERED IN SILENCE (2026-11-13). The Images panel, the node
# checklist, `/readiness` and the browser's `_imgMap` each enumerated the images by hand, and none
# of them came from `_IMAGES`. Each one therefore dropped whatever it did not know about: `gui`
# (2026-10-18) and `decklink` (2026-11-01) reached no reader at all. The product offered to build
# an image that no screen showed, and its own refusal message pointed at a screen that could not
# exist — the operator reported « I cannot see what to build a decklink image from », and they
# were right. A missing row does not look like a bug; it looks like nothing to do.
# The ORDER stays a display decision. COMPLETENESS no longer is: a key added to `_IMAGES` and
# forgotten here lands at the end of the list rather than nowhere.
_PREFERRED_ORDER = ("compute", "compute-gpu", "media", "webrtc", "mtl", "gui", "decklink")
IMAGE_ORDER = tuple([w for w in _PREFERRED_ORDER if w in _IMAGES]
                    + [w for w in _IMAGES if w not in _PREFERRED_ORDER])

_img_build = {w: {"status": "idle", "msg": ""} for w in _IMAGES}
_img_lock = threading.Lock()
_node_img_build = {}   # "{node_id}:{which}" → {status:idle|building|ok|error, msg} (build PAR-NŒUD via agent)
_node_img_push = {}    # node_id → {status:idle|pushing|ok|error, msg, start} (push des images PARTAGÉES)

def _repo_root():
    return os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

def _build_target():
    """Hôte de build EXPLICITE des images runtime PARTAGÉES (compute/media/webrtc). Renvoie
    ('local', None) [docker de l'orchestrateur] ou ('node', node_dict) [build via l'agent du nœud].
    Réglage `image_build_node` : 'local' | '<node_id>' | '' (auto). Auto/repli : setting
    `image_build_local`, sinon le nœud unique (`_primary_host`), sinon local."""
    from .. import settings as _st
    sel = str(_st.get("image_build_node") or "").strip()
    if sel == "local":
        return ("local", None)
    if sel.isdigit():
        n = db_get_node(int(sel))
        if n and (n.get("agent_url") or "").strip():
            return ("node", n)
        # The chosen node is gone or has no agent: built on the controller, and SAID (2026-11-23).
        # An image built for another machine can lack what the node needs (CPU features of the MTL
        # image), and nothing told the operator his setting was ignored.
        _say_build_fallback(sel, n)
        return ("local", None)
    # auto (rétro-compat) :
    if _st.get("image_build_local"):
        return ("local", None)
    h = (_primary_host() or "").strip()
    if h:
        n = db_get_node_by_host(h)
        if n:
            return ("node", n)
    return ("local", None)

_build_fallback_said = {}      # chosen node id → time.monotonic() of the last alert


def _say_build_fallback(sel, node):
    import time as _t
    now = _t.monotonic()
    if sel in _build_fallback_said and now - _build_fallback_said[sel] < 3600:
        return
    _build_fallback_said[sel] = now
    logging.getLogger(__name__).warning("image build: chosen node %s %s — building on the controller", sel,
                "has no agent" if node else "is unknown")
    db_add_alert("alert.image.build_node_indisponible", "warning", node_id=(node or {}).get("id"),
                 kind="prep", params={"n": (node or {}).get("name") or "#%s" % sel,
                                      "why": "agent" if node else "unknown"})


def _build_host():
    kind, node = _build_target()
    return "" if kind == "local" else (node.get("host") or "")

def _ssh_bin(host, cmd, input_bytes=None, timeout=300):
    """ssh root@host avec stdin BINAIRE (ssh_run est text=True → inutilisable pour un tar)."""
    full = ["ssh", "-o", "StrictHostKeyChecking=accept-new", "-o", "BatchMode=yes",
            "-o", "ConnectTimeout=5", "-o", "ServerAliveInterval=30",
            "-o", "ServerAliveCountMax=40", f"root@{host}", cmd]
    p = subprocess.run(full, input=input_bytes, stdout=subprocess.PIPE,
                       stderr=subprocess.STDOUT, timeout=timeout)
    return p.returncode, p.stdout or b""

def _ssh_stream(host, cmd, input_bytes, on_line, timeout=2400):
    """Comme _ssh_bin mais EN STREAMING : pousse le tar sur stdin (thread) et lit stdout ligne à
    ligne en appelant on_line(str) à chaque ligne (pour rapporter l'avancement live d'un build).
    Retourne (returncode, tail) où tail = les ~80 dernières lignes (pour le diagnostic d'erreur)."""
    import threading as _th, time as _t, collections as _col
    full = ["ssh", "-o", "StrictHostKeyChecking=accept-new", "-o", "BatchMode=yes",
            "-o", "ConnectTimeout=5", "-o", "ServerAliveInterval=30",
            "-o", "ServerAliveCountMax=40", f"root@{host}", cmd]
    p = subprocess.Popen(full, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT)
    def _feed():
        try:
            if input_bytes:
                p.stdin.write(input_bytes)
        except Exception:
            pass
        finally:
            try: p.stdin.close()
            except Exception: pass
    _th.Thread(target=_feed, daemon=True).start()
    tail = _col.deque(maxlen=80)
    start = _t.time()
    for raw in iter(p.stdout.readline, b""):
        line = raw.decode("utf-8", "replace").rstrip("\n")
        tail.append(line)
        try: on_line(line)
        except Exception: pass
        if _t.time() - start > timeout:
            p.kill(); break
    try: p.wait(timeout=10)
    except Exception: p.kill()
    return (p.returncode if p.returncode is not None else 1), "\n".join(tail)

def _image_tag(which):
    """Tag de l'image : `image_tag` du meta.json, sinon `<prefix>:<version>` (repli).

    ⚠ CES DEUX CHAMPS PEUVENT DIVERGER, ET C'EST UN PIÈGE PAYÉ LE 2026-09-12. `image_tag` est
    prioritaire, mais c'est `version` qu'on pense bumper — en montant `version` à 0.46.0 sans
    toucher `image_tag`, le build est reparti sur `bobi-compute:0.45` et allait ÉCRASER l'image
    de référence du parc avec un contenu différent (libmxl bumpé). Rattrapé au vol en lisant la
    ligne de commande `docker build` sur le nœud, pas par un contrôle.

    On refuse désormais un désaccord plutôt que d'en choisir un silencieusement : même règle que
    `tools/publier.sh`, qui refuse de publier quand `app/version.py` et le tag divergent. Deux
    sources recopiées à la main finissent toujours par diverger."""
    import json as _json
    spec = _IMAGES[which]
    # ⚠ LE `try` NE COUVRE QUE LA LECTURE. Y laisser le contrôle de cohérence le rendait MUET :
    # l'exception était avalée et la fonction rendait `<prefix>:latest` — donc on aurait bâti
    # sous un tag encore différent, en silence, au lieu de refuser. Vérifié par mutation, le
    # premier jet faisait exactement ça.
    try:
        with open(os.path.join(_repo_root(), spec["meta"])) as f:
            meta = _json.load(f)
    except Exception:
        return spec["prefix"] + ":latest"
    tag = (meta.get("image_tag") or "").strip()
    ver = (meta.get("version") or "").strip()
    if tag and ver:
        # On compare sur les segments COMMUNS : `version` est en trois segments (0.46.0), le tag
        # en deux (bobi-compute:0.46). Comparer les chaînes entières refuserait tout.
        v_tag = (tag.split(":", 1)[1] if ":" in tag else "").split(".")
        v_meta = ver.split(".")
        n = min(len(v_tag), len(v_meta))
        if n and v_tag[:n] != v_meta[:n]:
            raise ValueError(
                "meta.json incohérent pour « %s » : image_tag=%r et version=%r ne désignent pas "
                "la même version. Bumper LES DEUX." % (which, tag, ver))
    if tag:
        return tag
    return "%s:%s" % (spec["prefix"], ver) if ver else spec["prefix"] + ":latest"

def _present_tags(imgs):
    """Tags réellement présents depuis l'inventaire agent. Tolère les 2 formats : liste de
    {tag, present} (agent actuel) ou liste de chaînes (legacy). Renvoie un set de tags présents."""
    out = set()
    for t in (imgs or []):
        if isinstance(t, dict):
            if t.get("present"):
                out.add(str(t.get("tag") or ""))
        elif t:
            out.add(str(t))
    return out

_inv_cache = {}          # node_id → (ts, [{tag, id, created, size}], err)
_inv_lock = threading.Lock()
_INV_TTL = 20            # s — l'inventaire `docker images` d'un nœud est stable, on évite le martèlement

def _ver_key(tag):
    """Clé de tri d'un tag `prefix:version` — tri DÉCROISSANT attendu (0.15 > 0.9 > 0.2.3).
    Les tags nommés (`:banc-after`, `:latest`) doivent finir DERRIÈRE les versions numériques :
    un segment numérique pèse donc plus qu'un segment texte (rang 1 vs 0)."""
    ver = (tag.split(":", 1)[1] if ":" in tag else "")
    parts = []
    for seg in re.split(r"[._-]", ver):
        parts.append((1, int(seg), "") if seg.isdigit() else (0, 0, seg))
    return tuple(parts)

def _node_image_inventory(node, force=False):
    """Énumère les tags `bobi-*` RÉELLEMENT présents sur un nœud (`docker images` via l'agent).
    LECTURE SEULE. Renvoie (liste [{tag,id,created,size}] triée version décroissante, err_str).
    Cache TTL `_INV_TTL` (bypass avec force=True)."""
    import time as _t
    from .. import node_driver as _nd
    nid = (node or {}).get("id")
    with _inv_lock:
        hit = _inv_cache.get(nid)
    if hit and not force and (_t.time() - hit[0]) < _INV_TTL:
        return hit[1], hit[2]
    imgs, err = [], ""
    if not (node or {}).get("agent_url"):
        err = "nœud sans agent"
    else:
        fmt = "{{.Repository}}:{{.Tag}}\t{{.ID}}\t{{.CreatedAt}}\t{{.Size}}"
        rc, out, serr = _nd.host_exec(
            node, "docker images --filter reference='bobi-*' --format '%s'" % fmt, timeout=25)
        if rc != 0:
            err = (serr or out or "docker images a échoué").strip()[:200]
        else:
            for line in (out or "").splitlines():
                f = line.split("\t")
                if len(f) < 4 or not f[0] or f[0].endswith(":<none>"):
                    continue
                imgs.append({"tag": f[0].strip(), "id": f[1].strip(),
                             "created": f[2].strip(), "size": f[3].strip()})
            imgs.sort(key=lambda i: _ver_key(i["tag"]), reverse=True)
    with _inv_lock:
        _inv_cache[nid] = (_t.time(), imgs, err)
    return imgs, err

def _used_tag(which, node):
    """Tag que le nœud UTILISE réellement pour cette image : colonne `nodes.<field>`, ou setting
    commun (webrtc). C'est CE tag qui décide de ce qui tourne."""
    spec = _IMAGES.get(which) or {}
    skey = spec.get("setting")
    if skey:
        from .. import settings as _st
        return (_st.get(skey) or "").strip()
    return ((node or {}).get(spec.get("field") or "") or "").strip()

def _image_present(host, tag):
    """L'image existe-t-elle sur l'HÔTE (via ssh) ?"""
    if not host or not tag:
        return False
    try:
        import shlex as _sh
        rc, _ = _ssh_bin(host, "docker image inspect %s >/dev/null 2>&1" % _sh.quote(tag), timeout=20)
        return rc == 0
    except Exception:
        return False

def _node_needs_image(which, node):
    """Ce nœud a-t-il BESOIN de cette image node_only ? Prédicat en UNION des deux sources, qui
    dérivent l'une de l'autre en production :
      · la liste `capabilities` (JSON, posée à l'enrôlement / éditée à la main) ;
      · le DRAPEAU matériel de la colonne nœud (`gpu_capable`, `mtl_capable`, sondé à chaud).
    Cas vécus (banc) : dl360-1 a "io2110" dans `capabilities` mais `mtl_capable=0` ; dell-1 a
    `gpu_capable=1` mais PAS "gpu" dans `capabilities`. Prendre une seule des deux exclurait à tort
    un nœud → image annoncée en service là où elle n'existe pas. On prend donc l'UNION (faux positif
    = un build de trop, faux négatif = un déploiement qui échoue au run)."""
    spec = _IMAGES.get(which) or {}
    if not spec.get("node_only"):
        return False
    from .. import node_driver as _nd
    cap, flag = spec.get("cap"), spec.get("cap_flag")
    if cap and cap in _nd.node_capabilities(node):
        return True
    return bool(flag and (node or {}).get(flag))


def _image_target_nodes(which):
    """Nœuds sur lesquels une image `node_only` doit être CONSTRUITE (capacité requise + agent)."""
    return [n for n in db_get_nodes()
            if (n.get("agent_url") or "").strip() and _node_needs_image(which, n)]


def _image_present_node(node, tag, force=False):
    """L'image `tag` est-elle réellement présente SUR CE NŒUD ? (inventaire agent, cache TTL)."""
    if not tag or not node:
        return False
    imgs, err = _node_image_inventory(node, force=force)
    if err:
        return False
    return any((i.get("tag") or "") == tag for i in imgs)


def _node_expects_image(which, node):
    """Cette image est-elle ATTENDUE sur ce nœud ? Même critère que ce qui la PROVISIONNE :
      · `node_only` (mtl, compute-gpu) → `_node_needs_image` (union capacités / drapeau matériel) ;
      · partagées (compute, media, webrtc) → capacité déclarée, comme `_provision_shared_images`
        (`if which not in caps: continue`) et comme la checklist nœud (`_imgMap` côté UI).
    Nœud sans `capabilities` (ligne héritée, jamais réenregistrée) : on retombe sur « un tag est
    configuré » plutôt que de tout déclarer non-attendu — sinon un vrai manque passerait en vert."""
    spec = _IMAGES.get(which) or {}
    if spec.get("node_only"):
        return _node_needs_image(which, node)
    from .. import node_driver as _nd
    caps = _nd.node_capabilities(node)
    return (which in caps) if caps else bool(_used_tag(which, node))


def node_images_state(node):
    """which→{tag, present, expected} des images Docker d'un nœud (clés de `_IMAGES` : compute /
    compute-gpu / media / webrtc / mtl), pour la palette de création : ne griser un nœud QUE si
    l'image du type choisi (`plugins.image_kind` → cette clé) y manque. LECTURE SEULE — réutilise
    l'inventaire agent caché (`_node_image_inventory`, TTL 20 s) ; repli ssh direct `docker image
    inspect` si le nœud n'a pas d'agent (JAMAIS pour une image non attendue : inutile et lent).
    Le tag attendu = `_used_tag` (colonne `nodes.<field>`, ou setting pour webrtc).
    `expected` = l'image a-t-elle une raison d'être là (cf. `_node_expects_image`) — un badge qui
    l'ignore criait « image absente » sur tout nœud non-io2110, faute de bobi-mtl."""
    imgs, err = _node_image_inventory(node)
    present = {(i.get("tag") or "") for i in (imgs or [])}
    out = {}
    for which in _IMAGES:
        tag = _used_tag(which, node)
        try:
            exp = _node_expects_image(which, node)
        except Exception:
            exp = bool(tag)
        inconnu = False
        if not tag:
            ok = False                                   # image non configurée → un run échouerait
        elif err:
            # Inventaire agent KO. Le repli ssh n'est autoritatif que sur un nœud SANS agent : sur un
            # nœud enrôlé B3-1 il n'y a plus de root-SSH et `docker image inspect` répond « absente »
            # quoi qu'il arrive (cf. `_present_on_build_target`). L'appeler quand l'agent existe mais
            # ne répond pas, c'est donc payer un timeout ssh (3,1 s par image, 9,4 s des 12 s de
            # /api/nodes — mesuré 2026-08-19) pour une réponse sans valeur, à chaque poll.
            # On ne sonde donc que les nœuds legacy ; ailleurs on rend la MÊME valeur, tout de suite,
            # en marquant `unknown` pour que « pas pu vérifier » ne se confonde pas avec « vérifié
            # absent » côté diagnostic.
            if node.get("agent_url"):
                ok, inconnu = False, True
            else:
                ok = _image_present(node.get("host"), tag) if exp else False
        else:
            ok = tag in present
        out[which] = {"tag": tag, "present": bool(ok), "expected": bool(exp)}
        if inconnu:
            out[which]["unknown"] = True
    return out


def record_node_only_tag(which, node_id, tag):
    """Tag d'une image node_only CONSTRUITE et VÉRIFIÉE présente sur `node_id`. Colonne du nœud (mtl → `image`,
    compute-gpu → `compute_gpu_image`) ou, pour une image sans colonne (bobi-gui : réglage commun `gui_image`),
    le réglage. Avant le 2026-10-18 les deux builds node_only appelaient `db_update_node(gui_image=…)`, que
    `db_update_node` AVALE (colonne hors liste) : build « ok », réglage inchangé, le conteneur partait sur
    l'ancien tag ou sur aucun."""
    spec = _IMAGES[which]
    if spec.get("setting"):
        _autofill_nodes_image(which, tag)
    elif spec["field"] != "image" or not _keep_pinned(db_get_node(node_id), "image", tag):
        db_update_node(node_id, **{spec["field"]: tag})


def _keep_pinned(node, field, tag):
    """True when `node` pins its engine image: the tag is NOT written, and the alert says so.
    Only `nodes.image` can be pinned; the build itself still lands on the node."""
    if field != "image" or not node or not int(node.get("image_pinned") or 0):
        return False
    if (node.get("image") or "").strip() != tag:
        db_add_alert("alert.image.tag_pinned", "info", node_id=node.get("id"), kind="prep",
                     params={"tag": tag, "n": node.get("name") or node.get("id"),
                             "kept": node.get("image") or ""})
    return True


def _autofill_nodes_image(which, tag, alert=True):
    """Met à jour le tag dans tous les nœuds concernés après un build réussi.

    `alert=False` for a pass made BEFORE the distribution: a node without the bits is then the
    expected state, not a failure. Only the pass after the distribution may report one."""
    # Image sans colonne nœud (ex. webrtc) : stockée dans un setting commun à tous les nœuds.
    setting_key = _IMAGES[which].get("setting")
    if setting_key:
        from .. import settings as _st
        if (_st.get(setting_key) or "").strip() != tag:
            _st.set(setting_key, tag)
        return 1
    field = _IMAGES[which]["field"]
    filled = 0
    non_verifies = []
    for n in db_get_nodes():
        # ★ NE PAS INSCRIRE UN TAG QU'ON N'A PAS VU SUR LE NŒUD (2026-08-21).
        # Cette fonction écrivait le tag sur TOUS les nœuds dès qu'un build réussissait, sans
        # vérifier que les bits y étaient arrivés. Un nœud ÉTEINT pendant la distribution gardait
        # donc ses vieilles images tandis que la base affirmait qu'il avait la neuve — et la
        # distribution ratée ne se rejoue pas au rallumage. Le mensonge ne se voyait qu'au
        # premier build DÉRIVÉ sur ce nœud (`FROM bobi-compute:0.29` absent), où Docker part
        # chercher l'image sur Docker Hub et rend « pull access denied » : un message
        # d'AUTORISATION pour une cause de DISPONIBILITÉ. Le testeur a cherché du côté des
        # identifiants de registre — exactement la mauvaise piste (recette Valentin, 2026-08-21).
        if not _node_expects_image(which, n):
            continue
        if not _image_present_node(n, tag, force=True):
            non_verifies.append(n)
            continue
        if (n.get(field) or "").strip() != tag and not _keep_pinned(n, field, tag):
            db_update_node(n["id"], **{field: tag})
            filled += 1
    for n in (non_verifies if alert else ()):
        # Visible, et NOMMÉ : « 1 échec(s) » se lit comme un détail, « échec vers r620-1 » se lit
        # comme une panne. Le tag précédent du nœud est LAISSÉ EN PLACE : il décrit ce qu'il a.
        db_add_alert("alert.image.tag_non_confirme", "warning", node_id=n.get("id"), kind="prep",
                     params={"tag": tag, "n": n.get("name") or n.get("id")})
    return filled

_derive_vue = {}          # node_id -> monotone du dernier contrôle de dérive
_DERIVE_PERIODE_S = 900.0  # 15 min : la dérive d'images n'est pas un phénomène rapide


def verifier_derive_images(node):
    """Le nœud a-t-il VRAIMENT les images que la base lui prête ? Constate et NOMME l'écart.

    ★ POURQUOI CE CONTRÔLE (2026-08-22). Une distribution ratée ne se rejoue pas au rallumage :
    un nœud éteint au mauvais moment garde ses vieilles images indéfiniment, sans que rien ne le
    dise. L'écart ne se manifeste qu'au premier build DÉRIVÉ, sous un message d'autorisation
    trompeur — le testeur part alors vérifier ses identifiants de registre.

    ⚠ CE CONTRÔLE NE RAPATRIE RIEN, DÉLIBÉRÉMENT. Relancer seul un transfert de plusieurs Go
    depuis un échantillonneur de fond, sans que personne ne l'ait demandé, saturerait le lien au
    pire moment (une distribution pèse plusieurs gigaoctets). On rend l'écart VISIBLE ; le geste
    reste à l'exploitant, qui sait si le moment s'y prête. Automatiser le rattrapage est une
    décision d'exploitation, pas un détail d'implémentation.
    """
    import time as _t
    nid = (node or {}).get("id")
    if not nid or not (node.get("agent_url") or "").strip():
        return None
    # Présence de la clé, pas de date par défaut : monotonic() part du boot (cf. node_driver).
    if nid in _derive_vue and (_t.monotonic() - _derive_vue[nid]) < _DERIVE_PERIODE_S:
        return None
    _derive_vue[nid] = _t.monotonic()
    # ★ DEUX SITUATIONS, DEUX MESSAGES (2026-11-08). Ce contrôle n'en annonçait qu'une : « une
    # distribution a échoué et ne se rejoue pas seule ». Sur une installation NEUVE, aucune
    # distribution n'a échoué — aucune n'a jamais été tentée, et le message envoie chercher une
    # panne qui n'existe pas (constaté sur une installation d'essai, un tout-en-un n'ayant par
    # construction aucune image : le chemin tout-en-un n'appelle jamais `--registry`).
    # Le départage est la COLONNE DU NŒUD (`_used_tag`) : vide = ce nœud n'a jamais porté cette
    # image ; remplie alors que l'image est absente = elle y était et n'y est plus.
    #
    # ★ TWO FALSE ALARMS, 2026-11-09 (1 131 alerts in 8 days, none of them a real failure):
    #  - an UNREADABLE inventory was read as « every image absent » (dl360-1, 2026-11-09 08:48,
    #    during agent restarts). Not measured is not absent: say nothing, the node's
    #    reachability has its own alert;
    #  - the node was compared to the REPOSITORY tag, i.e. the NEXT version. Bumping
    #    `bobi-compute` to 0.81 on 2026-11-01 made dl360-1 and dell-1 « missing » it for six
    #    days, until it was built on 2026-11-07 — « a distribution failed » when none had been
    #    tried. The question is whether the node has the image the base says it RUNS: its column.
    #    The repository tag is only used when the column is empty (never carried this image).
    imgs, err = _node_image_inventory(node, force=True)
    if err:
        return None
    presents = {i.get("tag") or "" for i in imgs}
    manquantes, jamais = [], []
    for which in _IMAGES:
        if _IMAGES[which].get("node_only"):
            continue                     # buildée SUR le nœud : pas distribuée, hors sujet ici
        if not _node_expects_image(which, node):
            continue
        used = _used_tag(which, node)
        tag = used or _image_tag(which)
        if not tag:
            continue
        if tag not in presents:
            (manquantes if used else jamais).append(tag)
    if manquantes:
        db_add_alert("alert.image.derive_noeud", "warning", node_id=nid, kind="prep",
                     params={"n": node.get("name") or nid, "tags": ", ".join(manquantes)})
    if jamais:
        db_add_alert("alert.image.jamais_construite", "warning", node_id=nid, kind="prep",
                     params={"n": node.get("name") or nid, "tags": ", ".join(jamais)})
    ecarts = _digest_drift(node, presents)
    return manquantes + jamais + ecarts


def _digest_drift(node, presents):
    """Same tag, OTHER content (2026-11-28, registry): the node runs a tag the registry published,
    but what it holds under that name is not what was published — a local rebuild, a load from an
    old archive. Compared to the INTENT (the published digest), never to another node. An image
    that came by archive carries no registry digest: that is the documented fallback, not a drift.
    → [tags in drift]."""
    from .. import registry
    if not registry.settings_values()["enabled"]:
        return []
    pub = registry.published()
    ecarts = []
    for which in _IMAGES:
        used = _used_tag(which, node)
        if not used or used not in pub or used not in presents:
            continue
        got = registry.node_digest(node, used)
        if got and not registry.holds_published(used, got):
            ecarts.append(used)
    if ecarts:
        db_add_alert("alert.image.empreinte_ecart", "warning", node_id=node.get("id"), kind="prep",
                     params={"n": node.get("name") or node.get("id"), "tags": ", ".join(ecarts)})
    return ecarts


def _stage_tar(which):
    """Construit en mémoire le tar.gz du contexte de build minimal (staging)."""
    import io, tarfile
    root = _repo_root()
    missing = [src for src, _ in _IMAGES[which]["stage"]
               if not os.path.exists(os.path.join(root, src))]
    if missing:
        # ★ TWO CAUSES, TWO MESSAGES (2026-11-01). This refusal announced only ONE: a deployed
        # instance whose image contexts were never embedded. The other cause is far more common
        # for a newcomer — the image is the runtime of a PLUGIN that is not installed. A plugin's
        # sources are not in the main repository (they are submodules, and a GitHub source archive
        # carries none of their content: see INSTALL.md, "Ce qui est récupéré"); the intended route
        # is the Catalogue page. Yet NOTHING here checks that a plugin is installed, and the gate
        # for an image is the NODE CAPABILITY, which the operator declares: this refusal is
        # therefore reached in good faith, having done nothing wrong.
        #
        # An outside user lost six weeks to it (issue #1, 2026-09-23): he concluded the product
        # could not be built, where in fact he was missing a plugin to install. The cost was in the
        # message naming the wrong cause, not in the defect itself.
        _par_plugin = {}
        for _src in missing:
            _bouts = _src.split("/")
            if len(_bouts) > 2 and _bouts[0] == "plugins" and not _bouts[1].startswith("_"):
                _par_plugin.setdefault(_bouts[1], []).append(_src)
        _plugins_absents = [t for t, _ in _par_plugin.items()
                            if not os.path.isdir(os.path.join(root, "plugins", t))]
        if _plugins_absents:
            # ⚠ WRITTEN IN ENGLISH, unlike its neighbours below (decision 2026-11-01). The reader
            # of this one is whoever just failed to build an image — including the outside
            # contributor of issue #1. A clear diagnosis he cannot read is barely better than a
            # diagnosis that names the wrong cause. Giving these refusals real i18n keys is the
            # right answer and is queued in TODO.md; it is not done here.
            raise FileNotFoundError(
                "image “%s” is the runtime of plugin %s, which is not installed on this instance "
                "(%d missing file(s), including %s). A plugin's sources are not part of the main "
                "repository: install it from Settings → Catalogue, then start the build again."
                % (which, " and ".join(sorted(_plugins_absents)),
                   len(missing), ", ".join(sorted(missing)[:3])))
        # Cas typique : instance DÉPLOYÉE (build) où les contextes d'image n'ont pas été embarqués
        # (corrigé dans builder.py:RUNTIME_IMAGE_DIRS) → il faut re-builder/mettre à jour l'instance.
        raise FileNotFoundError(
            "contexte de build incomplet sur cette instance (%s). "
            "Mettre à jour l'instance (re-build incluant plugins/_compute_runtime & _media_runtime)."
            % ", ".join(missing))
    # GARDE-FOU : tout ce que le Dockerfile COPY doit exister DANS le contexte. Sans ce contrôle,
    # une ligne COPY ajoutée sans entrée de staging correspondante rend l'image inconstruisible et
    # buildkit ne rend qu'un `lstat …/buildkit-mount…/<dir>: no such file or directory` — un chemin
    # temporaire qui ne désigne ni le fichier manquant ni la liste à corriger. On échoue ici, avec
    # le nom du fichier et l'endroit à modifier. (Piège récurrent : cf. _NTCOPY et _SPLIT_GPU.)
    _dockerfile = next((s for s, d in _IMAGES[which]["stage"] if d == "Dockerfile"), None)
    if _dockerfile:
        _fournis = {dst for _s, dst in _IMAGES[which]["stage"]}
        with open(os.path.join(root, _dockerfile), "r", errors="replace") as _f:
            _lignes = _f.read().splitlines()
        _absents = []
        for _l in _lignes:
            # COPY [--opt…] <src…> <dst> : TOUTES les sources, pas seulement la forme à une source — la
            # forme multiple (bobi-gui : `COPY uihost.c sandbox.h atom_wire.h /src/`) passait sans contrôle,
            # et atom_wire.h a manqué au staging sans que rien ne le dise (2026-10-18).
            _toks = _l.split()
            if len(_toks) < 3 or _toks[0].upper() != "COPY" or any(t.startswith("--from") for t in _toks):
                continue
            _srcs = [t for t in _toks[1:-1] if not t.startswith("--")]
            for _src in (s.strip('"') for s in _srcs):
                if _src not in _fournis and not any(d.startswith(_src.rstrip("/") + "/")
                                                    for d in _fournis):
                    _absents.append(_src)
        if _absents:
            raise FileNotFoundError(
                "Dockerfile de l'image « %s » : %s COPY-é(s) mais absent(s) du contexte de build. "
                "Ajouter l'entrée correspondante dans _IMAGES[\"%s\"][\"stage\"] "
                "(app/routes/images.py) — un COPY sans staging rend l'image inconstruisible."
                % (which, ", ".join(_absents), which))

    # Couche fine (base_from) : on réécrit le `ARG BASE_IMAGE=` du Dockerfile vers l'image_tag
    # COURANT de l'image parente (ex. compute) au lieu de dépendre de la valeur figée dans le
    # fichier — sinon un bump de l'image parente désync silencieusement (FROM inexistant en local
    # → pull docker.io → échec d'auth). Repli : si rien à réécrire, le Dockerfile passe tel quel.
    base_from = _IMAGES[which].get("base_from")
    base_tag = _image_tag(base_from) if base_from else None
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for src, dst in _IMAGES[which]["stage"]:
            path = os.path.join(root, src)
            if base_tag and dst == "Dockerfile":
                with open(path, "rb") as f:
                    data = re.sub(rb'(?m)^(ARG\s+BASE_IMAGE=).*$',
                                  b'\\1' + base_tag.encode(), f.read())
                info = tarfile.TarInfo(name=dst)
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
            else:
                tar.add(path, arcname=dst)
    return buf.getvalue()

def _build_is_local():
    """Vrai si on build sur l'hôte LOCAL du contrôleur (docker en subprocess) au lieu d'un nœud.
    Dérive de `_build_target()` (réglage `image_build_node` explicite, repli `image_build_local` /
    nœud unique). Permet de builder + push/load vers les nœuds sans registry."""
    return _build_target()[0] == "local"

def _docker_local_present(tag):
    try:
        return subprocess.run(["docker", "image", "inspect", tag], stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, timeout=20).returncode == 0
    except Exception:
        return False

def _present_on_build_target(tag, force=False):
    """L'image `tag` est-elle présente LÀ OÙ L'ON BUILDE ?
    ★ Un nœud enrôlé façon B3-1 n'a PLUS de root-SSH depuis le contrôleur (le build passe par
    l'agent) : `_image_present` (ssh `docker image inspect`) y répond TOUJOURS « absente », et un
    build parfaitement réussi était rapporté « échec build : … » avec, en queue de message, la
    trace d'un build qui se termine par « naming to … done » (bug vécu sur r620-3, 2026-08-19).
    On interroge donc l'INVENTAIRE AGENT dès que le nœud en a un ; le repli ssh ne sert plus qu'aux
    nœuds legacy sans agent. `force` = bypass du cache TTL (à réserver au verdict de fin de build ;
    le polling de statut doit garder le cache)."""
    kind, node = _build_target()
    if kind == "local":
        return _docker_local_present(tag)
    if node and node.get("agent_url"):
        return _image_present_node(node, tag, force=force)
    return _image_present((node or {}).get("host"), tag)

# ── Derived builds: the FROM must be on the build target ─────────────────────────────
# A thin layer (`base_from`) is built FROM one of our own images, which lives on no registry.
# When it is missing locally, Docker looks for it on Docker Hub and answers « pull access
# denied, repository does not exist or may require authorization ». The message says
# AUTHORIZATION; the cause is AVAILABILITY. The tester went to check registry credentials —
# the exact opposite of the cause (acceptance run, r620-3/r620-1, 2026-08-21).
_REGISTRY_DENIAL_RE = re.compile(r"pull access denied|repository does not exist|"
                                 r"may require authoriz|manifest unknown|manifest for .{0,80}"
                                 r"not found", re.I)
_OUR_IMAGE_REF_RE = re.compile(r"\bbobi-[a-z0-9.+-]*:[A-Za-z0-9][\w.+-]*")


def _base_image_state(which, node=None, local=False):
    """Is the `FROM` base image of this thin layer present WHERE THE BUILD WILL RUN?

    Returns `(state, base_tag, where)`. `state` is True / False / **None = NOT MEASURED**, and
    the three are distinct on purpose: claiming « base image missing » because an agent did not
    answer would replace one misleading message with another one, and send the operator to
    distribute an image that is already there. Callers let the build run on None — it will then
    fail on its own, with a message `_explain_registry_denial` can still read.

    `base_tag` is None when the image derives from nothing, and `state` is then True: there is no
    `FROM` of ours to satisfy. The tag checked here is the one `_stage_tar` writes into the staged
    Dockerfile (`ARG BASE_IMAGE=`), so it is the reference Docker will really resolve.
    """
    spec = _IMAGES.get(which) or {}
    bf = spec.get("base_from")
    if not bf:
        return True, None, ""
    base_tag = _image_tag(bf)
    if local:
        try:
            rc = subprocess.run(["docker", "image", "inspect", base_tag],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                timeout=20).returncode
        except Exception:
            return None, base_tag, "localement"     # docker unreachable: not measured
        return (rc == 0), base_tag, "localement"
    where = str((node or {}).get("name") or (node or {}).get("host") or "?")
    if not (node or {}).get("agent_url"):
        # Legacy node without an agent: the only read left is ssh `docker image inspect`, which is
        # precisely what answered « absent » on a node whose root-SSH was gone (2026-08-19). We
        # abstain rather than block a legitimate build on a read known to be unreliable here.
        return None, base_tag, where
    imgs, err = _node_image_inventory(node, force=True)
    if err:
        return None, base_tag, where
    return any((i.get("tag") or "") == base_tag for i in imgs), base_tag, where


def _base_missing_message(base_tag, node_name=None):
    """CANONICAL FRENCH form of the refusal — fallback only: the journal, and a client that does
    not know the key. What the screen shows is composed from `BaseImageMissing.key`.

    ⚠ `node_name` is a DATUM, not a sentence fragment. « localement » is a French adverb, so it
    cannot travel as a parameter: the locality picks the KEY, exactly as the build-success alerts
    already do (`alert.image.buildee_locale` / `_noeud`).
    """
    ou = ("sur le nœud %s" % node_name) if node_name else "localement"
    return ("image de base « %s » ABSENTE %s : ce build en dérive (FROM). Docker irait la "
            "chercher sur Docker Hub et échouerait sur « pull access denied » — un message "
            "d'autorisation pour une cause de disponibilité. Distribuer d'abord « %s » "
            "(Réglages → Images), puis relancer ce build." % (base_tag, ou, base_tag))


class BaseImageMissing(RuntimeError):
    """A derived build refused because its `FROM` is not on the target.

    Carries the i18n keys and their params so the sentence is composed AT READ TIME: a build
    status is polled by N users who do not share a language, and the alert is read days later.
    `str(e)` keeps the canonical French form (journal, older client).
    """

    def __init__(self, base_tag, node_name=None):
        self.base_tag = base_tag
        self.node_name = node_name
        self.key = ("settings.img.base_absente_noeud" if node_name
                    else "settings.img.base_absente_locale")
        self.alert_key = ("alert.image.base_absente_noeud" if node_name
                          else "alert.image.base_absente_locale")
        self.params = {"base": base_tag}
        if node_name:
            self.params["n"] = node_name
        super().__init__(_base_missing_message(base_tag, node_name))


def _explain_registry_denial(tail):
    """Append the real cause when Docker blames a registry for one of OUR OWN images.

    Belt and braces behind `_base_image_state`: it covers the cases the pre-flight cannot judge
    (abstention, or a `FROM` written in a Dockerfile without a `base_from` in `_IMAGES`). A denial
    that names NO `bobi-*` reference is left untouched — `debian:13` or an NVIDIA base really can
    fail on the registry, and reinterpreting that would be the same mistake in reverse.
    """
    if not tail or not _REGISTRY_DENIAL_RE.search(tail):
        return tail
    refs = sorted(set(_OUR_IMAGE_REF_RE.findall(tail)))
    if not refs:
        return tail
    return (tail + "\n\n★ CAUSE PROBABLE, ET CE N'EST PAS UN PROBLÈME D'AUTORISATION : "
            "%s est une image À NOUS, elle n'existe sur aucun registre. Docker ne l'a pas "
            "trouvée en local, l'a cherchée sur Docker Hub, et Hub répond « accès refusé » pour "
            "un dépôt qui n'existe pas. Ce build en dérive (FROM) : distribuer d'abord cette "
            "image sur la cible du build (Réglages → Images), puis relancer. Il n'y a pas "
            "d'identifiant de registre à vérifier." % ", ".join("« %s »" % r for r in refs))


def _build_local_stream(ctx_bytes, tag, on_line, timeout=2400):
    """Build LOCAL : extrait le contexte (tar.gz de _stage_tar) dans un tmpdir et lance
    `docker build` en subprocess, en streamant la sortie ligne à ligne. Retourne (rc, tail)."""
    import io, tarfile, tempfile, shutil, collections
    d = tempfile.mkdtemp(prefix="bobi-img-")
    tail = collections.deque(maxlen=80)
    try:
        with tarfile.open(fileobj=io.BytesIO(ctx_bytes), mode="r:gz") as t:
            t.extractall(d)   # noqa: S202 (contexte produit par nous)
        env = dict(os.environ, DOCKER_BUILDKIT="1")
        p = subprocess.Popen(["docker", "build", "--progress=plain", "-t", tag,
                              "-f", os.path.join(d, "Dockerfile"), d],
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env)
        for raw in p.stdout:
            line = raw.decode(errors="replace").rstrip("\n")
            tail.append(line)
            try: on_line(line)
            except Exception: pass
        p.wait(timeout=timeout)
        return p.returncode, "\n".join(tail)
    finally:
        shutil.rmtree(d, ignore_errors=True)

# Parsers de la sortie `docker build --progress=plain` (buildkit) :
#  · étape Dockerfile     : `#12 [ 9/15] RUN …`  → numéro d'étape + commande
#  · sous-progression ninja: `[1234/2451] Compiling …` (DPDK/MTL = meson+ninja) → barre fine
_STEP_RE  = re.compile(r'^#\d+\s+\[\s*(\d+)/(\d+)\]\s+(.*)$')
_NINJA_RE = re.compile(r'\[(\d+)/(\d+)\]\s+(Compiling|Linking|Generating|Installing)')

def _materialize_image_tar(which, tag, dest, build_node=None):
    """Écrit le tar de l'image `tag` dans `dest` depuis l'HÔTE DE BUILD : `docker save` local si build
    local, sinon export depuis le nœud de build (relais, sans Docker côté orchestrateur). `build_node`
    explicite (worker) sinon résolu via `_build_target()` (enrôlement/provision). (ok, msg)."""
    import subprocess as _sp
    from .. import node_driver as _nd
    bnode = build_node
    if bnode is None:
        kind, bnode = _build_target()
        if kind != "node":
            bnode = None
    if bnode:
        return _nd.export_image(bnode, tag, dest)
    ok = _sp.run(["docker", "save", "-o", dest, tag]).returncode == 0
    return (ok, "docker save local" if ok else "docker save local échoué (image présente côté contrôleur ?)")


def _tar_config(tar_path):
    """Image ID of the freshly built tar, or None when unreadable (then it is published again).

    The tag alone does not say the image is the same: a plugin is rebuilt under the same version
    while it is iterated on. On 2026-12-05 a rebuilt bobi-mtl:0.108.11 was skipped as "already
    published" and both nodes pulled the previous build by its digest."""
    from .. import oci_push
    try:
        return oci_push.tar_config_digest(tar_path)
    except Exception:
        return None


def _publish_to_registry(tag, tar_path):
    """Publish the image to the internal registry when it is usable. → digest, or None (the tar
    path is then used, as before the registry). A failure is SAID, never swallowed: a node that
    silently fell back to the tar would no longer be identified by its digest."""
    from .. import registry
    if not registry.usable():
        return None
    known = registry.expected_digest(tag)
    if known and registry.remote_digest(tag) == known:
        built = _tar_config(tar_path)
        if built and registry.published_config(tag) == built:
            return known              # this very image already published: no need to recompress gigabytes
    ok, res = registry.publish_tar(tag, tar_path)
    if ok:
        return res
    db_add_alert("alert.image.registre_publication", "warning", kind="prep",
                 params={"tag": tag, "m": res})
    return None


def _deliver(node, tag, tar_path, digest):
    """Put `tag` on `node`: pull BY DIGEST from the registry when it was published there, else
    (or on a failed pull) load the tar. → (ok, message)."""
    from .. import node_driver as _nd, registry
    arch = registry.missing_platform(node, tag)
    if arch:
        db_add_alert("alert.image.architecture_absente", "warning", node_id=node.get("id"), kind="prep",
                     params={"tag": tag, "n": node.get("name"), "arch": arch,
                             "have": ", ".join(registry.platforms(tag) or [])})
        return False, "no %s image for %s" % (arch, tag)
    if digest:
        ok, msg = registry.node_pull(node, tag, digest)
        if ok:
            return True, digest
        db_add_alert("alert.image.registre_tirage", "warning", node_id=node.get("id"), kind="prep",
                     params={"tag": tag, "n": node.get("name"), "m": msg})
    return _nd.load_image_file(node, tag, tar_path)


_rollback = {}      # which → {status, msg, nodes}


def rollback_image(which, tag):
    """Make `tag` (an older version kept in the registry) the version every node runs again:
    pulled BY DIGEST on each node that needs the image, then recorded as its tag exactly as a
    build would. Running containers keep their image until they are recreated, as after a build.
    → (ok, message)."""
    from .. import registry
    from ..oci_push import split_ref
    spec = _IMAGES.get(which)
    if not spec:
        return False, "unknown image"
    repo, _ref = split_ref(tag)
    if repo != spec["prefix"]:
        return False, "%s is not a version of %s" % (tag, spec["prefix"])
    digest = registry.remote_digest(tag)
    if not digest:
        return False, "%s is not in the registry" % tag
    targets = [n for n in db_get_nodes() if (n.get("agent_url") or "").strip()
               and (_node_needs_image(which, n) if spec.get("node_only") else _node_expects_image(which, n))]
    with _img_lock:
        _rollback[which] = {"status": "running", "msg": tag, "nodes": []}
    results = []
    for n in targets:
        ok, m = registry.node_pull(n, tag, digest)
        if ok and spec.get("node_only"):
            record_node_only_tag(which, n["id"], tag)
        if not ok:
            db_add_alert("alert.image.registre_tirage", "warning", node_id=n.get("id"), kind="prep",
                         params={"tag": tag, "n": n.get("name"), "m": m})
        results.append({"id": n["id"], "name": n.get("name"), "ok": ok, "msg": m})
    if not spec.get("node_only"):
        _autofill_nodes_image(which, tag)          # writes the tag only where the image IS
    n_ko = sum(1 for r in results if not r["ok"])
    db_add_alert("alert.image.retour_arriere", "info" if not n_ko else "warning", kind="prep",
                 params={"tag": tag, "ok": len(results) - n_ko, "tot": len(results)})
    with _img_lock:
        _rollback[which] = {"status": "ok" if not n_ko else "error", "msg": tag, "nodes": results}
    return not n_ko, "%d/%d" % (len(results) - n_ko, len(results))


def _distribute_image(which, tag, build_node):
    """Distribue les BITS de l'image `tag` à tous les nœuds qui l'exécutent (capacité == `which`),
    SAUF le nœud de build (il l'a déjà). Matérialise le tar UNE fois (`_materialize_image_tar`) puis
    `load_image_file` sur chaque cible. `mtl` (node_only) exclu (build par-nœud).

    Renvoie `(n_ok, n_fail, msg, echecs)` — `echecs` = [(nom du nœud, raison), …].
    Le 4ᵉ terme existe parce qu'un COMPTE n'est pas actionnable : « 1 échec(s) » se lit comme un
    détail, et le nœud resté en retard ne se manifeste qu'au premier build DÉRIVÉ, sous la forme
    d'un `pull access denied` qui accuse le registre (recette 2026-08-21, r620-1 éteint pendant la
    distribution). L'appelant doit pouvoir NOMMER les nœuds dans sa synthèse."""
    import os, tempfile
    from .. import node_driver as _nd
    spec = _IMAGES.get(which) or {}
    if spec.get("node_only"):
        return (0, 0, "node_only — pas de distribution", [])
    targets = [n for n in db_get_nodes()
               if (n.get("agent_url") or "").strip()
               and not (build_node and n.get("id") == build_node.get("id"))
               and which in _nd.node_capabilities(n)]
    if not targets:
        return (0, 0, "aucun nœud cible", [])
    tmp = tempfile.NamedTemporaryFile(prefix="bobi-dist-", suffix=".tar", delete=False)
    tmp.close()
    try:
        ok, msg = _materialize_image_tar(which, tag, tmp.name, build_node)
        if not ok:
            # Export raté = TOUTES les cibles restent en retard. On comptait `len(targets)` échecs
            # sans nommer personne NI poser la moindre alerte par nœud : le seul chemin où le parc
            # divergeait en silence. Chaque cible est désormais signalée comme les autres.
            echecs = [(n.get("name"), "export image échoué : %s" % msg) for n in targets]
            for n in targets:
                db_add_alert("alert.image.distribution_echouee", "warning", node_id=n.get("id"),
                             kind="prep", params={"tag": tag, "n": n.get("name"),
                                                  "m": "export image échoué : %s" % msg})
            return (0, len(targets), "export image échoué : %s" % msg, echecs)
        n_ok = 0
        echecs = []
        digest = _publish_to_registry(tag, tmp.name)
        for n in targets:
            o, m = _deliver(n, tag, tmp.name, digest)
            if o:
                n_ok += 1
            else:
                echecs.append((n.get("name"), m))
                db_add_alert("alert.image.distribution_echouee", "warning", node_id=n.get("id"),
                             kind="prep", params={"tag": tag, "n": n.get("name"), "m": m})
        detail = " (%s)" % ", ".join(nom or "?" for nom, _m in echecs) if echecs else ""
        return (n_ok, len(echecs), "%d ok / %d échec%s" % (n_ok, len(echecs), detail), echecs)
    finally:
        try:
            os.remove(tmp.name)
        except OSError:
            pass


def _provision_shared_images(node, progress=None):
    """Charge sur `node` les images PARTAGÉES (compute/media/webrtc) requises par ses capacités, depuis
    l'hôte de build. Skippe si le nœud EST l'hôte de build, ou si l'image n'est pas encore buildée (pas
    une erreur). Utilisé à l'enrôlement + via le bouton « Pousser les images partagées ». (n_ok, n_fail).

    `progress(texte)` : appelé à chaque étape. Un push fait 2 Go et dure des MINUTES — sans ce fil,
    l'appelant HTTP rend la main immédiatement et l'utilisateur ne voit rigoureusement rien se passer
    (signalé 2026-08-02). Ce qui est long est ici : `_materialize_image_tar` (export côté contrôleur)
    puis `load_image_file` (transfert + `docker load` côté nœud)."""
    import os, tempfile
    from .. import node_driver as _nd
    kind, bnode = _build_target()
    caps = _nd.node_capabilities(node)
    n_ok = n_fail = 0
    _dire = progress or (lambda _t: None)
    for which in ("compute", "media", "webrtc"):
        if which not in caps:
            continue
        if bnode and node.get("id") == bnode.get("id"):
            continue                                  # build host = ce nœud → image déjà présente
        tag = _image_tag(which)
        _dire("%s : préparation de l'archive…" % tag)
        tmp = tempfile.NamedTemporaryFile(prefix="bobi-prov-", suffix=".tar", delete=False)
        tmp.close()
        try:
            ok, _msg = _materialize_image_tar(which, tag, tmp.name)
            if not ok:
                _dire("%s : pas encore buildée côté contrôleur — ignorée" % tag)
                continue                              # image pas encore buildée → on n'échoue pas
            try:
                _taille = " (%.1f Go)" % (os.path.getsize(tmp.name) / 1e9)
            except OSError:
                _taille = ""
            _dire("%s : transfert vers le nœud%s…" % (tag, _taille))
            o, m = _deliver(node, tag, tmp.name, _publish_to_registry(tag, tmp.name))
            # ★ CONSTATER, PAS CROIRE (2026-08-22). On comptait un succès sur le seul retour de
            # `load_image_file`. Un transfert « ok » qui n'aboutit pas laisse le nœud sans image
            # pendant qu'on annonce l'inverse — et le mensonge ne se voit qu'au premier build
            # dérivé, avec un message d'autorisation trompeur. On relit donc l'inventaire du nœud.
            if o and not _image_present_node(node, tag, force=True):
                o, m = False, "chargement rapporté OK mais l'image reste ABSENTE de l'inventaire du nœud"
            if o:
                n_ok += 1
                _dire("%s : chargée sur le nœud ✓" % tag)
            else:
                n_fail += 1
                _dire("%s : ÉCHEC — %s" % (tag, m))
                db_add_alert("alert.image.provision_echouee", "warning", node_id=node.get("id"),
                             kind="prep", params={"tag": tag, "n": node.get("name"), "m": m})
        finally:
            try:
                os.remove(tmp.name)
            except OSError:
                pass
    return (n_ok, n_fail)


# Combien de temps on surveille l'apparition de l'image APRÈS un suivi HTTP expiré. Le build
# continue sur le nœud : à Horace le 2026-08-19, `bobi-mtl:0.96.0` est sortie 13 min après le
# timeout de 40 min. 30 min laissent de la marge sans immobiliser le statut indéfiniment.
_BUILD_SUIVI_APRES_TIMEOUT_S = 1800


def _build_one(which, node, tag, ctx, key, nname, n_start):
    """Build `tag` on `node` through its agent and CHECK the image is there. → (ok, tail, refus).
    Shared by the per-node build and the build-once path (registry): same pre-flight on the base
    image, same follow-up after a timed-out wait, same anti-false-ok."""
    import time as _t
    from .. import node_driver as _nd
    ok, tail, refus = False, "", None
    try:
        # ★ PRE-FLIGHT, PER NODE. All three thin layers (compute-gpu, gui, decklink) are
        # `node_only`, so this is the only path that ever sees a `base_from`. Failing one node
        # here leaves the others to build: invariant 2 already turns the aggregate to `error`.
        _bstate, _btag, _bwhere = _base_image_state(which, node=node)
        if _bstate is False:
            raise BaseImageMissing(_btag, _bwhere)
        if _bstate is None and _btag:
            # Not measured: we build anyway rather than block on a read we do not have. The
            # failure, if it comes, is still readable — `_explain_registry_denial` names it.
            logging.getLogger(__name__).warning(
                "images: build %s on %s — base image %s not verified (unreadable inventory)",
                tag, nname, _btag)
        rc, tail = _nd.build_image(node, tag, ctx, timeout=2400)
        # ANTI-FAUX-ÉCHEC (2026-08-19, incident Horace) : le timeout ne coupe que l'attente
        # HTTP, jamais le `docker build` du nœud. Déclarer « échec » à cet instant est un
        # MENSONGE qui coûte cher : il invite à relancer, donc à lancer une seconde
        # compilation en parallèle sur un nœud qui porte l'antenne. On surveille l'apparition
        # de l'image au lieu de conclure — c'est exactement ce qu'un opérateur ferait à la
        # main, et ce qui a effectivement récupéré bobi-mtl:0.96.0 ce jour-là.
        if rc == _nd.BUILD_RC_TIMEOUT:
            _fin = _t.time() + _BUILD_SUIVI_APRES_TIMEOUT_S
            with _img_lock:
                _node_img_build[key] = {
                    "status": "building",
                    "msg": "suivi interrompu à %d min — le build CONTINUE sur %s, on surveille "
                           "l'apparition de %s" % (2400 // 60, nname, tag),
                    "start": n_start}
            while _t.time() < _fin and not _image_present_node(node, tag, force=True):
                _t.sleep(30)
            ok = _image_present_node(node, tag, force=True)
            tail = ("image apparue après un suivi interrompu" if ok else
                    "suivi interrompu à %d min et %s toujours absente %d min plus tard — le "
                    "build peut encore tourner sur %s : VÉRIFIER (`ps -eo args | grep \"docker "
                    "build\"`) AVANT de relancer, deux compilations en parallèle sur un nœud "
                    "d'antenne se voient à l'image."
                    % (2400 // 60, tag, _BUILD_SUIVI_APRES_TIMEOUT_S // 60, nname))
        else:
            ok = (rc == 0)
        # Anti-faux-ok : rc=0 ne suffit pas, l'image doit être RÉELLEMENT présente sur ce nœud.
        if ok and not _image_present_node(node, tag, force=True):
            ok, tail = False, ("build rc=0 mais %s introuvable sur %s (faux-ok). %s"
                               % (tag, nname, str(tail)[-400:]))
    except BaseImageMissing as e:
        tail, refus = str(e), e
    except Exception as e:
        tail = str(e)
    return ok, tail, refus


def _build_once_node(which):
    """The node that builds a `node_only` image ONCE for every target, or None (per-node build).
    Only with a usable registry: it is what carries the image to the others, layer by layer. The
    host is the `image_build_node` setting — a machine that does not carry the antenna, ideally.
    Possible since the images stopped carrying the build machine's instruction set (2026-11-28:
    DPDK and libmxl of bobi-mtl were -march=native)."""
    from .. import registry
    if not registry.usable():
        return None
    kind, bnode = _build_target()
    return bnode if kind == "node" and bnode else None


def _build_once(which, tag, ctx, targets, builder):
    """Build on `builder`, publish to the registry, deliver to every target (pull by digest, tar
    if the pull fails). → results as the per-node loop gives them: [{id, name, ok, msg}]."""
    import os, tempfile, time as _t
    bname = str(builder.get("name") or builder["id"])
    bkey = "%d:%s" % (builder["id"], which)
    b_start = _t.time()
    with _img_lock:
        _node_img_build[bkey] = {"status": "building", "msg": "construction unique sur %s" % bname,
                                 "start": b_start}
        if _img_build.get(which, {}).get("status") == "building":
            _img_build[which]["msg"] = "construction unique sur %s, puis tirage par %d nœud(s)" % (
                bname, len(targets))
    ok, tail, refus = _build_one(which, builder, tag, ctx, bkey, bname, b_start)
    if not ok:
        _expl = _explain_registry_denial(str(tail))
        if refus is not None:
            db_add_alert(refus.alert_key, "warning", node_id=builder["id"], kind="prep",
                         params=dict(refus.params, tag=tag))
        else:
            db_add_alert("alert.image.build_noeud_echec", "warning", node_id=builder["id"], kind="prep",
                         params={"tag": tag, "n": bname, "e": _expl[-1200:]})
        msg = "échec build %s sur %s : %s" % (tag, bname, _expl[-1400:])
        with _img_lock:
            _node_img_build[bkey] = {"status": "error", "msg": msg}
        return [{"id": n["id"], "name": str(n.get("name") or n["id"]), "ok": False, "msg": msg}
                for n in targets]
    with _img_lock:
        _node_img_build[bkey] = {"status": "ok", "msg": "%s construite sur %s" % (tag, bname)}
    tmp = tempfile.NamedTemporaryFile(prefix="bobi-once-", suffix=".tar", delete=False, dir="/var/tmp")
    tmp.close()
    results = []
    try:
        eok, emsg = _materialize_image_tar(which, tag, tmp.name, builder)
        digest = _publish_to_registry(tag, tmp.name) if eok else None
        for node in targets:
            nid, nname = node["id"], str(node.get("name") or node["id"])
            key = "%d:%s" % (nid, which)
            if nid == builder["id"]:
                o, m = True, "construite ici"
            elif not eok:
                o, m = False, "export depuis %s impossible : %s" % (bname, emsg)
            else:
                with _img_lock:
                    _node_img_build[key] = {"status": "building", "msg": "tirage depuis le registre…",
                                            "start": _t.time()}
                o, m = _deliver(node, tag, tmp.name, digest)
                if o and not _image_present_node(node, tag, force=True):
                    o, m = False, "%s rapportée chargée mais absente de %s" % (tag, nname)
            if o:
                record_node_only_tag(which, nid, tag)
                nmsg = "%s sur %s (%s)" % (tag, nname, "registre" if digest and nid != builder["id"]
                                           else m)
            else:
                nmsg = "échec %s sur %s : %s" % (tag, nname, m)
                db_add_alert("alert.image.distribution_echouee", "warning", node_id=nid, kind="prep",
                             params={"tag": tag, "n": nname, "m": m})
            with _img_lock:
                _node_img_build[key] = {"status": "ok" if o else "error", "msg": nmsg}
            results.append({"id": nid, "name": nname, "ok": o, "msg": nmsg})
    finally:
        try:
            os.remove(tmp.name)
        except OSError:
            pass
    return results


def _build_node_only_worker(which):
    """Build d'une image `node_only` (bobi-mtl, bobi-compute-gpu) : PAS sur le nœud de build global
    (réglage `image_build_node`, pertinent seulement pour les images partagées build-once+push) mais
    sur CHAQUE nœud qui en a besoin, déduit de la CAPACITÉ requise (`_image_target_nodes`).

    Trois invariants (bug de prod 2026-07 : bobi-compute-gpu:0.6 buildée sur dl360-1, ABSENTE de
    dell-1 — le seul nœud GPU — et pourtant annoncée « à jour » sur les DEUX nœuds) :
      1. le champ de version `nodes.<field>` n'est renseigné QUE sur un nœud où l'image a été
         effectivement construite ET vérifiée présente (jamais d'autofill flotte) ;
      2. statut PAR NŒUD (partagé avec le build par-nœud de `nodes.py`, même clé `_node_img_build`),
         et l'agrégat passe en `error` dès qu'UN nœud échoue — pas d'« ok » global masquant un trou ;
      3. aucun nœud cible → erreur explicite, on ne build PAS au hasard sur le nœud de build."""
    import time as _t
    tag = _image_tag(which)
    spec = _IMAGES[which]
    start = _t.time()
    targets = _image_target_nodes(which)
    if not targets:
        cap = spec.get("cap") or which
        with _img_lock:
            _img_build[which] = {
                "status": "error",
                "msg": "aucun nœud cible pour %s : aucun nœud enrôlé (avec agent) n'a la capacité "
                       "« %s » (ni le drapeau %s). Image NON construite." % (tag, cap, spec.get("cap_flag"))}
        db_add_alert("alert.image.build_aucun_noeud", "warning", kind="prep",
                     params={"tag": tag, "cap": cap})
        return
    names = ", ".join(str(n.get("name") or n.get("id")) for n in targets)
    with _img_lock:
        _img_build[which] = {"status": "building",
                             "msg": "build par-nœud sur %d nœud(s) : %s" % (len(targets), names),
                             "nodes": []}
    try:
        ctx = _stage_tar(which)
    except BaseImageMissing as e:
        with _img_lock:
            _img_build[which] = {"status": "error", "msg": str(e),
                                 "msg_key": e.key, "msg_params": e.params}
        # ★ THE `return` THAT WAS MISSING (2026-11-13). Without it, execution fell through to the
        # loop below with `ctx` unbound — a NameError that OVERWROTE the one clear message of the
        # whole function (« base image <tag> absent from the node ») with a Python traceback.
        return
    except Exception as e:
        with _img_lock:
            _img_build[which] = {"status": "error", "msg": str(e)}
        return
    # Registry usable → built ONCE on the build host, published, pulled by every target (2026-11-28).
    # Otherwise, as before: built on every node that runs it.
    once = _build_once_node(which)
    results = _build_once(which, tag, ctx, targets, once) if once else []
    for node in ([] if once else targets):
        nid = node["id"]
        nname = str(node.get("name") or nid)
        key = "%d:%s" % (nid, which)
        n_start = _t.time()
        with _img_lock:
            _node_img_build[key] = {"status": "building", "msg": "build sur le nœud (agent)…",
                                    "start": n_start}
            if _img_build.get(which, {}).get("status") == "building":
                _img_build[which]["msg"] = "build sur %s (%d/%d)…" % (
                    nname, len(results) + 1, len(targets))
        ok, tail, refus = _build_one(which, node, tag, ctx, key, nname, n_start)
        dur = int(_t.time() - n_start)
        _min, _sec = dur // 60, dur % 60
        if ok:
            # Le tag n'est écrit QUE sur ce nœud, et seulement parce que l'image y est présente.
            record_node_only_tag(which, nid, tag)
            nmsg = "%s buildée sur %s en %dm%02ds" % (tag, nname, _min, _sec)
            db_add_alert("alert.image.build_noeud_ok", "info", node_id=nid, kind="prep",
                         params={"tag": tag, "n": nname, "min": _min, "sec": _sec})
        else:
            # The alert carries the EXPLAINED text too: the banner and the alert list are two
            # surfaces of the same failure, and the raw Docker wording is the misleading one.
            _expl = _explain_registry_denial(str(tail))
            nmsg = "échec build %s sur %s : %s" % (tag, nname, _expl[-1400:])
            if refus is not None:
                # Our own refusal: a key and its values, never a French sentence stuffed into a
                # parameter — this one is readable in the reader's language, days later included.
                db_add_alert(refus.alert_key, "warning", node_id=nid, kind="prep",
                             params=dict(refus.params, tag=tag))
            else:
                db_add_alert("alert.image.build_noeud_echec", "warning", node_id=nid, kind="prep",
                             params={"tag": tag, "n": nname, "e": _expl[-1200:]})
        with _img_lock:
            _node_img_build[key] = {"status": "ok" if ok else "error", "msg": nmsg}
            if refus is not None:
                _node_img_build[key]["msg_key"] = refus.key
                _node_img_build[key]["msg_params"] = refus.params
        results.append({"id": nid, "name": nname, "ok": ok, "msg": nmsg})
    # Nettoyage du MENSONGE inverse : l'ancien autofill flotte a laissé le tag d'une image node_only
    # sur des nœuds qui ne l'exécutent pas et ne l'ont jamais eue (ex. `nodes.image = bobi-mtl:x` sur
    # un nœud sans io2110). On efface le champ sur les nœuds hors cible dont la valeur porte le
    # préfixe de CETTE image — jamais une valeur d'une autre image.
    tgt_ids = {n["id"] for n in targets}
    pfx = spec["prefix"] + ":"
    for n in db_get_nodes():
        if n["id"] in tgt_ids:
            continue
        cur = (n.get(spec["field"]) or "").strip()
        if cur.startswith(pfx) and not _image_present_node(n, cur):
            db_update_node(n["id"], **{spec["field"]: ""})
            db_add_alert("alert.image.tag_efface", "warning", node_id=n.get("id"), kind="prep",
                         params={"tag": cur, "n": n.get("name")})
    n_ok = sum(1 for r in results if r["ok"])
    n_ko = len(results) - n_ok
    dur = int(_t.time() - start)
    import datetime as _dt
    detail = " · ".join(("✓ " if r["ok"] else "✕ ") + r["name"] for r in results)
    msg = "%s : %d/%d nœud(s) OK en %dm%02ds — %s" % (tag, n_ok, len(results), dur // 60,
                                                      dur % 60, detail)
    with _img_lock:
        _img_build[which] = {"status": "ok" if n_ko == 0 else "error", "msg": msg,
                             "built_at": _dt.datetime.now().strftime("%H:%M:%S"),
                             "nodes": results}
    if n_ko:
        db_add_alert("alert.image.build_incomplet", "error", kind="prep",
                     params={"tag": tag, "n_ko": n_ko, "n_tot": len(results), "detail": detail})


def _build_image_worker(which):
    import shlex as _sh, time as _t
    if _IMAGES[which].get("node_only"):
        # node_only = build PAR NŒUD porteur de la capacité (jamais sur le nœud de build global).
        return _build_node_only_worker(which)
    # ⚠ CE THREAD EST LE SEUL À POUVOIR SORTIR `_img_build` DE L'ÉTAT « building ». S'il meurt
    # sur une exception, l'écran reste à « en cours » indéfiniment et personne ne sait pourquoi
    # — un refus qui se présente comme une attente est pire qu'un refus. `_image_tag` LÈVE
    # désormais sur un meta.json incohérent : il faut donc le dire.
    try:
        tag = _image_tag(which)
    except Exception as e:
        with _img_lock:
            _img_build[which] = {"status": "error", "msg": str(e)}
        logging.getLogger(__name__).warning("images: build %s refusé — %s", which, e)
        return
    host = _build_host()
    local = _build_is_local()
    build_node = None       # nœud de build (si build sur un nœud) → source d'export pour la distribution
    if not local and not host:
        with _img_lock:
            _img_build[which] = {"status": "error", "msg": "aucun hôte de build (Build → « Construire sur »)"}
        return
    start = _t.time()
    with _img_lock:
        _img_build[which] = {"status": "building", "msg": "préparation du contexte…",
                             "step": None, "step_total": None, "phase": "", "sub_done": None,
                             "sub_total": None, "pct": None, "elapsed": 0}
    st = {"step": None, "total": None, "phase": "", "sd": None, "stt": None}
    def _on_line(line):
        m = _STEP_RE.match(line)
        if m:
            st["step"], st["total"] = int(m.group(1)), int(m.group(2))
            st["phase"] = m.group(3).strip()[:90]
            st["sd"] = st["stt"] = None        # nouvelle étape → on remet la sous-barre à zéro
        else:
            mn = _NINJA_RE.search(line)
            if mn:
                st["sd"], st["stt"] = int(mn.group(1)), int(mn.group(2))
        el = int(_t.time() - start)
        parts = []
        if st["step"]:  parts.append("étape %d/%d" % (st["step"], st["total"]))
        if st["phase"]: parts.append(st["phase"])
        if st["stt"]:   parts.append("%d/%d fichiers" % (st["sd"], st["stt"]))
        with _img_lock:
            b = _img_build.get(which)
            if not b or b.get("status") != "building":
                return
            b["msg"] = " · ".join(parts) or "build en cours…"
            b["step"], b["step_total"], b["phase"] = st["step"], st["total"], st["phase"]
            b["sub_done"], b["sub_total"] = st["sd"], st["stt"]
            b["pct"] = round(st["sd"] / st["stt"] * 100) if st["stt"] else None
            b["elapsed"] = el
    try:
        # ★ PRE-FLIGHT: the `FROM` of a thin layer must be present on the target (cf.
        # `_base_image_state`). Kept here too, although no SHARED image has a `base_from` today:
        # the day one gains it, this path must not be the one that forgot.
        _bstate, _btag, _bwhere = _base_image_state(
            which, node=(None if local else db_get_node_by_host(host)), local=local)
        if _bstate is False:
            raise BaseImageMissing(_btag, None if local else _bwhere)
        ctx = _stage_tar(which)
        if local:
            # Build LOCAL (subprocess docker) — contrôleur sur box Docker autonome / bare Debian.
            rc, tail = _build_local_stream(ctx, tag, _on_line, timeout=2400)
            present = _docker_local_present(tag)
            where = "localement"
        else:
            # B3-1 : si l'hôte est un NŒUD-AGENT → build via l'agent (POST contexte tar, plus de
            # root-SSH ; pas de stream live → message « build en cours… » jusqu'au résultat). Sinon
            # SSH brut (legacy) : extrait le contexte dans un tmpdir, build progress=plain streamé.
            from .. import node_driver as _nd
            _node = db_get_node_by_host(host)
            if _node and _node.get("agent_url"):
                build_node = _node
                with _img_lock:
                    if _img_build.get(which, {}).get("status") == "building":
                        _img_build[which]["msg"] = "build sur le nœud (agent)…"
                rc, tail = _nd.build_image(_node, tag, ctx, timeout=2400)
            else:
                remote = ('D=$(mktemp -d) && tar -xzf - -C "$D" && '
                          'DOCKER_BUILDKIT=1 docker build --progress=plain -t %s -f "$D/Dockerfile" "$D"; '
                          'rc=$?; rm -rf "$D"; exit $rc'
                          % _sh.quote(tag))
                rc, tail = _ssh_stream(host, remote, ctx, _on_line, timeout=2400)
            present = _present_on_build_target(tag, force=True)
            where = host
        if rc == 0 and present:
            # No alert on this first pass: the other nodes cannot have the bits yet, so every one
            # of them would be reported « not confirmed » seconds before receiving the image
            # (dell-1, 2026-11-07 20:43, 18 s before its distribution succeeded).
            filled = _autofill_nodes_image(which, tag, alert=False)
            # Auto-distribution des BITS aux nœuds concernés (sauf le nœud de build).
            with _img_lock:
                if _img_build.get(which, {}).get("status") == "building":
                    _img_build[which]["msg"] = "distribution aux nœuds…"
            d_ok, d_fail, _dmsg, d_echecs = _distribute_image(which, tag, build_node)
            # ★ SECOND PASSAGE, APRÈS LA DISTRIBUTION (2026-09-08). Le premier ne pouvait
            # renseigner QUE le nœud de build : à ce moment-là, les bits ne sont arrivés nulle
            # part ailleurs, et la garde de 2026-08-21 refuse — à raison — d'inscrire un tag
            # qu'elle n'a pas vu sur le nœud. Conséquence, mesurée le 2026-09-08 : après un build
            # réussi ET distribué à 3 nœuds, un seul avait le nouveau tag en base ; les autres
            # continuaient d'exécuter l'ANCIENNE image, avec les bits neufs sur leur disque. Il
            # fallait un DEUXIÈME build du même tag pour que la flotte l'adopte — et rien ne le
            # disait. La garde était juste, c'est le moment de l'appel qui ne l'était pas.
            filled += _autofill_nodes_image(which, tag)
            # Les NOMS, pas le compte : c'est ce qui dit à l'exploitant quel nœud rallumer.
            d_noms = ", ".join(nom or "?" for nom, _m in d_echecs)
            import datetime as _dt
            _ts = _dt.datetime.now().strftime("%H:%M:%S")
            _dur = int(_t.time() - start)
            dist_note = (" · distribuée à %d nœud(s)" % d_ok if d_ok else "") + \
                        (" · %d échec(s) distribution : %s" % (d_fail, d_noms) if d_fail else "")
            with _img_lock:
                _img_build[which] = {"status": "ok",
                                     "msg": "%s buildée %s en %dm%02ds%s%s" % (tag, where,
                                            _dur // 60, _dur % 60,
                                            (" · renseignée sur %d nœud(s)" % filled) if filled else "",
                                            dist_note),
                                     "built_at": _ts}
            # « localement » n'est pas une donnée (adverbe FR) : deux clés selon l'hôte de build,
            # plutôt qu'un fragment français glissé dans un paramètre. Les compteurs (renseignée/
            # distribuée/échecs) restent toujours affichés (donnée pure), au lieu d'être omis à zéro.
            _params = {"tag": tag, "filled": filled or 0, "d_ok": d_ok or 0, "d_fail": d_fail or 0}
            # Deux clés COMPLÈTES plutôt qu'un fragment optionnel en paramètre : la variante « avec
            # échecs » nomme les nœuds ET monte en `warning` — un parc qui diverge n'est pas un
            # `info`. Le paramètre `noms` est une donnée pure (des noms de nœuds), jamais une phrase.
            if d_fail:
                _params["noms"] = d_noms
            _cle = ("alert.image.buildee_locale" if where == "localement"
                    else "alert.image.buildee_noeud") + ("_echecs" if d_fail else "")
            if where != "localement":
                _params["n"] = where
            db_add_alert(_cle, "warning" if d_fail else "info", kind="prep", params=_params)
            if which == "webrtc":
                # Single-node install: the gateway now has its image and nowhere else to go
                # (services/webrtc_gateway `auto_deploy`). The service may be absent: no-op then.
                from .. import core_plugins as _cp
                _wg = (_cp._entry("webrtc_gateway") or {}).get("module")
                if _wg is not None and hasattr(_wg, "auto_deploy_async"):
                    _wg.auto_deploy_async("image_built")
        else:
            with _img_lock:
                _img_build[which] = {"status": "error",
                                     "msg": "échec build : " + _explain_registry_denial(tail)[-1400:]}
    except Exception as e:
        with _img_lock:
            _img_build[which] = {"status": "error", "msg": str(e)}

@bp.route("/api/images/status", methods=["GET"])
@require_perm("settings.edit")
def api_images_status():
    host = _build_host()
    local = _build_is_local()
    # `_order` is served so the browser stops keeping its own list (see IMAGE_ORDER).
    out = {"_host": "local" if local else host, "_order": list(IMAGE_ORDER)}
    for which, spec in _IMAGES.items():
        tag = _image_tag(which)
        with _img_lock:
            bs = dict(_img_build[which])
        building = bs["status"] == "building"
        node_only = bool(spec.get("node_only"))
        # node_only : la présence se juge SUR LES NŒUDS QUI EN ONT BESOIN (inventaire agent, caché),
        # pas sur l'hôte de build global — c'est exactement le mensonge « à jour » du bug de prod.
        nodes_state = None
        if node_only:
            nodes_state = [{"id": n["id"], "name": n.get("name"),
                            "present": (True if building else _image_present_node(n, tag))}
                           for n in _image_target_nodes(which)]
            present = bool(nodes_state) and all(n["present"] for n in nodes_state)
        elif building:
            present = True                     # on évite l'inspect quand un build tourne (poll rapide)
        else:
            present = _present_on_build_target(tag)
        out[which] = {"tag": tag, "label": spec["label"],
                      "present": present,
                      "nodes": nodes_state,
                      "targets": (len(nodes_state) if nodes_state is not None else None),
                      "node_only": node_only,
                      "status": bs["status"], "msg": bs["msg"],
                      # Key + values: the banner composes the sentence in the reader's language.
                      "msg_key": bs.get("msg_key"), "msg_params": bs.get("msg_params"),
                      "built_at": bs.get("built_at"),
                      # Avancement live (build streamé) — null hors build.
                      "step": bs.get("step"), "step_total": bs.get("step_total"),
                      "phase": bs.get("phase"), "pct": bs.get("pct"),
                      "sub_done": bs.get("sub_done"), "sub_total": bs.get("sub_total"),
                      "elapsed": bs.get("elapsed")}
    return jsonify(out)

@bp.route("/api/images/build", methods=["POST"])
@require_perm("settings.edit")
def api_images_build():
    which = (request.json or {}).get("which") or "all"
    # 'all' ne build PAS les images node_only (MTL, compute-gpu) : elles se construisent sur CHAQUE
    # nœud porteur de la capacité (long : clone MTL/CUDA) → build explicite seulement.
    targets = ([w for w in _IMAGES if not _IMAGES[w].get("node_only")] if which == "all"
               else [which])
    started = []
    for w in targets:
        if w not in _IMAGES:
            continue
        with _img_lock:
            if _img_build[w]["status"] == "building":
                continue
            _img_build[w] = {"status": "building", "msg": "en file…"}
        threading.Thread(target=_build_image_worker, args=(w,), daemon=True).start()
        started.append(w)
    return jsonify({"started": started})
