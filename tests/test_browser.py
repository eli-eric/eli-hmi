"""The Data Browser (OPHMI-59): a page of its own where PVs are added by their
exact name, each drawn as a trend of its history and live samples.

The page is a shell: a form to add a PV, the ranges, and the script that draws
a chart per PV from `/api/history` and `/api/trend/stream` (tested in
`tests/test_history.py` and `tests/test_trends.py`). Offered only on a zone
with an archiver, as the trend dialog is: without one there is no history.
"""

from __future__ import annotations

import re

import pytest

from core.server import create_app
from core.settings import Settings


def build_app():
    return create_app(
        Settings(
            zone_code="DEV",
            epics_backend="sim",
            log_level="WARNING",
            dev=True,
            session_secret="test-only-secret",
        )
    )


@pytest.fixture
async def app():
    app = build_app()
    async with app.test_app():
        yield app


@pytest.fixture
async def client(app):
    client = app.test_client()
    await client.post("/login", form={"username": "test", "password": "test"})
    return client


async def page(client, path: str) -> str:
    response = await client.get(path)
    assert response.status_code == 200
    return await response.get_data(as_text=True)


class TestThePage:
    async def test_it_asks_for_a_pv_by_name_and_draws_with_the_trend_script(self, client):
        html = await page(client, "/browser")

        assert "data-browser" in html
        assert 'name="pv"' in html
        assert "data-trend-range" in html
        assert "/static/vendor/uplot-1.6.32/uPlot.iife.min.js" in html
        assert "/static/js/trend.js" in html

    @pytest.mark.parametrize("path", ["/chillers", "/monitor", "/browser"])
    async def test_every_page_links_to_it(self, client, path):
        """Beside Monitor in the header: a tool, not a screen of the zone."""
        assert 'href="/browser"' in await page(client, path)

    async def test_nobody_signed_out_sees_it(self, app):
        response = await app.test_client().get("/browser")

        assert response.status_code in (302, 303, 307)
        assert "/login" in response.headers["location"]


def shown(html: str) -> list[str]:
    """The PVs the page has a chart for, top to bottom."""
    return re.findall(r'data-browser-shown="([^"]*)"', html)


def chosen(html: str) -> list[str]:
    """The range buttons that are pressed, by their label."""
    return re.findall(r'<button[^>]*data-trend-range="[^"]*"[^>]*aria-pressed="true"[^>]*>([^<]*)<', html)


def message(html: str) -> str:
    """What the page says above its charts."""
    [said] = re.findall(r"<p[^>]*data-browser-message[^>]*>([^<]*)</p>", html)
    return said


class TestALink:
    """The plot is in the page's URL (`?pv=A&pv=B&range=24h`), so a reload or
    a link pasted into the logbook opens the same one."""

    PRESSURE = "L4-CHW:SupplyPressure"
    TEMPERATURE = "L4-CHW-PS1225:12:T_out"

    async def test_its_pvs_are_drawn_in_its_order(self, client):
        html = await page(client, f"/browser?pv={self.TEMPERATURE}&pv={self.PRESSURE}")

        assert shown(html) == [self.TEMPERATURE, self.PRESSURE]

    @pytest.mark.parametrize(
        "query, pressed",
        [("?range=10m", "10 min"), ("?range=24h", "24 h"), ("?range=7d", "7 d"), ("", "1 h")],
    )
    async def test_its_range_is_the_one_chosen(self, client, query, pressed):
        """Named as the buttons are, so a link reads as what it shows. Without
        one it is an hour, as the trend dialog opens."""
        html = await page(client, f"/browser{query}")

        assert chosen(html) == [pressed]

    async def test_a_pv_named_twice_is_drawn_once(self, client):
        html = await page(client, f"/browser?pv={self.PRESSURE}&pv={self.PRESSURE}")

        assert shown(html) == [self.PRESSURE]

    @pytest.mark.parametrize(
        "query, drawn, says",
        [
            (f"?pv=TWO%20WORDS&pv={PRESSURE}", [PRESSURE], "is not a PV name"),
            ("?" + "&".join(f"pv=X:{n}" for n in range(11)), [f"X:{n}" for n in range(10)], "at most 10"),
            ("?range=5h", [], "is not a range"),
        ],
    )
    async def test_what_it_cannot_show_is_left_out_and_said(self, client, query, drawn, says):
        """Typed or edited by hand, a link can ask for what no plot holds:
        the rest of it still opens, and the page says what was left out."""
        html = await page(client, f"/browser{query}")

        assert shown(html) == drawn
        assert says in message(html)
        assert len(chosen(html)) == 1


class TestWithoutAnArchiver:
    @pytest.fixture
    async def app(self, monkeypatch):
        monkeypatch.setattr("core.server.build_archiver", lambda *_args: None)
        app = build_app()
        async with app.test_app():
            yield app

    async def test_there_is_none(self, client):
        assert (await client.get("/browser")).status_code == 404

    async def test_nothing_links_to_it(self, client):
        assert 'href="/browser"' not in await page(client, "/chillers")
