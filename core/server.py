"""Application entry point — one process that is both the HMI and its EPICS
gateway.

    make run                                   # simulator, DEV
    ZONE_CODE=01 EPICS_BACKEND=aioca uv run python -m core
    uv run python -m core                      # zone from the hostname

What happens at start-up, in order, because each step can fail in a way that
should stop the process rather than produce a plausible-looking screen:

1. Work out the zone (`core.zones.resolve_zone_code`) — the environment, else
   the hostname. Ambiguity is fatal: a control room screen quietly showing
   another zone's PVs is worse than one that did not start.
2. Read the zone folder: every GUI folder becomes a screen, a route and a menu
   entry, and every component's YAML block is validated.
3. Ask each component what its PVs are (`pv_specs`) and hand those to the
   simulator, so a screen written in YAML works with no IOC.
4. Work out who is allowed in (`core.auth`) — LDAP, and the built-in test
   account when `DEV=1` — and refuse to start in production without a session
   secret, because the alternative is signing every operator out on each deploy.
5. Open the monitors and warm the cache, so the first page render has values.

The framework is Quart: Flask's API — routes, blueprints, `request`, `g` — on
ASGI, which is what an app whose main output is a long-lived SSE response
needs. Hypercorn, by the same author, serves it.
"""

from __future__ import annotations

import asyncio
import logging
import signal
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from quart import Quart, jsonify, redirect, request

from core.auth import Authenticator, SessionCodec, config_from_env, log_startup, session_secret
from core.browser import build_browser_blueprint
from core.clients import ClientRegistry
from core.epics.hub import PvHub
from core.jinja import STATIC_ROOT, create_environment
from core.locks import LockTable
from core.logbook import LogBook
from core.login import build_login_blueprint, install_gate, install_socket_gate
from core.monitor import build_monitor_blueprint
from core.page import (
    Page,
    build_pages,
    describe_components,
    describe_on_reconnect,
)
from core.routes import build_blueprint
from core.settings import Settings, SettingsError
from core.tls import TlsError, ensure_self_signed, station_names
from core.zones import Zone, ZoneError, load_zone, resolve_zone_code

logger = logging.getLogger(__name__)


@dataclass
class Hmi:
    """Everything a request needs, assembled once at start-up.

    Quart has no `app.state`, and module-level globals would make two apps in
    one process — which every test creates — share a hub. So this hangs off the
    app as `app.hmi`, and a view reaches it through `current_app.hmi`.
    """

    settings: Settings
    zone: Zone
    hub: PvHub
    jinja: Any
    pages: dict[str, Page]
    authenticator: Authenticator
    sessions: SessionCodec
    #: The screen `/` redirects to, and where signing in lands by default.
    home: str = "/"
    warm: Any = field(default=None, repr=False)
    #: Set when the process is stopping, so open SSE streams end themselves.
    #: Without it Ctrl-C hangs: see `_shutdown_trigger`.
    shutting_down: asyncio.Event = field(default_factory=asyncio.Event, repr=False)
    #: Bounds each component accepts for the PVs it writes, keyed by PV, built
    #: once from what the components declared. The write endpoint consults it
    #: for every write, whatever posted it.
    write_limits: dict[str, Any] = field(default_factory=dict, repr=False)
    #: Every open SSE stream — who, from where, on which screen. `/monitor`
    #: reads it; sessions are stateless, so this is the list of who is connected.
    clients: ClientRegistry = field(default_factory=ClientRegistry, repr=False)
    #: Wall-clock start of the process, for the uptime `/monitor` shows.
    started_at: float = field(default_factory=time.time)
    #: Recent log records, structured, for `/monitor`. On the root logger
    #: while the app is serving (see `start` / `stop` in `create_app`).
    logbook: LogBook = field(default_factory=LogBook, repr=False)
    #: Which tab holds each exclusive PV. One table for the whole app, shared
    #: by every screen, the write endpoint and `/monitor` (`core.locks`).
    locks: LockTable = field(default_factory=lambda: LockTable(()), repr=False)
    #: The task that releases locks abandoned past the grace period.
    lock_sweeper: Any = field(default=None, repr=False)
    #: Camera frames, when this process serves them (`CAMERA_GATEWAY=embedded`):
    #: a `cameras.routes.CameraService`. `None` when a standalone gateway or
    #: nothing does; `/monitor` then asks the gateway, or says so.
    cameras: Any = field(default=None, repr=False)
    #: The zone's archiver, for what a PV did before this process watched it
    #: (`core.archiver`). `None` when the zone names none.
    archiver: Any = field(default=None, repr=False)


