"""A PV's trend, opened by double-clicking its number on a screen (OPHMI-56).

A number that has a history names its PV on the cell. The screen carries one
dialog and its script, which draw that PV's archived samples and keep them
going live. Only a zone with an archiver offers it: without one there is no
history to show.
"""

from __future__ import annotations

import json
import time
from html.parser import HTMLParser

import httpx
import pytest

from core.components import PvReader
from core.epics import PvId, PvSample
from core.jinja import create_environment
from core.page import Page
from core.server import create_app
from core.settings import Settings
from core.zones import load_zone
from tests.test_app import read_events, running


class _Attributes(HTMLParser):
    """Every element's attributes, by id."""

    def __init__(self) -> None:
        super().__init__()
        self.by_id: dict[str, dict[str, str | None]] = {}

    def handle_starttag(self, tag, attrs):
        found = dict(attrs)
        if found.get("id"):
            self.by_id[found["id"]] = found


def attributes(html: str, element_id: str) -> dict[str, str | None]:
    parser = _Attributes()
    parser.feed(html)
    return parser.by_id[element_id]


def nothing_yet() -> PvReader:
    return PvReader({}, True)


@pytest.fixture(scope="module")
def zone():
    return load_zone("DEV")


@pytest.fixture(scope="module")
def chillers(zone):
    """The DEV chillers screen on a zone with history."""
    return Page(zone, zone.gui("chillers"), create_environment(), trends=True)


class TestWhichCellsOpenATrend:
    def test_a_number_names_its_pv(self, chillers):
        html = chillers.render(nothing_yet(), backend_label="sim")
        assert attributes(html, "value1-value")["data-trend"] == "L4-CHW:SupplyPressure"

    def test_a_state_does_not(self, chillers):
        html = chillers.render(nothing_yet(), backend_label="sim")
        assert "data-trend" not in attributes(html, "value3-value")

    def test_a_table_cell_names_its_pv(self, chillers):
        html = chillers.render(nothing_yet(), backend_label="sim")
        assert attributes(html, "grid1-1-temp")["data-trend"] == "L4-CHW-PS1225:12:T_out"

    def test_a_laser_s_chiller_names_its_pv(self, zone):
        """The first screen this is for: the L4 OPCPA lasers' chillers."""
        page = Page(zone, zone.gui("l4-opcpa"), create_environment(), trends=True)
        html = page.render(nothing_yet(), backend_label="sim")
        assert (
            attributes(html, "NL2-chiller-0-temp")["data-trend"]
            == "L4-OPCPA-NL2:PS1225:11:T_out"
        )

    def test_a_patch_names_it_as_the_first_paint_did(self, chillers):
        """A cell pushed over SSE replaces the one on the page, so it has to
        say the same, whatever the reading."""
        pv = PvId("L4-CHW:SupplyPressure")
        read = PvReader({pv: PvSample(name=pv.name, ok=True, value=4.1, timestamp=1.0)}, True)
        page = chillers.render(read, backend_label="sim")
        patch = chillers.render_patch(read, [pv])
        assert 'data-trend="L4-CHW:SupplyPressure"' in patch
        assert patch in page

    def test_without_an_archiver_nothing_does(self, zone):
        page = Page(zone, zone.gui("chillers"), create_environment())
        assert "data-trend" not in page.render(nothing_yet(), backend_label="sim")


class TestTheDialog:
    """One dialog per screen, filled in by `trend.js` with whichever number
    was double-clicked, and the two scripts that draw it."""

    def test_a_screen_with_numbers_has_it(self, chillers):
        html = chillers.render(nothing_yet(), backend_label="sim")
        assert "data-trend-dialog" in html
        assert "/static/vendor/uplot-1.6.32/uPlot.iife.min.js" in html
        assert "/static/js/trend.js" in html

    def test_a_screen_without_any_has_none_of_it(self, zone):
        page = Page(zone, zone.gui("cameras"), create_environment(), trends=True)
        html = page.render(nothing_yet(), backend_label="sim")
        assert "data-trend-dialog" not in html
        assert "uPlot" not in html
        assert "trend.js" not in html

    def test_without_an_archiver_no_screen_has_it(self, zone):
        page = Page(zone, zone.gui("chillers"), create_environment())
        html = page.render(nothing_yet(), backend_label="sim")
        assert "data-trend-dialog" not in html
        assert "trend.js" not in html


def samples_in(events: list[str]) -> list[dict]:
    """The samples among a stream's events, leaving out its keep-alives."""
    found = []
    for event in events:
        data = [line[len("data:"):].strip() for line in event.splitlines() if line.startswith("data:")]
        if data:
            found.append(json.loads("".join(data)))
    return found


@pytest.fixture(scope="module")
def server():
    """A real server: the feed is a streaming response, which an in-process
    client would buffer."""
    with running() as url:
        yield url


@pytest.fixture
async def client(server):
    async with httpx.AsyncClient(base_url=server, timeout=15) as client:
        await client.post("/login", data={"username": "test", "password": "test"})
        yield client


class TestTheLiveFeed:
    """`GET /api/trend/stream?pv=`: a PV's samples as the screen receives them, from
    the monitor the screen already holds. The live end of its trend."""

    PRESSURE = "L4-CHW:SupplyPressure"  # drifts between 3.0 and 5.0 bar

    async def test_it_opens_with_the_pv_s_latest_sample(self, client):
        events = await read_events(client, f"/api/trend/stream?pv={self.PRESSURE}", count=1)

        [sample] = samples_in(events)
        assert 3.0 <= sample["value"] <= 5.0
        assert sample["time"] > time.time() - 60
        assert sample["severity"] in (0, 1, 2, 3)

    async def test_it_sends_each_new_sample_as_it_arrives(self, client):
        events = await read_events(client, f"/api/trend/stream?pv={self.PRESSURE}", count=8)

        times = [sample["time"] for sample in samples_in(events)]
        assert len(times) >= 3, "the simulator moves it every 0.2 s"
        assert times == sorted(times)

    async def test_a_pv_no_screen_shows_is_refused(self, client):
        response = await client.get("/api/trend/stream", params={"pv": "SOMEONE:ELSES:PV"})
        assert response.status_code == 403

    async def test_a_state_has_no_trend(self, client):
        response = await client.get("/api/trend/stream", params={"pv": "L4-CHW:Mode"})
        assert response.status_code == 403

    async def test_nobody_signed_out_gets_any(self, server):
        """Behind the same gate as every screen (`core.login`)."""
        async with httpx.AsyncClient(base_url=server, timeout=15) as anonymous:
            response = await anonymous.get(
                "/api/trend/stream", params={"pv": self.PRESSURE}, headers={"Accept": "text/event-stream"}
            )
        assert response.status_code == 401


class TestTheApp:
    async def test_on_the_simulator_its_screens_offer_trends(self):
        """The simulator has an archiver (`SimArchiver`), so `make run` has
        trends."""
        app = create_app(
            Settings(
                zone_code="DEV",
                epics_backend="sim",
                log_level="WARNING",
                dev=True,
                session_secret="test-only-secret",
            )
        )
        async with app.test_app():
            client = app.test_client()
            await client.post("/login", form={"username": "test", "password": "test"})
            html = await (await client.get("/chillers")).get_data(as_text=True)
        assert 'data-trend="L4-CHW:SupplyPressure"' in html
