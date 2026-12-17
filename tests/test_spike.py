"""OPHMI-54 chart-library spike: the same trends drawn by uPlot and by ECharts.

Only what the server does is tested here: which page exists where, and what
each one loads. The drawing is compared by looking at it.
"""

from __future__ import annotations

import pytest

from core.auth import COOKIE_NAME
from core.server import create_app
from core.settings import Settings


def build(**over):
    fields = dict(
        zone_code="DEV",
        epics_backend="sim",
        log_level="WARNING",
        dev=True,
        session_secret="test-only-secret",
    )
    return create_app(Settings(**{**fields, **over}))


async def get(app, path: str):
    """A signed-in request: with a cookie the app signs itself, so the same
    request works whether or not the built-in test account exists."""
    cookie, _ = app.hmi.sessions.issue("test", "test")
    client = app.test_client()
    client.set_cookie("localhost", COOKIE_NAME, cookie)
    return await client.get(path)


class TestSpikePages:
    @pytest.mark.parametrize(
        "library, loads, not_loads",
        [
            ("uplot", "/static/vendor/uplot-1.6.32/uPlot.iife.min.js", "echarts"),
            ("echarts", "/static/vendor/echarts-6.1.0/echarts.common.min.js", "uPlot"),
        ],
    )
    async def test_each_library_has_a_page_that_loads_it_and_not_the_other(
        self, library, loads, not_loads
    ):
        app = build()
        async with app.test_app():
            response = await get(app, f"/spike/{library}")
            html = await response.get_data(as_text=True)

        assert response.status_code == 200
        assert loads in html
        assert not_loads not in html.split("<body", 1)[0]

    async def test_both_pages_chart_the_same_pvs(self):
        """A comparison is only fair on the same data."""
        app = build()
        async with app.test_app():
            pages = [
                await (await get(app, f"/spike/{library}")).get_data(as_text=True)
                for library in ("uplot", "echarts")
            ]

        config = [page.split('id="spike-config"', 1)[1].split("</script>", 1)[0] for page in pages]
        assert config[0] == config[1]
        # Two of the NL2 laser's chillers, as the L4 OPCPA screen shows them.
        for pv in (
            "L4-OPCPA-NL2:PS1225:11:T_out",
            "L4-OPCPA-NL2:PS1225:12:T_out",
            "L4-OPCPA-NL2:PS1225:11:MeasuredFlow",
            "L4-OPCPA-NL2:PS1225:12:MeasuredFlow",
        ):
            assert f'"{pv}"' in config[0]

    async def test_every_pv_charted_is_one_history_serves(self):
        """`/api/history` refuses a PV no screen of the zone shows."""
        app = build()
        async with app.test_app():
            from core.spike import CHARTS

            for chart in CHARTS:
                for trace in chart["traces"]:
                    response = await get(app, f"/api/history?pv={trace['pv']}&count=10")
                    assert response.status_code == 200, trace["pv"]

    async def test_a_library_that_is_not_in_the_spike_is_not_found(self):
        app = build()
        async with app.test_app():
            response = await get(app, "/spike/flot")

        assert response.status_code == 404

    async def test_a_station_does_not_serve_them(self):
        """A spike is for developers: never registered without DEV=1."""
        app = build(dev=False)
        async with app.test_app():
            response = await get(app, "/spike/uplot")

        assert response.status_code == 404