def build_backend(settings: Settings, zone: Zone):
    """Pick the source of PV data.

    `sim` is the development and demo path and is self-contained: it is seeded
    from the components' own `pv_specs()`, so a new YAML screen needs no mock
    written for it. `aioca` is the production target and is imported lazily, so
    a laptop without `epicscorelibs` can still run the UI.
    """
    if settings.epics_backend == "aioca":
        from core.epics.aioca_backend import AiocaBackend

        return AiocaBackend()
    if settings.epics_backend != "sim":
        raise SettingsError(
            f"EPICS_BACKEND={settings.epics_backend!r} is not recognised "
            f"(expected 'sim' or 'aioca')"
        )
    from core.epics.sim_backend import SimBackend, seed_from_specs

    backend = SimBackend(tick_seconds=settings.sim_tick_seconds, seed=settings.sim_seed)
    specs = [spec for gui in zone.guis for spec in gui.all_pv_specs()]
    seed_from_specs(backend, specs)
    return backend


def build_archiver(settings: Settings, zone: Zone, backend):
    """Where history comes from — the archive counterpart of `build_backend`.

    `ARCHIVER_URL` first, then the simulator's own history: a laptop has no
    archiver, and the real one knows nothing of a simulated value anyway. A
    station on EPICS reads the archiver its zone names, or has none.
    """
    from core.archiver import CpvaArchiver, SimArchiver

    if settings.archiver_url:
        return CpvaArchiver(settings.archiver_url)
    if settings.epics_backend == "sim":
        return SimArchiver(backend, tick_seconds=settings.sim_tick_seconds)
    return CpvaArchiver(zone.archiver) if zone.archiver else None


def build_frame_source(settings: Settings, cameras):
    """Where camera frames come from — the camera counterpart of
    `build_backend`. The simulator needs nothing seeded: it draws from each
    camera's own declaration when the camera is opened."""
    if settings.epics_backend == "aioca":
        import os

        from cameras.ca import CaFrameSource, CameraError, array_bytes_problem

        problem = array_bytes_problem(cameras.values(), os.environ)
        if problem:
            raise CameraError(problem)
        return CaFrameSource()
    from cameras.sim import SimFrameSource

    return SimFrameSource(seed=settings.sim_seed)


