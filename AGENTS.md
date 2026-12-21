# AGENTS.md

Guidance for coding agents (Claude Code etc.) working in this repository.

The repository is one app: the ELI Beamlines operator HMI as a single Python process (Quart + Hypercorn + Jinja server-side rendering + Datastar over SSE + `aioca`, with uv managing dependencies). It is both the operator interface and the EPICS gateway. [README.md](README.md) is the canonical description; `zones/`, `components/` and `ioc/` each have a README for their own audience. The Next.js frontend, the FastAPI gateway, the Go mock server and the `docs/` ADR tree that used to live here are retired. They survive only in git history, so don't recreate or link to them.

## Workflow

- When entering plan mode or producing any implementation plan, invoke the `tdd` skill and structure the plan around it: failing test first, minimal code to pass, refactor.

## Repo layout

The structure is the config:

- `zones/<CODE>/zone.yaml` declares a zone and the hostname globs that select it. `zones/<CODE>/<screen>/gui.yaml` is a screen. A folder is a screen: its route and menu entry come from the folder listing, so there is no registry or menu to edit.
- `zones/DEV/` is the development zone. It answers to no hostname, and `make run`, the tests, the local IOC and the snapshot tool all use it. `zones/TESTZ/` is a real control-system network (`testz-debug20`), not a playground.
- `components/` holds the reusable pieces (`value`, `group`, `grid`, `tally`, `motor`, `valve`, `panel`, `camera`, `laser_panel`), each a folder with Python and a Jinja template, used from YAML. A component declares a pydantic `Config`, a `setup()` for its live widgets, and `pv_specs()` saying what each PV is. `components/valve/` is the smallest one to copy.
- `cameras/` is the camera gateway: live images from waveform PVs. It is a path of its own beside the PV hub, never through it. `cameras/README.md` covers the design, the measured load and the wire protocol. It runs inside the HMI (`CAMERA_GATEWAY=embedded`) or as its own process (`python -m cameras`, port **8083**).
- `core/` holds zone resolution, the EPICS hub, rendering and routes. `core/__init__.py` has the module map. It also holds the two pages that aren't zone folders: `/monitor`, the diagnostics dashboard (`core/monitor.py`), and `/browser`, the Data Browser (`core/browser.py`). Their names and the app's other fixed paths are reserved slugs (`RESERVED_SLUGS` in `core/zones.py`).
- `ioc/` is a local EPICS IOC whose database is **generated** from what the components declare (`uv run python ioc/generate.py --zone DEV`). Never edit `ioc/db/*.db`: add a screen and regenerate. `generate.py` also writes `zones/<ZONE>-IOC/`, which is identical to the real zone except for PVs naming a *field* of a synApps record (no base-only IOC can serve a name with a dot in it) and answers to no hostname, so a station can never resolve to it. It runs via pythonSoftIOC from the `ioc` extra (no EPICS build), or as a stock `softIoc` in Docker (`ioc/Dockerfile`).
- `tests/` is pytest. The end-to-end tests drive a real Hypercorn socket, because the thing under test is a streaming response. The camera socket tests use the `websockets` client from the dev group.
- `tools/snapshot.py` freezes one render of every screen as static HTML for layout review. `tools/cambench.py` and `tools/camload.py` measure what camera frames cost.

Dependencies are one `pyproject.toml` plus a committed `uv.lock`, with no requirements.txt. The heavy optional pieces are extras: `--extra epics` for aioca, `--extra ioc` for pythonSoftIOC. Every Makefile target runs through `uv run`, so there is no venv to activate.

## Commands

All from the repo root:

