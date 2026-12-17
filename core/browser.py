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

from quart import Blueprint, Response, abort, current_app

from core.routes import TREND_STREAM_MAX_PVS, actor, current_palette

SLUG = "browser"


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
        html = hmi.jinja.get_template("browser.html").render(
            zone=hmi.zone,
            menu=hmi.zone.menu(),
            gui=_Tool(),
            backend_label=hmi.settings.backend_label,
            palette=current_palette(hmi.settings),
            user=who.user if who else None,
            trends=True,
            max_pvs=TREND_STREAM_MAX_PVS,
        )
        return Response(html, content_type="text/html; charset=utf-8")

    return browser
