# Writing a Bobi.Studio plugin

*[Version française](AUTHORING.fr.md)*

A plugin is a **type of Docker container** driven by the orchestrator. It lives in a
`plugins/<type>/` folder, versioned in its own git repository (a submodule).

> **Start by reading code, not this guide.** `plugins/hello_world/` is the **executable**
> reference for the contract: it shows all three essences in and out, slice mode, macro exposure,
> the public page and the metrics — every rule commented with the *why* and with what breaks
> **silently** when it is left out. This guide gives you the map; the example gives you the
> ground.
>
> `tests/verif_plugin_hello_world.py` checks that example in continuous integration. A guide, on
> the other hand, does not execute: if you find something here that the code contradicts, **the
> code is right**, and this file is what needs fixing.

---

## Layout

```
plugins/<type>/
├── plugin.json       ← manifest (required)
├── script.py         ← the plugin, run INSIDE the container (required)
├── hooks.py          ← logic run INSIDE THE ORCHESTRATOR (optional)
├── control.html/.js/.css  ← console on the plugin's page (optional)
├── i18n/{fr,en}.json ← console labels (required if there is a console)
├── help.md           ← article for the Help page (optional)
├── meta.json         ← version + changelog
└── versions/         ← archived versions, managed by the orchestrator
```

---

## The five rules that matter

The rest of this guide is reference material. These five decide whether your plugin is usable in
production, and forgetting them produces **no error at all** — just a product that lies.

### 1. Slice mode — mandatory for every new plugin

Read the input band by band (`get_slice`) and publish by progressive commit
(`commit(gi, valid_slices=k)`), instead of waiting for the whole frame.

A plugin that works whole-frame adds **one frame of latency** to every chain that crosses it, and
that debt shows on **no counter**: the plugin reports a perfect cadence. Measured on the `scope`
plugin: the compute left after the last line arrives drops from 5.09 to 1.48 ms, at equal
cadence.

**Contract**: `k` valid slices ⇔ lines `[0, k × slice_height)` written **on all three planes**
(Y, Cb, Cr). A consumer reading `k` slices must find the three planes consistent up to that line,
or it tears at the chroma boundary.

**Eligibility condition**: the processing must be **line-local** — each output line depends only
on the same input line and on the line number. A blur, a deinterlace, anything that looks at
neighbouring lines is not: stay whole-frame, and **write it down in the code**. Interlace and
line selection are the documented exceptions.

`slice_mode` goes into `config_schema` as `hidden: true`: the setting that matters is the global
switch under Settings → MXL (“Slice mode”). A plugin exposing its own would leave a fleet configured at
random.

### 2. Expose everything to macros

Any feature or parameter not exposed to the macro system is a **dead capability**: it exists,
nobody can trigger it, and nothing says so.

| What you add | Where to declare it |
|---|---|
| continuous parameter, adjustable live | `param_tree` (element → group → typed/bounded parameter) |
| discrete action, file load, recall | `actions[]`, with `options_endpoint` for a live list |
| state readable as a **condition** | published in `/state`, declared in `control.read_endpoints` |

An action parameter that says WHERE the action applies rather than what it picks (the mixer's
`me`, with a default) carries `"scope": true`: the workspace never turns it into a choice row.

Every action or `param_tree` target must appear in `control.endpoints`: the proxy **refuses** an
undeclared path, and the macro then "succeeds" while changing nothing.

### 3. Metrics that say whether the stage does what it was asked to

`fps` only says the loop is turning. Publish at least:

- `slice_mode` — is the output **really** published in slices;
- `own_latency_ms` — compute time per frame, hence the margin;
- `source` — where the picture comes from.

And per input when there is more than one: "nothing is arriving" does not say **which** one is
missing, and "not wired" is not "wired but silent" — those are opposite faults, one is fixed at
the patch, the other at the producer.

### 4. The output does not depend on its producer

Publish your flows **even with no input at all**: coloured background, audio silence, regenerated
ANC. A subscribed downstream must not see its chain go dark because an upstream source fell over.

That is also what makes a plugin deployable **with nothing wired** — hence usable as a smoke test
on installation day, precisely when no chain exists yet.

### 5. Survive SIGBUS and exceptions

A producer that re-creates its flow invalidates the readers' memory mapping. The trap: the dead
generation stays **readable** — grains are served, the index frozen, no exception. Without a
`SIGBUS` handler the process dies on a signal and Docker restarts it in a loop with nobody
understanding why.