def create_app(settings: Settings | None = None) -> Quart:
    settings = settings or Settings.from_env()
    logging.basicConfig(
        level=settings.log_level,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )

    code, how = (
        (settings.zone_code, "ZONE_CODE") if settings.zone_code else resolve_zone_code()
    )
    zone = load_zone(code, resolved_by=how)
    if not zone.guis:
        raise ZoneError(
            f"zone {code} has no screens: add a folder with a gui.yaml under {zone.path}"
        )

    env = create_environment(auto_reload=settings.dev)
    # One table for the zone: a PV that one screen marks exclusive is locked
    # on every screen with a control for it.
    locks = LockTable(zone.control_units(), grace_seconds=settings.lock_grace_seconds)
    backend = build_backend(settings, zone)
    archiver = build_archiver(settings, zone, backend)
    # A number opens its trend only where there is history to draw, and so
    # does the Data Browser: every page's header links to it only then.
    pages = build_pages(zone, env, locks, trends=archiver is not None)
    env.globals["data_browser"] = archiver is not None
    hub = PvHub(backend)
    # Built here rather than at serve time so an unusable LOG_DIR stops the
    # start, like a missing SESSION_SECRET; attached in `start` below.
    logbook = LogBook(directory=settings.log_dir or None)

    # Sign-in, before anything is served. `session_secret` raises rather than
    # inventing a key outside development: a generated key works perfectly until
    # the process restarts, which is the worst possible moment to discover it.
    authenticator = Authenticator(config_from_env(), dev_account=settings.dev)
    sessions = SessionCodec(
        session_secret(settings.session_secret, dev=settings.dev),
        hours=settings.session_hours,
    )

    app = Quart(
        __name__,
        static_folder=str(STATIC_ROOT),
        static_url_path="/static",
        # Pages are rendered through our own Jinja environment (`core.jinja`),
        # which also searches `components/`, so Quart's own template loader is
        # deliberately switched off rather than left to shadow it.
        template_folder=None,
    )
    app.hmi = Hmi(
        settings=settings,
        zone=zone,
        hub=hub,
        jinja=env,
        pages=pages,
        authenticator=authenticator,
        sessions=sessions,
        logbook=logbook,
        locks=locks,
        archiver=archiver,
        home=f"/{next(iter(pages))}" if pages else "/",
        write_limits={
            pv: limits
            for page in pages.values()
            for component in page.gui.walk()
            for pv, limits in component.limits.items()
        },
    )

    # Camera frames, when this process serves them itself. Same shutdown event
    # as the screens' streams, so Ctrl-C ends the camera sockets too.
    app.cameras = None
    if settings.cameras_embedded:
        from cameras.hub import CameraHub
        from cameras.routes import CameraService, build_camera_blueprint

        cameras = zone.cameras()
        app.cameras = CameraService(
            hub=CameraHub(cameras, build_frame_source(settings, cameras)),
            shutting_down=app.hmi.shutting_down,
        )
        app.register_blueprint(build_camera_blueprint())
        install_socket_gate(app, sessions)
    app.hmi.cameras = app.cameras

    @app.before_serving
    async def start() -> None:
        # First, so the dashboard's log has the whole start-up in it.
        app.hmi.logbook.attach()
        await hub.start()
        # What a monitor cannot answer, asked once: whether a record is an
        # enum and must be read by name, what it will accept, what it is
        # measured in. Before anything subscribes, because a component may
        # re-declare its widgets on the answer — and before `prewarm`, so the
        # subscription it holds is of the final PV set.
        await describe_components(hub, pages)
        describe_on_reconnect(hub, pages)
        if app.cameras is not None:
            await app.cameras.hub.start()
        if settings.prewarm:
            # Hold a subscription for every screen's PVs for the process
            # lifetime, so the cache is warm before anyone loads a page.
            # Without it the first render is a grid of `<>` — server-side
            # rendering only buys anything if the server already knows.
            #
            # The cost is monitors open with nobody watching. For a station
            # whose whole job is to display these screens that is the right
            # trade; set PREWARM=0 where it is not.
            pvs = set().union(*(page.all_pvs for page in pages.values())) if pages else set()
            app.hmi.warm = await hub.subscribe(pvs)
        # Anything a component fetches for itself — a device's own catalog —
        # for the same reason: the first render should already know.
        for page in pages.values():
            for component in page.gui.walk():
                await component.warm()
        app.hmi.lock_sweeper = asyncio.create_task(_sweep_locks(locks))
        if locks.exclusive:
            # Locks live in memory, so a restart is a release of every one of
            # them — said once, so nobody wonders where their control went.
            logger.info(
                "exclusive write control: %d PV(s), all free after start-up",
                len(locks.exclusive),
            )
        log_startup(
            authenticator,
            cookie_secure=settings.cookie_secure,
            hours=settings.session_hours,
        )
        logger.info(
            "%s ready — zone %s (%s, from %s), %s, %d screen(s): %s",
            settings.app_name,
            zone.code,
            zone.title,
            zone.resolved_by,
            settings.backend_label,
            len(zone.guis),
            ", ".join(f"/{gui.slug}" for gui in zone.guis),
        )

    @app.after_serving
    async def stop() -> None:
        if app.hmi.lock_sweeper is not None:
            app.hmi.lock_sweeper.cancel()
        if app.hmi.warm is not None:
            await app.hmi.warm.close()
        await hub.stop()
        if app.cameras is not None:
            await app.cameras.hub.stop()
        if app.hmi.archiver is not None:
            await app.hmi.archiver.aclose()
        # Last, for the same reason — and so a test run, which builds an app
        # per module, does not leave a handler per app on the root logger.
        app.hmi.logbook.detach()

    app.register_blueprint(build_login_blueprint(home=app.hmi.home))
    app.register_blueprint(build_blueprint(pages, home=app.hmi.home))
    app.register_blueprint(build_monitor_blueprint())
    app.register_blueprint(build_browser_blueprint())
    if settings.tls and settings.tls_port != settings.port:
        # Before the gate, so a bookmark goes straight to HTTPS rather than to
        # a sign-in form served in clear.
        install_https_redirect(app, settings.tls_port)
    # Registered after the blueprints but runs before every one of their views:
    # `before_request` hooks run in registration order, and nothing above is
    # reachable without passing this one.
    install_gate(app, home=app.hmi.home)

    @app.get("/health/live")
    async def health_live():
        return "live", 200, {"content-type": "text/plain; charset=utf-8"}

    @app.get("/health/ready")
    async def health_ready():
        ready = hub.started
        return jsonify({"status": "ready" if ready else "starting"}), (200 if ready else 503)

    @app.get("/stats")
    async def stats():
        """What the old gateway's /stats answered, for the same reason: when a
        screen is showing `<>`, the first question is whether anyone is
        monitoring that PV at all. It also reports how the zone was chosen,
        which is the second question.
        """
        return jsonify(
            {
                "zone": zone.code,
                "zone_title": zone.title,
                "zone_resolved_by": zone.resolved_by,
                "backend": settings.epics_backend,
                "auth": authenticator.mode,
                # The zone's screens, which is what the menu offers. A
                # component's detail view is served too, and listed below,
                # but it is shown in its component's place on a screen, not
                # navigated to.
                "screens": {
                    slug: {"title": page.gui.title, **page.sizes()}
                    for slug, page in pages.items()
                    if "/" not in slug
                },
                "detail_views": sorted(slug for slug in pages if "/" in slug),
                "monitored_pvs": hub.monitor_count,
                "open_streams": hub.subscriber_count,
                "link_ok": hub.link_ok,
            }
        )

    return app


