"""The Data Browser (OPHMI-57, first version OPHMI-59): PVs added by their
exact name, each drawn as a trend of its history and live samples.

A tool beside `/monitor`, not a zone screen: nothing on it comes from YAML,
and nothing on it writes to the machine. The page is a shell rendered once.
`core/static/js/trend.js` draws a chart per PV from `/api/history` and keeps
them all going on one `/api/trend/stream`, the trend dialog's chart and feed.

Offered only on a zone with an archiver, as the trend dialog is: without one
there is no history to browse.
"""

from __future__ import annotations

from dataclasses import dataclass

from quart import Blueprint, Response, abort, current_app, request

from core.routes import TREND_STREAM_MAX_PVS, actor, current_palette, is_pv_name

SLUG = "browser"


@dataclass(frozen=True)
class Range:
    """One of the time ranges a plot shows: its name in a link, its length,
    and its button's label."""

    name: str
    seconds: int
    label: str


#: The trend dialog's ranges, named in a link as `?range=24h`.
RANGES = (
    Range("10m", 600, "10 min"),
    Range("1h", 3600, "1 h"),
    Range("24h", 86400, "24 h"),
    Range("7d", 604800, "7 d"),
)
DEFAULT_RANGE = "1h"
_BY_NAME = {r.name: r for r in RANGES}


@dataclass(frozen=True)
class Plot:
    """What a link asks the Data Browser to show (`?pv=A&pv=B&range=24h`), as
    far as a plot can show it: the PVs in the link's order, each once, and the
    range. A link is typed or edited by hand, so what it asks for that no plot
    holds is left out, and said, rather than refusing the rest."""

    pvs: tuple[str, ...]
    range: Range
    left_out: tuple[str, ...] = ()


def plot_from(args) -> Plot:
    pvs: list[str] = []
    left_out: list[str] = []
    for name in args.getlist("pv"):
        if not name or name in pvs:
            continue
        if not is_pv_name(name):
            left_out.append(f"“{name[:80]}” is not a PV name")
            continue
        pvs.append(name)
    if len(pvs) > TREND_STREAM_MAX_PVS:
        extra = pvs[TREND_STREAM_MAX_PVS:]
        left_out.append(
            f"a plot shows at most {TREND_STREAM_MAX_PVS} PVs, so "
            f"{', '.join(extra)} {'is' if len(extra) == 1 else 'are'} not shown"
        )
        del pvs[TREND_STREAM_MAX_PVS:]
    asked = args.get("range", DEFAULT_RANGE)
    if asked not in _BY_NAME:
        names = ", ".join(r.name for r in RANGES)
        left_out.append(f"“{asked[:20]}” is not a range ({names}), so it is {DEFAULT_RANGE}")
        asked = DEFAULT_RANGE
    return Plot(tuple(pvs), _BY_NAME[asked], tuple(left_out))


@dataclass(frozen=True)
class _Tool:
    """Stands in for a `Gui` where `base.html` asks which screen this is."""

    slug: str = SLUG
    title: str = "Data Browser"


def build_browser_blueprint() -> Blueprint:
    browser = Blueprint("browser", __name__)

    @browser.get(f"/{SLUG}")
    async def page() -> Response:
        hmi = current_app.hmi
        if hmi.archiver is None:
            abort(404)
        who = actor()
        plot = plot_from(request.args)
        html = hmi.jinja.get_template("browser.html").render(
            zone=hmi.zone,
            menu=hmi.zone.menu(),
            gui=_Tool(),
            backend_label=hmi.settings.backend_label,
            palette=current_palette(hmi.settings),
            user=who.user if who else None,
            trends=True,
            max_pvs=TREND_STREAM_MAX_PVS,
            ranges=RANGES,
            plot=plot,
        )
        return Response(html, content_type="text/html; charset=utf-8")

    return browser