And an uncaught exception in the loop restarts the container without ever saying **why**: the
operator reads "restarted" in the alerts, and nothing more.

---

## `script.py` — the template

The script is a **`str.format()` template** with exactly three substitutions:

| Substitution | Injected value |
|---|---|
| `{config}` | `repr(params)` — Python dict of the deployed parameters |
| `{hostname}` | the container's hostname |
| `{plugin_version}` | the plugin version at deploy time |

**Critical rule**: every literal brace must be **doubled**, comments and f-strings included.

```python
# ✅ correct
state = {{"running": False, "fps": 0}}
url = f"http://{{ip}}:{{port}}/path"

# ❌ the plugin vanishes from the registry
state = {"running": False}
```

**Guard rail**: `plugins._scan()` runs a `.format()` dry run at start-up. A plugin with an
undoubled brace is **discarded** — it appears neither in the palette nor in the navigation, and
that takes far longer to diagnose than an outright error. `tests/check_plugins.py` checks it in
CI.

⚠ Rendering is not enough: a script that renders may well fail to **compile**, and the container
then loops in silence. Check both:

```bash
./venv/bin/python - <<'EOF'
import json
m = json.load(open("plugins/my_plugin/plugin.json"))
r = open("plugins/my_plugin/script.py", encoding="utf-8").read().format(
    config=repr(dict(m["deploy_defaults"])), hostname="test", plugin_version=m["version"])
compile(r, "<rendered>", "exec")
print("render + compile OK")
EOF
```

### Reaching the parameters

```python
CONFIG = {config}
HOSTNAME = "{hostname}"
PLUGIN_VERSION = "{plugin_version}"

my_value = CONFIG.get("my_key") or "default"
```

### The two ports

| Port | Role |
|---|---|
| `8080` | metrics — `GET /` returns the JSON the orchestrator reads |
| `8082` | control — the endpoints declared in `control.endpoints` |

The container's agent (`:8081`, in the image, outside the plugin) answers the orchestrator:

| Call | Effect |
|---|---|
| `POST :8081/deploy` | writes the script to disk |
| `POST :8081/start` · `/stop` | controls the script |
| `GET :8081/status` | `{running: bool}` |
| `GET :8080/` | the metrics published by the script itself |

These calls require the container's agent token: every call carries the headers supplied by the
orchestrator (`deploy.agent_headers(vmid)`). One path without them, and the container can no
longer be driven after a redeployment.

Port 8080 also receives **pushes from the TSL service** (tally and live labels): a GET-only
server would answer 501 and the tally would never arrive, with nothing to signal it.

### Live reconfiguration — `control.hot_config`

By default every settings change or cable **restarts the script**, and with it everything the
script runs. A plugin that drives several independent things (one process per connector, per
output…) can declare

```json
"control": { "hot_config": { "port": 8082, "path": "/config" } }
```

The orchestrator still writes the new script file and persists the settings, then, **instead of
restarting**, POSTs `{plugin_version, hostname, config}` to that route — `config` is exactly what
`{config}` holds in the freshly written script. The script compares it with what runs and
restarts only what changed. It must answer **409** when `plugin_version` or `hostname` differ from
its own (other code, other default flow names): the orchestrator then restarts it as before. Any
non-200 answer falls back to a restart, so a script that does not know the route is safe.
Model: `decklink_io` (one worker per connector, keyed by its persistent id; bench
`verif_reconfig_a_chaud.py`).

### On-air state — `control.onair`

A project saves the **configuration** of its containers. What is **on air** — the source on
PGM, the clip loaded and its position, the page displayed — lives in the script alone, and a
container started again comes back without it. A plugin that has such a state declares two
routes:

```json
"control": { …, "onair": { "read": "/onair", "restore": "/onair" } }
```

- `read` (one of `read_endpoints`) answers **GET** with a JSON object. Its content is yours: the
  orchestrator stores it without reading it. Put a `version` in it.
- `restore` (one of `endpoints`) receives that object in a **POST** and applies it. Answer **2xx**
  when applied, **4xx** when refused (unknown `version`, a clip that is gone): no retry. No answer
  or a 5xx means « not ready yet » and the orchestrator tries again for about forty seconds, while
  the scripts of the project come up.

The orchestrator reads it when a project is **stopped**, and also every N seconds if the project
asks for it (Projects → project window → Details, off by default). It sends it back after
**Start** when the operator ticks « Resume the on-air state » (unticked by default), and
automatically after the supervision **restarted a crashed script** — from a capture taken since
the project started, never the state of an earlier show.

