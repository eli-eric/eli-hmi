"""OPHMI-54 spike: the same trends drawn by uPlot and by ECharts, to choose one.

    GET /spike/uplot      the trends, drawn with uPlot
    GET /spike/echarts    the same trends, drawn with ECharts

Development only: `create_app` registers this with `DEV=1` and never on a
station. Everything the spike adds is this module, `spike_trends.html`,
`static/js/spike/`, `static/css/spike.css` and the two vendored libraries
(`static/vendor/uplot-*`, `static/vendor/echarts-*`). Deciding is deleting
the loser's files; the winner moves into a `trend` component (OPHMI-56).

Both pages chart the same PVs from `/api/history` and run the same driver
(`static/js/spike/trends.js`): ranges, points per trace, live updates, the
palette and the timings. Only the drawing differs, in one adapter per library
(`static/js/spike/uplot.js`, `static/js/spike/echarts.js`), so how much code
each library needs is part of the comparison too.
"""

from __future__ import annotations

import gzip
import json
from functools import lru_cache

from markupsafe import Markup
from quart import Blueprint, Response, current_app

from core.jinja import STATIC_ROOT
from core.palette import PALETTES
from core.routes import actor, current_palette

#: The URL prefix, and a folder name no zone may use (`RESERVED_SLUGS`).
SLUG = "spike"

#: What each page loads: the library's own files, then its adapter.
LIBRARIES = {
    "uplot": {
        "title": "uPlot 1.6.32",
        "licence": "MIT",
        "scripts": ["/vendor/uplot-1.6.32/uPlot.iife.min.js"],
        "styles": ["/vendor/uplot-1.6.32/uPlot.min.css"],
        "adapter": "/js/spike/uplot.js",
    },
    "echarts": {
        "title": "ECharts 6.1.0",
        "licence": "Apache-2.0",
        # `common`: line, bar, pie and scatter with the usual components (zoom,
        # tooltip, legend, mark lines and areas). The full build is 1.1 MB, and
        # a smaller one of our own would need Node to make.
        "scripts": ["/vendor/echarts-6.1.0/echarts.common.min.js"],
        "styles": [],
        "adapter": "/js/spike/echarts.js",
    },
}

#: Two of the NL2 laser's chillers, as the L4 OPCPA screen shows them
#: (`zones/DEV/l4-opcpa`): outlet temperature on the top row, flow on the
#: bottom. Charts follow each other's cursor and zoom, so a row reads across.
#: Alarm limits as the laser panel's simulator declares them
#: (`components/laser_panel/simulate.py`, which also runs PS1225:12 4 °C hot,
#: in MAJOR). In the hall they come from the record, which the trend
#: component will have to read.
_NL2 = "L4-OPCPA-NL2"
_TEMPERATURE = {"units": "°C", "limits": {"high": 25.5, "hihi": 26.5}}
_FLOW = {"units": "l/min", "limits": {"low": 11.0, "lolo": 10.0}}
CHARTS = [
    {
        "id": f"{chiller}-{quantity}",
        "title": f"Chiller PS1225:{chiller} — {title}",
        "traces": [{"pv": f"{_NL2}:PS1225:{chiller}:{suffix}", "label": f"PS1225:{chiller}"}],
        **kind,
    }
    for quantity, title, suffix, kind in (
        ("temp", "outlet temperature", "T_out", _TEMPERATURE),
        ("flow", "flow", "MeasuredFlow", _FLOW),
    )
    for chiller in (11, 12)
]


@lru_cache(maxsize=8)
def _weight(path: str) -> tuple[int, int]:
    """Bytes a browser fetches for a static file: as stored, and gzipped."""
    data = (STATIC_ROOT / path.lstrip("/")).read_bytes()
    return len(data), len(gzip.compress(data, 9))


def build_spike_blueprint() -> Blueprint:
    spike = Blueprint(SLUG, __name__)

    @spike.get(f"/{SLUG}/<library>")
    async def page(library: str) -> Response:
        chosen = LIBRARIES.get(library)
        if chosen is None:
            return Response("", status=404)
        hmi = current_app.hmi
        files = chosen["scripts"] + chosen["styles"]
        raw, gzipped = map(sum, zip(*(_weight(path) for path in files)))
        adapter = (STATIC_ROOT / chosen["adapter"].lstrip("/")).read_text()
        who = actor()
        html = hmi.jinja.get_template("spike_trends.html").render(
            zone=hmi.zone,
            menu=hmi.zone.menu(),
            gui=_Tool(),
            backend_label=hmi.settings.backend_label,
            palette=current_palette(hmi.settings),
            palettes=PALETTES,
            user=who.user if who else None,
            library=library,
            chosen=chosen,
            libraries=[(key, other["title"]) for key, other in LIBRARIES.items()],
            charts=CHARTS,
            config=_script_json({"charts": CHARTS}),
            weight={"raw": raw, "gzip": gzipped},
            adapter_lines=sum(1 for line in adapter.splitlines() if line.strip()),
        )
        return Response(html, content_type="text/html; charset=utf-8")

    return spike


def _script_json(value: object) -> Markup:
    """JSON to put inside a `<script>` as it is: escaped, `"` would reach the
    parser as `&#34;`. No `<` may stand, or a `</script>` would end it."""
    return Markup(json.dumps(value).replace("<", "\\u003c"))


class _Tool:
    """Stands in for a `Gui` where `base.html` asks which screen this is."""

    slug = SLUG
    title = "Chart spike"
