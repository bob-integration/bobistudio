# Streamer, moniteur par utilisateur et passerelle WebRTC

Sorti de `CLAUDE.md` le 2026-11-30, revérifié contre le code ce jour-là.

## streamer (ex-worker_udp) : schéma multi-destinations

`deploy_config.params` d'un `streamer` :
`{shm_name, audio_shm, video:{codec(h264|h265),bitrate,preset,gop,width,height,fps},
audio:{enabled,codec,bitrate,tracks}, destinations:[{type:udp|srt|webrtc, …}]}`.

- `scripts.normalize_worker_udp_params()` (nom conservé) **migre l'ancien schéma plat**
  (`dest_ip`/`dest_port`/`bitrate`/…). Il est appelé par le hook de déploiement du plugin
  (`plugins/streamer/hooks.py`) et par `app/routes/streams_api.py` : un vieux conteneur tourne
  sans être réenregistré, et il est migré au déploiement suivant.
- **La page Streams (`/streams`) est l'éditeur riche** (encodage + destinations).
- Un seul encodage ffmpeg, distribué par le muxer `tee` : UDP et SRT en mpegts, plus une branche
  `rtsp`/`whip` pour WebRTC. `onfail=ignore` sur chaque branche : une destination morte ne tue
  pas les autres.
- Colonnes `source` / `shm_out` : posées par le hook `source_shm` du plugin
  (`source = shm_name (+ audio_shm)`, `shm_out = udp h:p · srt h:p · webrtc:path`).

**Audio** : entrée 8 canaux (L24/48k), câblée par la page Câbles (`_apply_wire` `kind=audio` →
`params.audio_shm`). `audio.tracks` = liste de pistes, chacune 1 canal (mono) ou 2 (stéréo) parmi
les 8 (indices 0-based) ; par défaut une piste stéréo ch0-1. Mappage par `-filter_complex`
(`pan`/`asplit`). Codec par destination : **AAC** (toutes les pistes) pour UDP/SRT, **Opus**
(1re piste seulement) pour WebRTC ; routage par `tee select=<indices>`.

**Calage A/V** : l'échantillon n écrit vers ffmpeg est l'échantillon du bus d'index A0 + n, où A0
est l'instant TAI du contenu de la trame 0 de cet encodeur. Un bloc absent du bus (source coupée,
anneau dépassé) est remplacé par du silence à sa place : la ligne de temps ne glisse jamais.
Détail et mesures : commentaire « ANCRE A/V » dans `plugins/streamer/script.py`.

**Résolution** : `video.width`/`height` à `0` = suivre l'entrée, sans mise à l'échelle. Le format
d'entrée (entrelacement compris) est lu dans le flowDef du flux MXL (`_detect_dims`).

## Moniteur WebRTC par utilisateur (`app/monitor.py`)

Panneau latéral global (`templates/layout.html`, objet JS `window.MXLMonitor`), présent sur
toutes les pages.

- **Un encodeur par utilisateur** : un conteneur `streamer` (hostname `monitor-u<uid>`) qui
  pousse un chemin WebRTC fixe `monitor-u<uid>` vers la passerelle. Créé au premier usage.
- Re-pointé sur n'importe quel shm par les boutons « Monitoring » des pages productrices
  (`MXLMonitor.send(shm, label)` ou `MXLMonitor.monitorVmid(vmid)`, qui lit les `produces[]` de
  `/api/home/summary`).
- Le chemin WebRTC est constant par utilisateur : changer de source ne recharge pas l'`<iframe>`.
- **Reaper** (`start_reaper`, lancé depuis `main.py`) : coupe le script (`:8081/stop`) après
  10 min sans battement (`IDLE_TIMEOUT`), le relance (`:8081/start`) à la réouverture.
- Routes `/api/monitor/{status,create,source,activate,heartbeat}` (`@require_login`).
- Prérequis : passerelle WebRTC déployée et activée, et le plugin `streamer` installé (vérifié
  avant toute création).

## Passerelle WebRTC (MediaMTX) : service `webrtc_gateway`

Un conteneur dédié exécute **MediaMTX** : ingestion RTSP/WHIP, lecture WHEP, page de lecture
embarquable. C'est le service `services/webrtc_gateway/` (`script.py` + `manifest.json` +
`settings_tab.html`), qui remplace l'ex-plugin `ServeurStream`.

- Déployé et configuré par **Réglages → WebRTC** (« Déployer la passerelle »), pas par la palette.
  Réglages `webrtc_*`.
- Le script **télécharge la version épinglée de MediaMTX au premier lancement** si le binaire
  manque : il faut un accès Internet sortant, sinon l'erreur remonte sur `:8080`.
- Les `streamer` poussent vers la passerelle : `normalize_worker_udp_params` injecte
  `ingest_url`/`whep_url`/`embed_url` depuis les réglages `webrtc_*`. La page Streams embarque
  l'aperçu WHEP en `<iframe>`.