Restore what the state SAYS, including movement: a player that was playing a loop plays it again.
Never restore something half done — a transition in progress comes back as its result. The
document is kept apart from the settings (`control.persist`): the two must not overlap, or a
resumed state would undo a setting changed since. A wrong declaration (a route missing from the
lists) is refused at scan time. Model: `hello_world` (`/onair`: text, background, overlay and PiP).

---

## `hooks.py` — what runs in the orchestrator

This is the **one exception** to the rule "no plugin code in the controller". The file is
imported and executed by the orchestrator, with its rights: the database, the agent tokens, the
control network. Write it accordingly — frugal, free of side effects, never blocking: it is
called on the path of an operator's gesture.

A hook that raises is ignored with a warning in the log; it does not block the deployment.

### The recognised hooks

| Hook | When |
|---|---|
| `before_deploy(params, context)` | before the script is rendered — normalise, resolve, inject |
| `wire_followers(kind, shm, slot, params, ctx)` | wiring one essence makes others follow |
| `wire_input` / `unwire_input` | an input is wired or unwired |
| `consumed_shms` / `produced_shms` / `produced_flow_count` / `source_shm` | topology and cabling |
| `wiring_produces(hostname, params, produces)` | replaces the statically derived output ports (return `None` to keep them) |
| `check_wired_params(params, ctx)` | errors the wired document would cause (e.g. an external loop); `[]` if none |
| `topology_ports` | ports shown on the Cabling page |
| `tally_targets(params, context)` | what the TSL distributor must resolve |
| `ember_sources` / `ember_targets` / `ember_clear_slot` | Ember+ tree |
| `control_action` / `sync_state` | actions and state on the orchestrator side |

Read `plugins/hello_world/hooks.py`: it implements three of them (`before_deploy`,
`wire_followers`, `tally_targets`), each with the reason it exists.

⚠ **Adding or changing `hooks.py` requires a registry reload** — the orchestrator imports it
once, at scan time. Without a reload the hook **never fires**: a perfectly silent failure.
Settings → Plugins → *Reload*, or `POST /api/plugins/reload`.

### What a hook is allowed to do

Contrary to what an earlier version of this guide claimed, a hook **may** read the database and
the settings: that is often its very purpose, since the container has no access to them.
`hello_world` uses it to resolve the video format from the Settings list, the orchestrator's time
zone and the system's default language.

What a hook must not do: block (a long network call, a lock), leave lasting side effects, or
depend on mutable global state.

---

## `plugin.json` — the manifest

Required fields: `type`, `label`, `version`, `script_template`.

Notable ones:

| Field | Role |
|---|---|
| `deploy_defaults` | default parameters at creation |
| `wiring` | `produces` / `consumes` / `mode` — every input declares its `state_field` |
| `config_schema` | fields of the deployment palette (Tier 1) |
| `control.endpoints` | allow-list of proxy paths — anything else gets a 403 |
| `control.read_endpoints` | subset readable with the login alone (state, preview) |
| `control.onair` | on-air state saved at stop and resumed at start (see « On-air state » above) |
| `param_tree` / `actions` | the surface exposed to macros |
| `ui.public_page` | allows a public `/p/<token>` link (read-only by default) |
| `ui.public_tabs` | read endpoint listing the plugin's tabs (`{items: [{value, label}]}`): the share dialog then offers to share ONE tab — `mount()` receives `ctx.tab` |
| `control.public_actions` | the ONLY paths a public link created with "allow playing" may POST through the relay (`/p/<token>/plugin/<path>`); `mount()` receives `ctx.play`. The relay sets `X-Bobi-Public-Scope: {"tab", "play"}` itself — the container must refuse (403) any request carrying it that targets something outside that tab, or a path outside this list. Model: `cartouchier` |
| `nav` | section and route. **Without `nav`**, no palette chip and no nav entry |
| `help.category` / `help.order` | placement of the help article |
| `files` | extra files pushed next to the script (see below) |
| `image` | the runtime image the container is created from (see below) |
| `environment` | how the container relates to projects, for a service other containers rely on: `{"scope": "partitioned" \| "shared", "wanted_by": {"sections": [...], "types": [...]}}`. `partitioned`: inside a project it only serves that project (transcoder); `shared`: it serves every project, so a project holding it destroys it for everyone when unloaded (pyramide). The orchestrator reminds this when one is attached to a project, records the ones a project uses at save, and offers to create the missing ones when the project is recalled (`app/project_environment.py`). `wanted_by` says which project contents need it; absent = always |

