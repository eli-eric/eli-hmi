# ELI Beamlines Control System GUI

Operator screens for **control system operators** at ELI Beamlines, built from
YAML by **control system engineers** who need not be web developers.

One Python process is both the operator interface and the EPICS gateway. It
renders screens as plain HTML from Jinja templates and pushes live PV updates to
the browser as HTML fragments over Server-Sent Events, using
[Datastar](https://data-star.dev/). No Node, no bundler, no WebSocket protocol
between halves.

[Quart](https://quart.palletsprojects.com/) serves it — Flask's API on ASGI —
behind [Hypercorn](https://hypercorn.readthedocs.io/), and
[uv](https://docs.astral.sh/uv/) manages the dependencies and the virtualenv.

**Status: draft.** Functionality is complete and tested; the visual result was
never reviewed side by side against the React app it replaced (see
[What it replaced](#what-it-replaced)).

## Three folders, three audiences

```
zones/          what each station shows          ← controls engineers live here
components/     the pieces a screen is made of   ← whoever adds a new kind of piece
core/           how any of it reaches a browser  ← rarely touched
```

- **[zones/](zones/README.md)** — one folder per control-system zone, one folder
  per screen inside it. A folder *is* a screen: creating one adds a route and a
  menu entry, deleting one removes them. Screens are YAML.
- **[components/](components/README.md)** — `value`, `group`, `grid`, `tally`,
  `motor`, `valve`, `panel`, `camera`, and the bespoke `laser-panel`. Python,
  written once, used from YAML any number of times.
- **core/** — zone resolution, the EPICS hub, severity and rendering, the
  routes. See `core/__init__.py`.

Plus **[ioc/](ioc/README.md)** — a real local EPICS IOC, generated from what the
components declare, so a screen can be developed against real Channel Access —
and **[cameras/](cameras/README.md)**, the camera gateway: live images from
waveform PVs, on a path of their own beside the PV hub, inside this process or
as its own (`python -m cameras`).

## Quick start

You need [uv](https://docs.astral.sh/uv/getting-started/installation/) and
nothing else — not even a Python: uv installs the interpreter this project
pins (`.python-version`), creates `.venv` from `uv.lock`, and keeps both in
step. No virtualenv to activate.

```bash
make run                  # ZONE_CODE=DEV, built-in simulator, :8082
```

Open <http://localhost:8082> and sign in as **test / test** (`make run` sets
`DEV=1`, which is what turns that account on — see [Signing in](#signing-in)).
Three screens in the menu: **L4 OPCPA** (the bespoke laser panel), **Chillers**
and **Vacuum** (both pure YAML, no Python written for them). Values move, alarms
appear, buttons write. **Monitor**, beside your name in the header, is the
diagnostics dashboard — see [The monitor page](#the-monitor-page).

With only Docker installed, the same thing in a container, served the way a
station serves it, over HTTPS (see [HTTPS](#https)):

```bash
docker compose up --build       # ZONE_CODE=DEV, simulator, DEV=1
```

Open <https://localhost:8443> (<http://localhost:8082> redirects there) and
accept the self-signed certificate once. `make run-tls` does the same from a
checkout.

Against a **real EPICS IOC on your own machine** — same Channel Access, same
`aioca` code path as the hall, nothing simulated in Python:

```bash
uv run python ioc/generate.py   # db + the DEV-IOC zone, from the components
make ioc                        # a real IOC on CA port 5064 (installs the extras)
make run-ioc                    # the HMI against it
```

Against the control system, on a station in a zone:

```bash
export SESSION_SECRET=$(python -c 'import secrets; print(secrets.token_urlsafe(32))')
export LDAP_SERVER_URL=ldap://10.78.0.11
uv run --extra epics python -m core   # zone from the hostname; see zones/README.md
```

Tests: `make test` (463 tests, ~12 s — the end-to-end ones run a real Hypercorn
socket, because the thing under test is a streaming response).

To *look* at a screen without a running IOC — for a layout review, or to send
someone a page to comment on:

```bash
make snapshot                  # or: uv run python tools/snapshot.py --zone DEV
```

## Dependencies, with uv

One `pyproject.toml` and one committed `uv.lock`. Nothing is installed globally
and there is no virtualenv to activate: every `make` target runs through
`uv run`, which creates or updates `.venv` from the lockfile first, so a
half-installed environment is not a state you can be in.

| | |
| --- | --- |
| `uv sync` | the UI and the simulator — enough to build and look at a screen |
| `uv sync --extra epics` | plus `aioca`, for a real Channel Access network |
| `uv sync --extra ioc` | plus `pythonSoftIOC`, for the local IOC in `ioc/` |
| `uv sync --group dev` | plus pytest and httpx |
| `make lock` / `make upgrade` | rewrite `uv.lock`; commit the diff |

The two heavy pieces are extras rather than dependencies on purpose:
`epicscorelibs` is a large platform-specific wheel with no build for some
developer machines, and an engineer working on a screen's layout does not need
Channel Access to do it.

The lockfile is committed, so every checkout resolves to the same tree. The
image and CI are the exception: a runner reaches packages only through the
internal PyPI mirror, and pointing uv at a different index re-resolves rather
than installing the lockfile verbatim (the `Dockerfile` header explains the
trade-off). Versions the lock pins are kept wherever the mirror has them.

## Signing in

Every screen, the live stream and every write are behind a session. There are
two ways to get one:

- **LDAP** — a simple bind as `<username>@$LDAP_UPN_DOMAIN` against
  `$LDAP_SERVER_URL`. The same thing the React app did, so the credentials an
  operator used on a station work here unchanged, and this app needs no service
  account of its own.
- **the built-in `test` / `test` account** — only when `DEV=1`, and the startup
  banner says so in as many words every time the process comes up.

The session is a cookie signed with `SESSION_SECRET` (HMAC-SHA256) that carries
its own expiry, so there is no session table: restarting a station mid-shift
does not sign anyone out, and there is nothing to share between zones. Every
request renews it — page loads, writes, and the stream reconnecting — so
`SESSION_HOURS` is how long a station may sit unused, not how long a sign-in
lasts. If it does lapse, the next stream reconnect or write sends the browser
to the login form rather than leaving the screen frozen. It is
`HttpOnly`, `SameSite=Lax`, and `Secure` whenever the station serves HTTPS
itself (`TLS_CERT`, the image's default). When TLS ends at a proxy in front
instead, set `SESSION_COOKIE_SECURE=1`.

`SESSION_SECRET` is **required** outside `DEV=1`: a generated key works
perfectly until the process restarts, which is the worst possible moment to find
out. Generate one with `python -c 'import secrets; print(secrets.token_urlsafe(32))'`.

What the console says, and it is the audit trail:

```
INFO    core.auth: authentication: LDAP ldap://10.78.0.11; sessions 720h, cookie secure=no
WARNING core.auth: login failed user=jsvacha via=ldap ip=10.78.4.21 reason=invalid credentials (41ms)
INFO    core.auth: login ok user=jsvacha via=ldap ip=10.78.4.21 (38ms)
INFO    core.auth: session issued user=jsvacha via=ldap valid=720h -> /l4-opcpa
INFO    core.routes: SSE stream opened for /l4-opcpa by user=jsvacha (48 PVs, 48 monitors, 1 streams)
INFO    core.routes: write ok user=jsvacha pv=L4-OPCPA-NL2:IO:15:RC1_pin31 value=1
INFO    core.auth: no session: GET /l4-opcpa/stream -> /login?next=/l4-opcpa
INFO    core.auth: logout user=jsvacha ip=10.78.4.21 (session had 719.7h left)
```

Every sign-in attempt leaves exactly one line, and a failed one is a WARNING —
a handful is someone mistyping, a screenful is worth looking at. "Wrong
password" and "the directory did not answer" are different lines in the console
and deliberately the *same* sentence in the browser: the form is reachable by
anyone who can reach the port. The password and the cookie are never logged at
any level, and `core.auth`'s refusal helper does not even take the password as
an argument, so it cannot end up in a line by accident.

Where the gate is: `core/login.py`, as HTTP middleware rather than a dependency
on each route. Routes here are generated from the zone's folders, and "the
screen someone forgot to protect" has to be impossible rather than unlikely.
`PUBLIC_PATHS` in that file is the complete list of what is reachable without
signing in: the login form, the health endpoints (a container probe has no
credentials) and `/static/`.

## HTTPS

The image serves HTTPS on **8443**, and **8082**, the port operators have
bookmarked, redirects every request there. It isn't for the encryption alone:
a browser speaks HTTP/2 only over TLS, and over HTTP/1.1 it opens at most six
connections to one host:port, counted across all its tabs. Every screen and
every open detail view holds a stream. So a screen with five Registers views
open uses all six, and the next click, even a move to another screen, waits for
a connection that never frees. Over HTTP/2 all of them share one connection.

On its first start a station makes a **self-signed certificate** (`core/tls.py`)
for its hostname, its fully qualified name, `localhost` and the loopback
addresses, valid for 825 days, and keeps it at `/app/tls/hmi.pem`, key
included. Restarts keep it. It is replaced only when it is about to expire or
stops covering a name, because every browser that accepted it would have to
accept the new one.

- **Browsers warn about it** until it is trusted, and Chrome remembers that
  an operator went past the warning for only about a week. To stop the
  warning, import the certificate on the stations
  (`openssl x509 -in hmi.pem` prints just the certificate), or give the station
  one from a CA they already trust: `TLS_CERT`/`TLS_KEY` and
  `TLS_SELF_SIGNED=0`.
- **Keep `/app/tls` on a volume**, or a rebuilt container makes a new one.
- **Add the names operators type** with `TLS_NAMES` (a DNS alias, an IP
  address). The certificate is remade to cover them on the next start.
- The plain port still answers `/health/…` itself, so a container probe needs
  no certificate.
- A standalone camera gateway serves HTTPS on 8083 with the same certificate
  (point `CAMERA_GATEWAY` at `https://…:8083`): an HTTPS page may not open a
  plain `ws://` socket.

`make run` stays plain HTTP on 8082. `make run-tls` serves HTTPS the way the
image does, with its certificate in `.tls/`.

## Adding a screen

```bash
mkdir zones/01/chillers
cp zones/DEV/chillers/gui.yaml zones/01/chillers/
$EDITOR zones/01/chillers/gui.yaml      # change the PV names
make run ZONE_CODE=01
```

That is the whole loop: no Python, no route, no registry, no menu to update. The
screen works against the simulator immediately, because the components it uses
declare what their PVs are — and for the same reason `python ioc/generate.py`
gives it a real EPICS database too.

[zones/README.md](zones/README.md) has the details, including the YAML traps
(`OFF` is a boolean) and what `range:` and `alarm:` are for.

## Adding a new kind of piece

[components/README.md](components/README.md). A component is a folder with a
Python file and a template: a name, a pydantic `Config` (which is its
documentation and its error messages), a `setup()` that declares the live parts,
and a `pv_specs()` that says what each PV is. `components/valve/` is the
smallest one; copy it.

## How a value reaches the screen

```
EPICS ──camonitor──▶ PvHub ──invalidates──▶ render loop ──SSE──▶ browser
        (aioca)      cache                  re-renders only
                       │                    the affected widgets
                       └──▶ page render (first paint already has values)
```

1. **`core/epics/`** holds the monitors. One per distinct (PV, datatype) —
   `PvId` carries both, because an enum record read natively delivers its index
   and read as `enum_string` delivers its state name, and a screen needs
   different ones in different places. The hub ref-counts, caches, and hands out
   *invalidations* rather than values.
2. **A component** declares widgets: for each live part, its DOM `id`, the PVs
   it reads, and how to turn readings into a template context.
3. **`core/page.py`** keeps the reverse index (PV → widgets) and renders —
   either the whole screen, or just the widgets a change touched.
4. **`core/routes.py`** runs the loop: wait for a change, let the burst settle
   for `RENDER_INTERVAL`, re-render the touched widgets, push one
   `datastar-patch-elements` event. It is a Quart blueprint, and the loop is an
   async generator handed straight to the response — a closed tab arrives as
   `GeneratorExit`, which is what closes the subscription.

One renderer serves both paths, so a cell pushed over SSE is byte-identical to
the cell the page was rendered with. There is a test for exactly that
(`test_patch_markup_matches_what_the_page_rendered`).

A camera image does not take this path: 2 MiB ten times a second is not a
value to cache, compare and render as HTML. Frames go from their own
on-demand monitors to a binary WebSocket and a canvas — see
[cameras/](cameras/README.md), including what a hundred cameras cost.

### Widget granularity

A widget is a **value cell, pill or list — never a row**. Labels, cog buttons,
inputs and preset chips are rendered once and never patched, so a patch cannot
land in the middle of an operator typing a setpoint or close a panel they just
opened. Expandable regions are always rendered and shown/hidden client-side by a
Datastar signal, with one exception: a register tree's modules. A device has
hundreds of registers, and setting up every row held a browser for a second
before it drew the view. So the view arrives as its modules' headers, a module's
rows are fetched when it is opened (`/api/module`), and the view's stream sends
and subscribes only the open modules' readings (`Page.showing`).

One widget per *screen* would repaint everything whenever any of forty PVs
twitched; one per *PV* would mean hundreds of ids. A cell is the unit an
operator reads, and also the unit that changes.

### Colour

- components own **geometry**; they emit `data-tone-surface` ("I am the element
  that paints") and `data-tone` ("this is the tone");
- `core/static/css/hmi.css`'s tone layer owns **colour**;
- `core/render/severity.py` is the only thing that decides *which* tone applies
  — transport loss > EPICS severity > a component's own emphasis.

So a component cannot invent its own red, and a "this is good" emphasis can
never paint over an alarm.

## Writes

Every control posts to one endpoint, in one of two forms:

```html
data-on:click="@post('/api/write?pv=…&value=1')"          <!-- fixed value -->
data-on:click="@post('/api/write?pv=…&signal=nl2_set')"   <!-- operator's value -->
```

`@post` sends every Datastar signal with the request, so the second form only
has to name which signal carries the value. The response is SSE events that
patch the status line.

A component builds both from its `actions:` and `setpoint:` config — see
`components/templates/rows.html`. A *command* PV is a trigger: the control system
turns one press into a coordinated chain of writes, and a component declares that
chain once (`PvSpec(command=True, effects=…)`) for both the simulator and the
local IOC.

### Exclusive write control

Everything a component writes is under **control**: one browser tab at a time
may use it (`core/locks.py`). Control is taken and released per component — a
device — and checked per PV. A laser is one unit with all of its buttons and
every register setpoint in its views, so no desk can write a register of a
laser another desk is running. A component leaves control only when the screen
says `exclusive: false` on it; a write its own type knows to be harmless (a
register's refresh) is shared by the type's code.

- **First come.** The first tab to open a screen gets every unit on it that
  nobody holds, with nothing to press. A laser hidden with the screen's
  checkboxes is not taken.
- **One strip per unit.** Under a laser's header (and its Registers and ModBox
  views), or in a valve's or motor's cog: **Take control**, **Release**,
  **Force**. Its controls carry no strip of their own; they are enabled only in
  the tab that has the unit. On a laser, so are the buttons that open a write
  dialog — its cogs and its registers' SET — so another desk cannot open one.
- **Read-only elsewhere.** Every other tab sees the unit's controls disabled,
  and who holds it, from where and since when:
  `jsvacha · 10.78.4.21 · vacuum · since 14:02`. The streams push this to each
  tab as the lock moves.
- **Release.** The holder gives control back. Any page that opens while it is
  free takes it.
- **Force.** Anyone signed in can take the whole unit from the holder after a
  `confirm()` naming it. The holder's screen goes read-only and says
  `taken over by … at 14:05`.
- **Lapse.** If no screen showing any of the unit has been open in the
  holder's tab for `LOCK_GRACE_SECONDS` (default 60), it is released. A reload
  or a stream reconnect within that time keeps it.
- **Pass.** If exactly one other tab is showing any of the unit when it lapses,
  control passes to that tab, which is told `Control of … passed to you`. With
  two or more waiting it is left free.
- **Overlaps.** Two units writing the same PV are taken as one, and the
  station logs a warning at start-up. Control is meant to be separated by
  device, so an overlap is usually a slip in one screen.

A tab is identified by an id the page puts in `sessionStorage` and sends as the
`tab` signal. A holder is that tab *and* the user signed in on it, so the id is
not a credential. `/api/write` refuses a controlled PV to any other tab, a
`curl` included. `POST /api/lock?unit=…&action=take|release|force` changes a
lock (`pv=…` names the unit by one of its PVs). Screens with anything under
control keep their stream open while the tab is hidden, because a tab in the
background is still the tab that holds control.

Every take, release, force (a WARNING naming both users), lapse, pass and refused
write is logged under `core.locks` / `core.routes`. `/monitor` lists who holds
which unit, and every PV it covers.

Limits worth knowing:

- Locks live in one HMI process, in memory. A restart releases all of them.
  Two processes serving one zone (L4 lists both `aton-deploy20` and
  `aton-debug20`) don't see each other's locks.
- Only writes made through this HMI are governed. Phoebus, `caput` and other
  tools bypass it. EPICS Access Security is what enforces anything at the IOC.
- A browser's "Duplicate tab" copies `sessionStorage`, so the duplicate is the
  same tab as far as the lock is concerned.

## Two kinds of "disconnected"

Two failures with two different operator responses, so two sentences:

- **`#link-banner`** — the *server* cannot reach EPICS. Channel Access has no
  session to query, so the hub judges it the way an operator would: the link is
  down when it is monitoring PVs and **not one of them** currently has a usable
  reading (a gateway restart disconnects every channel at once; one dead IOC does
  not, and shows as `PV DSC` on its own rows). Pushed on the heartbeat; every
  readout greys out and keeps its last value.
- **the `$_age` watchdog** — the *browser* is no longer receiving the stream.
  `data-on-interval` counts seconds, every heartbeat resets it, and the banner
  appears past 6. Without it a frozen page looks exactly like a quiet machine.

## The monitor page

`/monitor` answers the first questions asked when a station misbehaves, from
state the process already keeps. Like every screen it is rendered on the
server and patched live over one SSE stream, here on the heartbeat:

- **Overview**: zone and how it was resolved, backend, uptime, EPICS link,
  error and warning counts for this run, the process (PID, host, memory,
  threads, event-loop lag), and the settings and `EPICS_CA_*` it runs with.
- **Clients**: every open stream, with its user, address, browser, screen,
  how long it has been open and when it last sent. Sessions are stateless
  cookies, so the open streams are the honest list of who is connected
  (`core/clients.py`).
- **Screens**: for each one, how many are open, by whom, and its size.
- **Write control**: every exclusive PV someone holds, with the user, address,
  screen, when control was taken, and whether it is about to lapse
  (`LockTable.held()`).
- **CA monitors**: every (PV, datatype) the hub monitors, with problems first
  (disconnected, INVALID, MAJOR, MINOR). Each row shows its subscriber count,
  state, value, update count and last arrival (`PvHub.monitors()`).
- **Log**: newest first, coloured by level, with `key=value` pairs picked out.
  It can be filtered by level, by category (sign-in, writes, streams, EPICS)
  and by text, and `/monitor/logs.txt` downloads all of it as text.

The log comes from the **log book** (`core/logbook.py`), a second handler on
the root logger beside the console. It keeps the last 2000 records in memory.
With `LOG_DIR` set it also writes a rotating JSON-lines file there (10 MB × 6)
and reads it back on start-up, so the run before a restart is still on the
page, under a divider. A `LOG_DIR` that cannot be written stops the start.

The CA monitors list and the log are kept short, so the whole page fits on
one screen. Each has a **full screen** button that expands it to fill the
window, and Esc closes it.

Any signed-in user can open it, the same as `/stats`. All filtering happens in
the browser, and the page never writes to the machine.

## Configuration

| Variable | Default | Meaning |
| --- | --- | --- |
| `ZONE_CODE` | *(from the hostname)* | Which `zones/<code>/` to serve |
| `SESSION_SECRET` | — | Signs the session cookie. **Required** unless `DEV=1` |
| `SESSION_HOURS` | `720` | How long a station may go unused before signing in again (30 days); every request renews it |
| `SESSION_COOKIE_SECURE` | `0` | `Secure` on the cookie when TLS ends at a proxy in front. Not needed with `TLS_CERT`, which sets it |
| `LDAP_SERVER_URL` | — | e.g. `ldap://10.78.0.11`. Unset means LDAP sign-in is off |
| `LDAP_UPN_DOMAIN` | `lcs.local` | `<user>@<this>` is what gets bound |
| `LDAP_USE_TLS` | `0` | LDAPS (port 636). Certificates are not verified yet — see the gaps |
| `LDAP_TIMEOUT_SECONDS` | `5` | How long a sign-in waits for the directory |
| `EPICS_BACKEND` | `sim` | `sim` (built-in simulator) or `aioca` (real network) |
| `PORT` / `HOST` | `8082` / `0.0.0.0` | The port the React app used; operators have it bookmarked. With TLS on it only redirects to `TLS_PORT` |
| `TLS_CERT` | — *(image: `/app/tls/hmi.pem`)* | The certificate, PEM. Set: HTTPS (and HTTP/2) on `TLS_PORT`. See [HTTPS](#https) |
| `TLS_KEY` | — | Its private key. Unset: the key is in `TLS_CERT`'s file |
| `TLS_SELF_SIGNED` | `0` *(image: `1`)* | Make a self-signed certificate at `TLS_CERT` when there is none, or it is expiring or misses a name |
| `TLS_NAMES` | — | Comma-separated names a self-signed certificate covers besides the hostname and localhost |
| `TLS_PORT` | `8443` | Where HTTPS listens. Set it to `PORT` for HTTPS alone, with no redirect |
| `RENDER_INTERVAL` | `0.15` | Seconds a burst of updates is collected before one render |
| `HEARTBEAT_SECONDS` | `2.0` | Stream heartbeat; must stay well under the watchdog's 6 s |
| `PREWARM` | `1` | Hold the screens' monitors for the process lifetime, so the first render has real values |
| `PALETTE` | — | `l4-goggles` repaints every negative indication in a colour that survives the L4 hall's safety goggles |
| `SIM_TICK_SECONDS` | `1.0` | Simulator update rate |
| `SIM_SEED` | `1` | Fixed seed keeps a demo reproducible; set empty for fresh noise |
| `ZONES_ROOT` | `zones/` | Where the zone folders live |
| `DEV` | `0` | Reload templates on every render, **and accept `test`/`test`** |
| `LOG_LEVEL` | `INFO` | |
| `LOG_DIR` | — | Keep the log book on disk here too (rotating `eli-hmi.jsonl`), so `/monitor` shows the run before a restart. Unset: memory only |
| `CAMERA_GATEWAY` | `embedded` | Who serves camera frames: this process, a standalone gateway's URL (`https://station:8083`), or `off`. See [cameras/](cameras/README.md) |
| `CAMERA_PORT` | `8083` | Where the standalone gateway (`python -m cameras`) listens |
| `ARCHIVER_URL` | — | The archiver to read history from, instead of the zone's `archiver:` or the simulator's made-up history. See [zones/](zones/README.md#where-the-zones-history-is) |

Channel Access reads its own environment too (`EPICS_CA_ADDR_LIST`,
`EPICS_CA_AUTO_ADDR_LIST`); nothing here overrides it.

Operational endpoints: `/health/live`, `/health/ready` (503 until the hub is
up), `/stats` (screens, widget and PV counts, monitor and stream counts, and how
the zone was resolved), `/monitor` (the dashboard above) and
`/monitor/logs.txt` (the whole log book as text).

## What it replaced

Until this repository became this one app, it also held a Next.js frontend, a
FastAPI + `aioca` WebSocket gateway, a Go PV simulator and a `docs/` tree of
ADRs. They are all in git history; this table maps each to its successor.

| Former stack | Here |
| --- | --- |
| Next.js app, React components, CSS Modules | Jinja templates + one stylesheet (`core/static/css/hmi.css`) |
| `useWebSocketData` subscribing per component | server-side subscription + render loop (`core/routes.py`) |
| WebSocket `/ws/pvs` carrying JSON values | SSE `/<screen>/stream` carrying rendered HTML |
| `websocket_pv_manager.py` fan-out | `core/epics/hub.py` |
| `severity.ts`, `severity-presentation.ts`, `pv-tooltip.ts` | `core/render/severity.py` |
| `Values.tsx` readout primitives | `core/render/readouts.py` |
| `pv-helpers.ts`, `format.ts`, `units.ts` | `core/render/formatting.py` |
| `config/schema.ts` (zod) | each component's `Config` (pydantic) |
| `npm ci` against `package-lock.json` | `uv sync --locked` against `uv.lock` |
| NextAuth + `ldap-authentication` + an HS256 JWT on the wire | `core/auth.py`: one LDAP bind, one signed cookie |
| `proxy.ts` redirecting unauthenticated page routes | `core/login.py`'s middleware, covering pages, streams and writes |
| `MODULES` registry + `src/proxy.ts` route enforcement | the zone's folder listing |
| Go mock server (`l4_opcpa.go`) | `core/epics/sim_backend.py`, seeded from `pv_specs()` |
| `backend/epics` hand-written IOC database | `ioc/` — generated from `pv_specs()` |
| `POST /pv/<NAME>` | `POST /api/write` |

## Known gaps in this draft

- **Never reviewed against the React page side by side.** The layout itself has
  been reviewed (`tools/snapshot.py` renders it), and no reading truncates at
  1280–2560px — but nobody put the two apps next to each other before the React
  one was retired.
- **No webfont is shipped.** The stylesheet asks for Roboto Condensed and falls
  back to Arial Narrow, and the fixed 8.5rem label column was measured with
  Roboto Condensed: on a machine without it, the longest device labels
  ("Regen SY3PL50M:32") truncate by a few pixels. They carry the full text as a
  tooltip, but vendoring the font beside `datastar.js` is the fix.
- **No group or role check.** Authorisation is the zone — a station reaches
  only its own zone's network — so anyone the directory knows can sign in to a
  station and write to it. A
  `LDAP_REQUIRE_GROUP` would need a bind-and-search instead of a simple bind.
  The same goes for `/monitor`: anyone signed in sees the other users' names
  and addresses and the log. And for the Data Browser: anyone signed in can
  read any PV's history and live value by its name, not only what the
  screens show.
- **LDAPS does not verify the certificate** (`LDAP_USE_TLS=1` encrypts but
  trusts anything), as the React app's `rejectUnauthorized: false` did. Fine
  on a closed zone network, not fine over anything wider.
- **A self-signed certificate is a warning on every browser, again every
  week or so,** until the stations import it or a CA's certificate replaces it. Chrome also keeps
  nothing in its HTTP cache from a site whose certificate it doesn't trust, so
  until then every page load fetches the stylesheet and `datastar.js` again.
- **Nothing rate-limits sign-in attempts.** The console shows a wave of them;
  nothing slows one down.
- **A session cannot be revoked.** A stateless cookie is valid until it expires
  (`SESSION_HOURS`, renewed on every request, so a copy in use never expires);
  signing out clears the browser's copy. Rotating
  `SESSION_SECRET` and restarting invalidates every session at once, which is
  the only lever.
- **The vacuum modules from the React app** (`p3`, `l3bt`, `l4fbt`) were not
  ported before it was retired. They would be `panel` + `value` + `group` screens, or a component of
  their own if the volume/connector layout is worth one.
- **CSS Modules' scoping is gone** — class names are global and kebab-case.
- **The `l4-goggles` palette** is selected by `PALETTE=l4-goggles`, not yet by
  an operator-facing control.
- **No metadata tier for units/precision.** Subscriptions run at `FORMAT_TIME`,
  which carries severity, status and timestamp but not EGU or PREC, so units
  come from the config. `resolve_units`/`resolve_format` already have the slot.
- **A cog panel closes on press, not on success**, and `Escape` closes it but an
  outside click does not.

## Conventions

- The port is **8082**, not 8000 or 3000. With HTTPS on, as in the image, it
  redirects to **8443**.
- Commit subjects are short imperative; prefix with the Jira/issue id when
  there is one (e.g. `OPHMI-15: ...`).
- See [AGENTS.md](AGENTS.md) for guidance aimed at coding agents.
