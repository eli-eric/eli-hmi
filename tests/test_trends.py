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
from types import SimpleNamespace

import httpx
import pytest

from core.browser import DEFAULT_RANGE, RANGES
from core.components import PvReader
from core.epics import PvId, PvSample
from core.epics.types import AlarmLimits
from core.jinja import create_environment
from core.page import Page
from core.server import create_app
from core.settings import Settings
from core.zones import load_zone
from tests.test_app import read_events, running


class _Attributes(HTMLParser):
    """Every element's attributes, in the page's order."""

    def __init__(self) -> None:
        super().__init__()
        self.elements: list[dict[str, str | None]] = []

    def handle_starttag(self, tag, attrs):
        self.elements.append(dict(attrs))


def _elements(html: str) -> list[dict[str, str | None]]:
    parser = _Attributes()
    parser.feed(html)
    return parser.elements


def attributes(html: str, element_id: str) -> dict[str, str | None]:
    [found] = [element for element in _elements(html) if element.get("id") == element_id]
    return found


def having(html: str, attribute: str) -> list[dict[str, str | None]]:
    """The attributes of every element that has this one, in the page's order."""
    return [element for element in _elements(html) if attribute in element]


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

    def test_it_opens_its_pv_in_the_data_browser(self, chillers):
        """In a tab of its own, so the screen keeps its place and its write
        control. `trend.js` puts the PV and the range in the link."""
        html = chillers.render(nothing_yet(), backend_label="sim")
        [link] = having(html, "data-trend-browser")
        assert link["href"] == "/browser"
        assert link["target"] == "_blank"
        assert "Open in Data Browser" in html

    def test_its_ranges_are_the_data_browser_s(self, chillers):
        """Each named as a link names it, so the dialog's range is the one the
        Data Browser opens with."""
        html = chillers.render(nothing_yet(), backend_label="sim")
        buttons = having(html, "data-trend-range")
        assert [(b["data-browser-range"], int(b["data-trend-range"])) for b in buttons] == [
            (r.name, r.seconds) for r in RANGES
        ]
        pressed = [b["data-browser-range"] for b in buttons if b.get("aria-pressed") == "true"]
        assert pressed == [DEFAULT_RANGE]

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


def events_named(events: list[str], name: str) -> list[dict]:
    """The data of a stream's events of one kind, leaving out its keep-alives."""
    found = []
    for event in events:
        lines = event.splitlines()
        if f"event: {name}" not in lines:
            continue
        data = [line[len("data:"):].strip() for line in lines if line.startswith("data:")]
        found.append(json.loads("".join(data)))
    return found


def samples_in(events: list[str]) -> list[dict]:
    return events_named(events, "sample")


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
    SETPOINT = "L4-CHW:TempSetpoint"  # alarms on nothing

    async def test_it_opens_with_the_pv_s_latest_sample(self, client):
        events = await read_events(client, f"/api/trend/stream?pv={self.PRESSURE}", count=2)

        [sample] = samples_in(events)
        assert 3.0 <= sample["value"] <= 5.0
        assert sample["time"] > time.time() - 60
        assert sample["severity"] in (0, 1, 2, 3)

    async def test_it_opens_with_what_the_record_says_about_itself(self, client):
        """Its units and precision, for a chart that has no screen cell to read
        them from (the Data Browser's), and where it alarms, for the limit
        lines. On the simulator that is what the screen declared."""
        events = await read_events(client, f"/api/trend/stream?pv={self.PRESSURE}", count=2)

        assert events_named(events, "record") == [
            {
                "pv": self.PRESSURE,
                "units": "bar",
                "precision": 2,
                "hihi": None,
                "high": None,
                "low": 3.2,
                "lolo": 3.0,
            }
        ]

    async def test_a_record_that_alarms_on_nothing_has_no_limits(self, client):
        events = await read_events(client, f"/api/trend/stream?pv={self.SETPOINT}", count=2)

        [record] = events_named(events, "record")
        assert [record[limit] for limit in ("hihi", "high", "low", "lolo")] == [None] * 4

    async def test_it_sends_each_new_sample_as_it_arrives(self, client):
        events = await read_events(client, f"/api/trend/stream?pv={self.PRESSURE}", count=8)

        times = [sample["time"] for sample in samples_in(events)]
        assert len(times) >= 3, "the simulator moves it every 0.2 s"
        assert times == sorted(times)

    async def test_a_pv_no_screen_shows_is_followed(self, client):
        """The Data Browser adds a PV by its exact name (OPHMI-59). One the
        control system doesn't have arrives as it is: no limits, and samples
        with no value, which the chart draws as a gap."""
        events = await read_events(client, "/api/trend/stream?pv=SOMEONE:ELSES:PV", count=2)

        assert events_named(events, "record") == [
            {
                "pv": "SOMEONE:ELSES:PV",
                "units": None,
                "precision": None,
                "hihi": None,
                "high": None,
                "low": None,
                "lolo": None,
            }
        ]
        [sample] = samples_in(events)
        assert sample["value"] is None

    async def test_one_stream_carries_several_pvs_each_event_naming_its_own(self, client):
        """The Data Browser follows all its PVs on one connection: over
        HTTP/1.1 a browser has six per host, across all its tabs. What each
        record says about itself comes first, then the samples."""
        events = await read_events(
            client, f"/api/trend/stream?pv={self.PRESSURE}&pv={self.SETPOINT}", count=4
        )

        assert [record["pv"] for record in events_named(events, "record")] == [
            self.PRESSURE,
            self.SETPOINT,
        ]
        assert {sample["pv"] for sample in samples_in(events)} == {self.PRESSURE, self.SETPOINT}

    @pytest.mark.parametrize(
        "query, says",
        [
            ("", "at least one PV"),
            ("?pv=", "not a PV name"),
            ("?pv=TWO%20WORDS", "not a PV name"),
            ("?" + "&".join(f"pv=X:{n}" for n in range(11)), "at most 10"),
        ],
    )
    async def test_a_question_it_cannot_follow_is_refused(self, client, query, says):
        """Each PV is a monitor held open for as long as the page is, so a
        stream follows at most ten."""
        response = await client.get(f"/api/trend/stream{query}")

        assert response.status_code == 400
        assert says in response.json()["error"]

    async def test_nobody_signed_out_gets_any(self, server):
        """Behind the same gate as every screen (`core.login`)."""
        async with httpx.AsyncClient(base_url=server, timeout=15) as anonymous:
            response = await anonymous.get(
                "/api/trend/stream", params={"pv": self.PRESSURE}, headers={"Accept": "text/event-stream"}
            )
        assert response.status_code == 401


class TestTheLimitsOnAStation:
    """On EPICS the limits are the record's own alarm fields, read once with
    its control fields (`FORMAT_CTRL`). A limit the record does not alarm on
    comes as NaN, and draws no line."""

    async def test_they_are_the_record_s_alarm_fields(self):
        from core.epics.aioca_backend import _describe

        class Aioca:
            FORMAT_CTRL = "ctrl"

            async def caget(self, name, **_kwargs):
                return SimpleNamespace(
                    upper_alarm_limit=26.5,
                    upper_warning_limit=25.5,
                    lower_warning_limit=float("nan"),
                    lower_alarm_limit=float("nan"),
                    units="degC",
                    precision=2,
                )

        described = await _describe(Aioca(), PvId("L4-CHW-PS1225:11:T_out"), timeout=1.0)

        assert described.alarm == AlarmLimits(hihi=26.5, high=25.5, low=None, lolo=None)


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