- `make run` starts `ZONE_CODE=DEV` with the built-in simulator (`EPICS_BACKEND=sim`) and `DEV=1`, on **port 8082**. It needs no IOC and no Node. Sign in as `test` / `test`.
- `make run-tls` does the same over HTTPS on **8443**, with 8082 redirecting there and a self-signed certificate in `.tls/`. That is how the image serves.
- `make run-zone ZONE_CODE=01` does the same for another zone.
- `make test` runs the suite. Run it after every change.
- `make components` lists the component registry with one line each.
- `make snapshot` writes static renders to `snapshot/`.
- Cameras: `make run` serves them embedded (the DEV `cameras` screen). `make run-cameras` runs the standalone gateway on 8083, and `make run-with-gateway` runs the HMI that points pages at it. `make cambench` and `make camload CAMERAS=100 CLIENTS=4` measure.
- Local IOC: `make ioc-db` regenerates the db and the `-IOC` zone. `make ioc` runs a real EPICS IOC on CA 5064. `make run-ioc` (in another shell) runs the HMI against it. `make ioc-verify` is the CA smoke test.
- `make run-epics` runs against the real control system. It needs `SESSION_SECRET` and `LDAP_SERVER_URL`.
- `make lock` / `make upgrade` rewrite `uv.lock`. Commit the diff.
- `docker compose up --build` is the same quick start in a container.

## Architecture: things that span multiple files