### `files` — shipping modules next to the script

```json
"files": [
  {"src": "src/model.py", "dest": "model.py"},
  {"src": "build/dsp.so", "dest": "dsp.so.b64", "transport": "base64"}
]
```

`src` is relative to the plugin folder, `dest` relative to `/opt/script` (where `main.py` lives).
Pushed **before** `bobimxl.py` and the script, which goes last. **No fallback**: if one push
fails the deploy is aborted (error alert) and the script is never started.

- The agent writes in **text** mode: a binary must use `"transport": "base64"`; the orchestrator
  writes the base64 text, **decoding is the plugin's job at startup** (atomic write, e.g. to `/tmp`).
- Rejected at scan time (the plugin is then skipped, reason shown in the plugin manager): absolute
  path or `..`, `src` missing or leaving the plugin folder (symlinks included), duplicate `dest`,
  `dest` equal to `main.py` / `bobimxl.py` / `agent.py` / `nmos.json` / the script itself, more than
  8 MB per file or 16 MB in all.

### `image` — what the container already has

The container is created from a runtime image; the plugin's code is **not** in it. At each deploy the
orchestrator pushes `script.py`, the `files` and `bobimxl.py` to the agent, which starts the script. A
new plugin version therefore needs a redeploy, never an image rebuild.

| `image` | Contents | Built from |
|---|---|---|
| `compute` (default) | Python, numpy, MXL SDK, our C kernels (v210 conversion, wall compose, scope); the GPU variant adds CUDA | `plugins/_compute_runtime/`, `plugins/_compute_gpu_runtime/` |
| `media` | Python, numpy, MXL SDK, FFmpeg, GStreamer and its MXL element, MXF tools | `plugins/_media_runtime/` |
| `decklink`, `gui` | images carried by a plugin (`decklink_io`, `plugin_gui`), built only on nodes that have the hardware | the plugin's `image/Dockerfile` |

**Nothing is installed when a container is created**: no `pip`, no `apt`. A container needs no
Internet access, starts in seconds, and is identical to every other container of its type. When a
library is missing:

- a Python module or a small compiled library → ship it with `files`;
- a heavy or system dependency → add it to the runtime's Dockerfile; the image must then be rebuilt
  and the containers recreated (Restart keeps the old image);
- a hardware driver or SDK → the plugin carries its own image, like `2110_io` and `decklink_io`.

Declare the image your plugin needs at least in `requires.image_min` (e.g. `"bobi-media:0.28.2"`).
A node holding an older image is then left out of placement and migration, and a deploy there is
refused with an alert naming both versions. A tag that cannot be compared never blocks anything.

### `resources.realtime` — a thread that has a deadline

A plugin whose thread must deliver every frame or every audio block on time declares the **role**
of that thread; it never chooses a number, and asks for no capability itself.

```json
"resources": {"realtime": "program"}
```

| Role | Priority | For |
|---|---|---|
| `audio` | 10 | audio blocks (console, cart player) |
| `output` | 8 | a physical output (SDI, ST 2110 TX) |
| `program` | 5 | the programme picture (mixer PGM, stills, player) |
| `monitoring` | 3 | what is watched, not aired (multiview) |

The orchestrator grants the container `CAP_SYS_NICE` and an rtprio limit, and passes the number in
`CONFIG["rt_priority"]`. From the deadline thread, before its first deadline:

```python
bobimxl.rt_promote(bobimxl.rt_priority(CONFIG))   # SCHED_FIFO for the CALLING thread only
metrics.update(bobimxl.rt_state())                # rt_priority (obtained) + rt_priority_error on :8080
```

- A thread inherits the policy of the thread that starts it. A helper started by the promoted
  thread (preview, prefetch, a builder) calls `bobimxl.rt_release()` first; threads started
  before the promotion (HTTP servers) stay normal. Model: `mixer`.
- The container panel shows the priority **obtained**, read from `:8080`, never the one asked.
  A refusal is published and changes nothing else.
- Never call `os.sched_setscheduler(..., SCHED_FIFO, ...)` from the script: the guard
  `tests/verif_priorite_temps_reel.py` refuses it.

### `deadline` on `:8080` — the proof that the cadence is held

A Dedicated container is **guaranteed** only if it holds its cores, publishes this block, and missed
no deadline in 24 h. No block = no proof = not guaranteed. The controller reads it at every poll and
keeps one row per hour.

