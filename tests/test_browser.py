"""The Data Browser (OPHMI-59): a page of its own where PVs are added by their
exact name, each drawn as a trend of its history and live samples.

The page is a shell: a form to add a PV, the ranges, and the script that draws
a chart per PV from `/api/history` and `/api/trend/stream` (tested in
`tests/test_history.py` and `tests/test_trends.py`). Offered only on a zone
with an archiver, as the trend dialog is: without one there is no history.
"""

from __future__ import annotations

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