def install_https_redirect(app: Quart, tls_port: int) -> None:
    """Send what arrives over plain HTTP to the same address over HTTPS.

    The plain port is the one operators have bookmarked, so it stays open
    and answers every request with a redirect to `tls_port` on the host name
    the browser used. The redirect is 307: it keeps a POST a POST, and unlike
    a permanent one, browsers don't keep it after the station goes back to
    plain HTTP. Health checks are answered here as well: a probe is given a
    port and should not have to trust the certificate.
    """

    @app.before_request
    async def to_https():
        if request.scheme != "http" or request.path.startswith("/health/"):
            return None
        host = urlsplit(f"//{request.host}").hostname or "localhost"
        if ":" in host:
            host = f"[{host}]"
        # The path as it arrived, still percent-encoded.
        path = request.scope.get("raw_path", b"").decode("latin-1") or request.path
        query = request.query_string.decode("latin-1")
        location = f"https://{host}:{tls_port}{path}" + (f"?{query}" if query else "")
        return redirect(location, 307)


async def _sweep_locks(locks: LockTable, interval: float = 1.0) -> None:
    """Release, once a second, every lock whose tab has been gone longer than
    the grace period. The table tells every screen showing the PV."""
    while True:
        await asyncio.sleep(interval)
        try:
            locks.sweep()
        except Exception:  # noqa: BLE001 - one bad sweep must not end the sweeping
            logger.exception("lock sweep failed")