```python
witness = bobimxl.DeadlineWitness(period_s)          # once, at start
witness.done(deadline_ns)                            # end of each cycle: its output was due then
witness.skipped(n)                                   # slots of the cadence not produced at all
metrics["deadline"] = witness.report()               # in the :8080 JSON
```

- A deadline is **missed** when the output is ready after it, or when a slot is skipped.
- Call `done` with the deadline of the cycle, not the time it started: the block reports lateness
  (negative = margin).
- Warm up before the first deadline (compile, allocate, first frame): a restart counts its misses
  like any other, and a wall restarted cold is not guaranteed for 24 h.
- Models: `mixer`, `stills`; the player reports skips only (its deadline lives in Rust).

---

## Published ports (`ports`)

A container reached **from another machine** needs its port published. Declare it; never assume
it. The orchestrator resolves the declaration at deploy time against *this instance's* config,
and publishes **only on a node in « internal network » mode** — in « site network » mode the
container already owns an IP on the LAN and there is nothing to republish.

```json
"ports": [
  { "param": "listen_port", "proto": "udp", "when": { "mode": ["srt_listener"] },
    "desc": "SRT listening: the source pushes to this port." },
  { "port": 1935, "proto": "tcp", "when": { "mode": ["rtmp_server"] },
    "desc": "RTMP server: the encoder pushes to this port." }
]
```

- **Where the number comes from**, one of three: `param` (a key of the instance config — the
  usual case), `setting` (a global setting, for a component whose port is an install-wide
  choice), or `port` (a fixed value).
- `when` is `{config key: [accepted values]}`, **all** conditions required. Compared as text,
  so `true`, `"true"` and `1` match. Omit it and the port is always published.
- `proto`: `tcp` (default) or `udp`.
- **The host port is the same as the container port.** It is the only one an operator can guess:
  a field encoder configured to push « to the server, SRT 9000 » must land on 9000.
- A port resolving to `0`, missing, or not an integer is **silently skipped**. That is how a
  plugin says « off » (`multiview` with `tsl_port: 0`).

### What does NOT need a port

Most of it, and declaring it anyway would expose the control plane on the LAN:

- `:8081` (per-container agent) and `:8080` (metrics) — called by the orchestrator, which in
  internal mode sits on the same host;
- `:8082` (live control) — goes through the orchestrator's proxy
  (`/api/containers/<vmid>/plugin/<path>`), never from a browser;
- your `control.html` / `control.js` and any public page — served by the orchestrator;
- **outgoing** streams (UDP, SRT caller, WHIP): NAT covers them.

Declare a port only for something that **calls you**: a source pushing in, a browser connecting
directly, a site panel opening a session. If you are unsure, it probably does not need one.

---

## Control console

`control.js` exposes `window.MXLPlugins.<type> = { mount, unmount }`.

Four rules, each for a fault already seen in the wild:

1. **Controls come from the catalogue** (`window.MXLControls`), never rewritten. Knobs, switches,
   gauges and toolbars are already drawn, keyboard-accessible and consistent across pages. The
   living inventory is under Settings → Controls. **Before creating a new one: ask.**
2. **Geometry comes from the shared engine** `window.BobiEditor.layout` — align, equalise, distribute,
   snap, multiple selection. Four copies of it had already diverged.
3. **One function builds every URL.** A console can be mounted behind a public token with a
   different API base (`ctx.base`): one forgotten `if (public)` hits the private API and fails
   with a 401 that explains nothing.
4. **Polling stops on unmount** (`clearInterval` in `unmount`), or it outlives the page and
   accumulates with every mount.

**i18n is mandatory, and it lives in the plugin**: labels go in the plugin's own
`i18n/{fr,en}.json` — prefix `plugin.<type>.` for the console, `type.<type>.*` for the palette
and the wiring ports. French remains the reference for default values.

The boundary between the two prefixes: `type.<type>.*` is the ORCHESTRATOR's vocabulary *about*
the plugin (what it shows by itself — palette, deploy forms, ports); `plugin.<type>.*` is the
plugin's OWN vocabulary — anything the container produces or names, including the codes of the
events it publishes to the operations journal (`plugin.<type>.event.<code>`, cf.
`docs/reference/PLUGIN_JOURNAL.md`). Practical consequence: only `plugin.*` is served to the
browser catalogue (`window.I18N`); a `type.*` key is unreachable from JavaScript.