- **Zone resolution** (`core/zones.py`): `ZONE_CODE`, or else the hostname matched against each `zone.yaml`'s `hostnames:` globs. A station that matches nothing refuses to start. One image serves every zone.
- **How a value reaches the screen:** `core/epics/hub.py` holds one ref-counted monitor per (PV, datatype) and hands out invalidations. `core/page.py` maps PV → widgets and renders the whole screen or just the touched widgets. `core/routes.py` runs the SSE loop (`/<screen>/stream`), which collects a burst for `RENDER_INTERVAL` and pushes one `datastar-patch-elements` event. One renderer serves first paint and patches, so they are byte-identical.
- **Widget granularity:** a widget is a value cell, pill or list, never a row. Labels, inputs and cog buttons are rendered once and never patched.
- **Register modules on demand:** a register tree (a laser's Registers or ModBox view) arrives as its modules' headers. Every row up front cost a browser a second before it drew.
  - Opening a module fetches its rows from `GET /api/module` (`components/register_tree/module.html`, drawn by `Page.render_part`). Once in place, the rows make the view reopen its stream (`hmi-view-change`). Shutting a module drops its rows and reopens the stream too.
  - The stream route builds its page with `Page.showing(signals)`. It leaves out the components the workstation hides, and every widget a component names in `left_out(signals)`, so a shut module is neither streamed nor subscribed.
  - A view reopens its stream by replacing its `.view-stream` element with a fresh copy (`core/templates/view.html`). Never do it with a second `@get` from one attribute: Datastar then loses that request's cancel-on-removal, and the stream outlives the view.
- **Colour:** components own geometry and emit `data-tone-surface` / `data-tone`. `core/static/css/hmi.css` owns colour. `core/render/severity.py` is the only thing that decides which tone applies (transport loss > EPICS severity > component emphasis), so never hard-code a colour in a component.
- **Writes:** every control posts to `POST /api/write` (`?pv=…&value=…` or `?pv=…&signal=…`). Command PVs and their effects are declared once in `pv_specs()` and drive both the simulator and the generated IOC.
- **Exclusive write control:** everything a component writes is under control by default; one browser tab at a time may use it. Taken and released per unit (a device), registered per PV.
  - A unit is the outermost component that writes PVs itself, with everything under it and its detail views (`Gui.control_units()` in `core/zones.py`). A laser is one unit, register setpoints included. `exclusive: false` on the component leaves it out; `self.writable(pv, rule, exclusive=False)` is a component type sharing one write (the register refresh).
  - One `core/locks.py` `LockTable` on `app.hmi.locks` holds the state per unit. Units sharing a PV are joined into one, with a start-up warning. Every operation accepts a unit key or any of its PVs.
  - `/api/write` refuses the PV unless the request's `tab` signal and user hold its unit. `POST /api/lock?unit=…` takes, releases or forces it.
  - The page mints `tab` and the browser keeps it in `sessionStorage`. It is the one page signal without a `_` prefix, because Datastar doesn't send `_` signals.
  - Each screen stream opens a `LockTable.watch()` that takes every free unit it shows (first tab wins), keeps its tab's units alive, and wakes the loop to push `_locks`, with a toast when one was forced away or passed to it.
  - A unit lapses `LOCK_GRACE_SECONDS` after its tab shows none of it. If exactly one other tab shows any of it then, it passes to that tab (a `Given` event); otherwise it is left free.
  - One strip per unit (`controls.unit_strip`, given the page's `unit` context). Controls follow `$_locks.<key>.state` through `lock_gate` and draw no strip. They are never patched.
- **Camera frames** (`cameras/`) never touch the PV hub, widgets or SSE.
  - A component declares `cameras()` (a `CameraSpec` each) beside `pv_specs()`. `Zone.cameras()` unions them by PV and refuses conflicting geometry.
  - `CameraHub` opens a source (aioca or the beam simulator) when a camera's first viewer arrives and closes it when the last one leaves. It encodes once per (camera, scale) on a thread pool, and delivers to per-viewer latest-wins slots.
  - With `filters: true` it monitors `PV.{"dec":{"n":k}}` so the IOC decimates (`cameras/channels.py`).
  - A camera may leave out `width`/`height` when it says its own size: a PNG's header, or an areaDetector plugin's `…ArrayData`, whose `ArraySize*_RBV`/`NDimensions_RBV`/`ColorMode_RBV` the source monitors beside it (`cameras/areadetector.py`). Frames then change size freely: the hub scales and measures each one on its own, and `cameras.js` reshapes the tile.
  - Pages get `core/static/js/cameras.js` only on screens with a camera. Besides Datastar, the only other scripts are the trend dialog's (below). It opens one WebSocket (`/api/cameras/ws`), sends the full `view` of what is on screen, and draws onto canvases.
  - The socket is gated by `install_socket_gate` in `core/login.py`: the session cookie plus a same-host `Origin`. Quart's `before_request` gate does not see WebSockets.
  - A browser hides why a handshake failed, so after a failed one `cameras.js` asks the HMI's `GET /api/session` and goes to the login form on a 401.
  - Status tones come from `camera_tone()` in `core/render/severity.py`, sent in the hello message.
  - A standalone gateway shares `SESSION_SECRET` with the HMI, which is how it accepts the HMI's cookie.
- **History** (`core/archiver/`): `await app.hmi.archiver.samples(pv, start, end, count=None)` gives `ArchivedSample`s, times in seconds.
  - `CpvaArchiver` speaks the Cassandra PV Archiver's JSON archive-access protocol 1.0 (`:9812/archive-access/api/1.0`, no auth; its successor keeps it frozen). `count` makes the archiver decimate (`minimum`/`maximum` set). A 404 is `NotArchived`, a dead archiver `ArchiverUnavailable`: never an empty list.
  - `ArchiverUnavailable` and `/monitor`'s archiver line say why, not httpx's "All connection attempts failed": the operating system's reason with the address tried (`Connection refused (10.80.116.65:8080)`), how long it waited, a name that does not resolve, and the proxy when the environment names one (`docker run` copies the Docker client's proxy settings into a container). A proxy's user name and password are never repeated.
  - `build_archiver` in `core/server.py` picks: `ARCHIVER_URL`, else `SimArchiver` on the simulator (history from the `SimSpec`, a pure function of PV and time), else the zone's `archiver: url:`, else `None`.
  - `/monitor` shows `health()`, which each archiver caches for 30 s.
  - `GET /api/history?pv=&start=&end=&count=` (`core/routes.py`) gives a chart the samples as JSON columns (`time`, `value`, `minimum`, `maximum`, `severity`, `status`; seconds; NaN as null). Any PV the archiver has, not only the screens' (the Data Browser adds one by its exact name); 400 for a name that can't be a PV (`is_pv_name`: empty, a space or control character, over 256 characters). Defaults: the last hour, 1000 points, at most 10 000. 404 not archived, 502 archiver down, 503 none configured.
- **Trends** (OPHMI-56): double-clicking a number opens its trend in a dialog, drawn by uPlot (vendored, `core/static/vendor/uplot-1.6.32/`). uPlot is the HMI's one chart library (chosen in OPHMI-54).
  - Only on a zone with an archiver: `create_app` passes `trends=archiver is not None` to `build_pages`. `Page.trend_pvs` is then every PV a component declared `float` or `int` in `pv_specs()`.
  - `Page.render_widget` gives a widget whose one PV is among them `trend=<pv>`. `WidgetRenderer` passes it only to a macro that takes a `trend` argument (`value_cell`, `num_cell`), which draws `data-trend` on the cell. It is the same in every patch, because it depends on the PV and not on the reading.
  - A screen with any such cell gets `trend_dialog.html`, uPlot and `core/static/js/trend.js`. The script listens for double-clicks on the document, so a patched or late-arriving cell works. It draws `/api/history` for the chosen range, then appends `GET /api/trend/stream?pv=` (SSE `sample` events in the history's terms, from the hub's monitor), and closes the stream when the dialog closes.
  - The stream takes any PV name, and several (`?pv=A&pv=B`, at most `TREND_STREAM_MAX_PVS`, 10) on one connection; every event names its `pv`. 400 for none, too many, or a name that can't be a PV. A PV the control system doesn't have streams samples with a null value.
  - The stream opens with one `record` event per PV: its `units` and `precision` (for a chart with no screen cell to read them from) and its alarm limits (`hihi`, `high`, `low`, `lolo`; null for one it does not alarm on), read once through `hub.describe(pv)`. On EPICS they are the record's own alarm fields from its control fields (a limit whose severity is NO_ALARM comes as NaN); on the simulator, the `alarm:` the screen declared. The chart draws each as a dashed line with its name, and the value axis always reaches the nearest limit on each side.
  - While open it is listed on `/monitor` as one `trend` client with all its PVs. On the simulator the history (`SimArchiver`) and the live values (the sim backend) are different simulations, so the line jumps where they meet.
  - Line colours are `--trend-1…4` in `hmi.css`, which leave out every alarm hue. Alarm shading and limit lines use the tone colours, so the goggles palette reaches them; there a limit line's name and dash (long for an alarm, short for a warning) tell it apart.
- **Data Browser** (OPHMI-57, first version OPHMI-59): `/browser` (`core/browser.py`, `browser.html`), only on a zone with an archiver. Every page's header links to it then, through the `data_browser` Jinja global that `create_app` sets.
  - An operator adds PVs by their exact name; each gets its own chart, stacked, sharing one time axis. No search yet.
  - The URL holds the plot: `/browser?pv=A&pv=B&range=24h` (range names `10m`, `1h`, `24h`, `7d`). `plot_from` reads it and the server draws the link's charts; what a link asks for that no plot holds (a name that can't be a PV, an 11th PV, an unknown range) is left out and said on the page. The script writes every change back with `history.replaceState`, so a reload or a pasted link opens the same plot.
  - The sign-in gate keeps a page request's query in `?next=`, so a link opened while signed out lands on its plot after the form.
  - The trend dialog's **Open in Data Browser** (OPHMI-61) is such a link, for its PV and chosen range (not its zoom). It opens a tab of its own and closes the dialog, so the screen keeps its place and its write control.
  - The ranges are one list, `RANGES` in `core/trend_ranges.py`: the dialog's buttons, the Data Browser's, and a link's `range=`. Templates get it as the `trend_ranges` Jinja global and draw the buttons with `trend_ranges.html`, whose `data-browser-range` names each one in a link.
  - `trend.js` serves both: a `TrendChart` is one PV's chart (history, live samples, band, alarm shading, limit lines), and a `TrendGroup` holds charts that share a range, a zoom, a cursor (uPlot's `cursor.sync`), the palette's colours and one stream. The dialog is a group of one chart.
  - The page is a shell: a form, the ranges and a `<template>` the script copies per chart. No Datastar signal or patch stream of its own.
  - Charts go two to a row from 1024 px. The page sets `layout-fixed` (`base.html`'s `layout_class` block), so the window never scrolls: the menu and the page's sticky header stay, and only the charts scroll under them. Screens keep the old layout.
- **Diagnostics (`/monitor`):** this page reads state and keeps none of its own.
  - `PvHub.monitors()` gives the refcount, latest sample and update count for each monitor.
  - `core/clients.py`'s `ClientRegistry` lists the open SSE streams. `_stream_events` opens and closes an entry.
  - `core/logbook.py`'s `LogBook` is a second root handler, attached in `before_serving` and detached in `after_serving`. With `LOG_DIR` set it also writes rotating JSON lines and reads them back on start.
  - `core/monitor.py`'s `collect()` builds the view model, and `monitor_panels.html` renders it for the first paint and for patches.
  - Its stream ticks on the heartbeat rather than on PV changes, and it must end on `shutting_down` like a screen's stream.
- **HTTPS** (`core/tls.py`, `serve_config` in `core/server.py`): the image serves HTTPS on `TLS_PORT` (8443), because only over TLS does a browser speak HTTP/2. Over HTTP/1.1 it gets six connections per host:port, across all tabs, and every screen and every open detail view holds a stream. So a screen with five open views hangs the next click.
  - `TLS_SELF_SIGNED=1` makes a certificate at `TLS_CERT` (key and certificate in one PEM) on start, and keeps it until it is about to expire or misses a name. The names are the hostname, its FQDN, localhost, the loopback addresses and `TLS_NAMES`.
  - `PORT` (8082) stays open in plain HTTP. `install_https_redirect` answers it with a 307 to the same host on `TLS_PORT`, except `/health/…`, which a probe asks without trusting the certificate.
  - `Settings.cookie_secure` puts `Secure` on the session cookie whenever TLS is on. A standalone camera gateway serves HTTPS on its own port with the same certificate (`serve_config(settings, port=…)`).
- **Auth:** `core/auth.py` does an LDAP simple bind as `<user>@LDAP_UPN_DOMAIN` and issues an HMAC-signed session cookie. It adds a `test`/`test` account when `DEV=1`. `core/login.py` has the login form and the `before_request` gate on every route; `PUBLIC_PATHS` there is the whole exception list. `SESSION_SECRET` is required unless `DEV=1`. Auth events and every write are logged with the actor; the password and the cookie never are.

## Conventions worth knowing

- The port is **8082**, not 8000 or 3000. Operators have it bookmarked. With HTTPS on, as in the image, it only redirects to **8443**. The standalone camera gateway is **8083** (HTTPS when TLS is on).
- Screens are YAML. YAML traps (`OFF` is a boolean) are covered in `zones/README.md`.
- A component's `macros:` (`{P: L4-OPCPA-NL2}`) is expanded as `$(P)` in every string of that block, and not in nested blocks, by the zone loader before validation (`core/macros.py`). A laser's `P` also names its module registers (`$(P):<label>:<name>`), everything of its ModBox when `modbox: true` (section rows, readings, registers: `components/laser_panel/modbox.py`), and its NV write arm (`$(P):UseNVMemory`).
- Templates are Jinja, under `core/templates/` and `components/**`. Static assets live in `core/static/`. Link them with `static()`, which adds a content hash to `.css` and `.js` URLs (`?v=…`). They're served with a 12-hour cache, so a hard-coded `/static/…` URL keeps serving the old file after a change. `datastar.js` is vendored and must match the `datastar-py` pin in `pyproject.toml`.
- Commit subjects are short imperative. Prefix with the Jira/issue id when there is one (e.g. `OPHMI-15: ...`).

## CI

Branch model: `main` is production, `dev` is integration (the default branch, and where PRs go), and every other branch is work in progress.

`.gitlab-ci.yml`:
- `python-hmi-test` runs `make test` on `python:3.12`. uv and packages come from the internal PyPI mirror (`UV_DEFAULT_INDEX`), because the runner has no public route. That changes the resolution, so the job is not `--locked`.
- `docker-build-job-python-hmi` builds the repo root and pushes `eli-hmi-ssr` to Harbor. That one image is both the operator interface and the EPICS gateway. Its Dockerfile pulls the base image through Harbor's proxy and resolves packages through the same mirror.
  - Every branch pushes `:<branch-slug>`, its newest build, and `:<branch-slug>-<short-sha>`, that exact build.
  - Only `main` pushes `:latest`, so `latest` is always production. The check names `main` literally, because `$CI_DEFAULT_BRANCH` is `dev`.