def serve_config(settings: Settings, *, port: int | None = None):
    """Hypercorn's configuration, in one place so a test can serve the app the
    way a station does.

    With TLS on (`settings.tls`), HTTPS listens on `tls_port`, and Hypercorn
    offers HTTP/2 there by itself (ALPN), which is what the browser needs to
    put every stream on one connection. `port` stays open in plain HTTP, and
    the app redirects anything arriving there (`install_https_redirect`). A
    self-signed certificate is made here if it is wanted and missing, so every
    way of serving the app gets it.

    `port` names the one port a process other than the HMI listens on (the
    camera gateway): HTTPS there when TLS is on, and nothing to redirect.
    """
    from hypercorn.config import Config

    config = Config()
    if port is not None:
        config.bind = [f"{settings.host}:{port}"]
    elif settings.tls:
        config.bind = [f"{settings.host}:{settings.tls_port}"]
        if settings.tls_port != settings.port:
            config.insecure_bind = [f"{settings.host}:{settings.port}"]
    else:
        config.bind = [f"{settings.host}:{settings.port}"]
    if settings.tls:
        if settings.tls_self_signed:
            names = station_names(settings.tls_names)
            if ensure_self_signed(Path(settings.tls_cert), names):
                logger.warning(
                    "made a self-signed certificate at %s for %s; browsers warn about it "
                    "until it is trusted on the stations",
                    settings.tls_cert,
                    ", ".join(names),
                )
        if not Path(settings.tls_cert).is_file():
            raise SettingsError(f"TLS_CERT={settings.tls_cert!r}: no such file")
        if settings.tls_key and not Path(settings.tls_key).is_file():
            raise SettingsError(f"TLS_KEY={settings.tls_key!r}: no such file")
        config.certfile = settings.tls_cert
        # Hypercorn serves TLS only with both. One file can hold both.
        config.keyfile = settings.tls_key or settings.tls_cert
    config.loglevel = settings.log_level
    # An access line per request is noise on a station whose browser polls
    # nothing and holds one stream open, and the app already logs what matters
    # (sign-ins, writes, streams opening and closing). `DEV=1` turns it on for
    # the times when the question is "did that request even arrive".
    config.accesslog = "-" if settings.dev else None
    # A screen's stream is meant to stay open for a shift. Hypercorn's default
    # 60s keep-alive would close it between heartbeats.
    config.keep_alive_timeout = 600.0
    return config


def _shutdown_trigger(app: Quart):
    """What Hypercorn waits on to begin a graceful shutdown.

    Hypercorn installs its own SIGINT/SIGTERM handler when given no trigger,
    and that handler is enough to *start* the shutdown — but not to finish it.
    Its shutdown does `await server.wait_closed()` with no timeout, and since
    Python 3.12.1 that waits for every active connection to be dropped. A
    screen's SSE stream is a connection that never ends on its own, so the
    process waits for the browser and the browser waits for the process: Ctrl-C
    appears to do nothing, and pressing it again cannot help, because the
    handler only sets an event.

    Nothing delivers `terminated` to a response already in flight, so the
    streams have to be told. This trigger owns the same signals and sets
    `hmi.shutting_down` before returning, which ends every open stream; the
    responses then complete, the connections close and Hypercorn's own
    sequence proceeds as it does with no stream open at all.
    """

    def closing() -> None:
        logger.info("shutting down — closing %d open stream(s)", app.hmi.hub.subscriber_count)

    return signal_trigger(app.hmi.shutting_down, before=closing)


def signal_trigger(shutting_down: asyncio.Event, *, before=None):
    """Hypercorn's shutdown trigger for any of this repository's apps: wait for
    SIGINT/SIGTERM/SIGBREAK, then set `shutting_down` so open streams and
    sockets end themselves (see `_shutdown_trigger` for why they must)."""

    async def trigger() -> None:
        loop = asyncio.get_running_loop()
        stop = asyncio.Event()
        for name in ("SIGINT", "SIGTERM", "SIGBREAK"):
            sig = getattr(signal, name, None)
            if sig is None:
                continue
            try:
                loop.add_signal_handler(sig, stop.set)
            except NotImplementedError:
                # Windows: no loop-level handlers, but the C-level one works.
                signal.signal(sig, lambda *_: stop.set())
        await stop.wait()
        if before is not None:
            before()
        shutting_down.set()

    return trigger


def main() -> int:
    from hypercorn.asyncio import serve

    try:
        settings = Settings.from_env()
        app = create_app(settings)
        config = serve_config(settings)
    except (ZoneError, SettingsError, TlsError, ValueError) as exc:
        # Startup logs the failure and exits rather than serving a broken
        # screen: the zone *is* the page here, so there is nothing sensible to
        # render without one. A missing SESSION_SECRET lands here too — better
        # a station that will not start than one nobody can stay signed in to.
        # So does a certificate that is missing or could not be made: plain
        # HTTP instead would quietly bring back the connection limit.
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2
    asyncio.run(serve(app, config, shutdown_trigger=_shutdown_trigger(app)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