**Fill BOTH catalogues, not just English.** Without the French key, French only works *by
accident*: `plugins._traduit` falls back to the manifest's `label`/`help`, which happen to be
written in French today. The day a manifest is written in English — which this repo's naming
convention asks of new code — French starts showing English, and nothing signals it. The manifest
text is a last-resort fallback for a plugin that ships untranslated, not the French source.

⚠ **Never put them in the core catalogue** (`i18n/<lang>.json` at the repo root). Two things
break, both silently:

- The plugin **travels without its languages**. Installed from the Catalogue on another
  instance, the key does not exist there and `plugins._traduit` falls back to the label in the
  **manifest** — which is French. Nothing errors; the English UI just shows French.
- The core **wins** over the plugin (`i18n._file_catalog_for` ends with `merged.update(core)`).
  A key left at the core **shadows** the plugin's: the author edits their file, reloads, and
  sees nothing change.

`tests/check_i18n_scope.py` enforces this in CI. It was written after finding 444 palette keys
sitting in the core for 19 plugins out of 20 — only `hello_world`, written after this rule
existed, got it right.

---

## Settings tab (`ui.settings_tab`)

A plugin whose settings are for the whole cluster, not for one container, gets its own tab in
Settings instead of scattering them across tabs that do not bear its name:

```json
"ui": { "settings_tab": "settings_tab.html" }
```

- The tab exists only while the plugin is **installed and enabled**. An instance without it
  shows no empty tab.
- The core owns the tab: its button, its panel, where it goes. The file is only the panel's
  **content**. Every plugin tab sits in the « Plugins » group, next to « Installed ».
- The file is a Jinja template, rendered **in the orchestrator**, like `hooks.py`. It gets the
  page globals (`_`, `has_perm`…), plus `plugin_type` and `splash_plugins`. If it does not
  render, its tab is dropped and the Settings page still loads.
- Values are read and saved through `/api/settings`, so the keys must be known to the core's
  settings. Labels follow the plugin's i18n rule above: `plugin.<type>.settings.*`.
- The orchestrator reads the template from the plugin's **current** version.

Example: `plugins/multiview/settings_tab.html` (startup splash and composition fabric).
Guard: `tests/verif_onglet_reglages_plugin.py`.

---

## Versions

`meta.json` carries the version and the changelog. To publish:

1. change the code;
2. bump `version` in `plugin.json` **and** `meta.json`, with a changelog entry;
3. reload the registry.

Archiving under `versions/<ver>/` is done by the orchestrator when a package is installed
(`install_package`) and when an archived version is activated (`activate_version`, which first
archives the current one) — not by hand. Containers already deployed keep running on their version
until they are redeployed: the Plugins page shows the drift.

---

## Git submodules

Each plugin is an independent repository.

```bash
cd plugins/my_plugin
git add . && git commit -m "feat: my change"
git push

cd ../..
git add plugins/my_plugin
git commit -m "chore: bump plugin my_plugin"
```

Clone the superproject with its plugins: `git clone --recurse-submodules <url>`.

---

## Creating a plugin

1. **Copy `plugins/hello_world/`** rather than starting from a blank page.
2. Rename the `type` in `plugin.json`, strip what you do not need.
3. Reload the registry — the plugin is scanned and registered.
4. Deploy it with nothing wired: it must produce a picture.
5. Check both the rendering **and** the compilation of the template (box above).

---

## Proposing a plugin

The catalogue reads a single trusted GitHub organisation, and that is not a convenience:
installing a plugin runs its `hooks.py` **inside the orchestrator**. A third-party plugin
therefore does not appear there on its own.

Two routes:

- **Propose it** — open an issue on the public repository **before** writing a thousand lines:
  what it is for, which essences, which settings. If it is taken up, develop it in your own
  repository; it will then be brought into the organisation and appear in everyone's catalogue.
- **Distribute it yourself** — export a `.mxlplugin` package from Settings → Plugins. Anyone can
  install it deliberately, without asking you for anything.

Either way: a **GPL-3.0**-compatible licence if the plugin is to be hosted in the organisation,
and pass the conformance checks before proposing.

---

## Security

- `script.py` runs **inside the container only**, never in the orchestrator — the controller's
  credentials do not leak. `hooks.py` is the exception, see above.
- The `/api/containers/<vmid>/plugin/*` endpoints are filtered by `control.endpoints`: any
  undeclared path returns 403.
- UI asset paths are sanitised to stay inside the plugin's folder.
- An imported package is extracted with anti *zip-slip* protection, its manifest validated and
  its template rendered dry — **no plugin code is executed** on import.
