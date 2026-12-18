"""The framework: how a zone's YAML becomes a live screen in a browser.

You rarely need to come in here. Adding a screen is a folder under `zones/`;
adding a new kind of thing a screen can show is a folder under `components/`.

    zones.py        the folder layout, hostname -> zone, GUI discovery
    macros.py       $(NAME) in a component's YAML, from its own `macros:`
    components.py   the component contract: Config, setup(), pv_specs(), cameras()
    page.py         a screen: full render, and the patch for a change
    routes.py       page / stream / write endpoints
    auth.py         an LDAP bind, and the signed cookie that remembers it
    login.py        the sign-in page, the gate in front of every route and socket
    monitor.py      /monitor: clients, screens, cameras, CA monitors and the log, live
    browser.py      /browser: the Data Browser, PVs added by name, a trend chart each
    trend_ranges.py the time ranges a trend shows, in the dialog, the Data Browser and its links
    clients.py      the open SSE streams — who is watching what, from where
    logbook.py      recent log records for /monitor, optionally kept on disk
    server.py       start-up: resolve the zone, seed the simulator, warm the cache
    tls.py          the self-signed certificate a station makes for HTTPS (and HTTP/2)
    epics/          monitors, cache, the simulator, aioca
    archiver/       a PV's past samples: the zone's archiver, or the simulator's
    render/         severity -> tone, readouts, number formats
    jinja.py        template search path and the widget renderer

Camera images take a path of their own, outside `core/`: see `cameras/`.
"""
