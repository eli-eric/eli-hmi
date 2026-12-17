"""`GET /api/history`: a PV's archived samples, for a chart in the browser.

In-process against the simulator, whose archiver (`core.archiver.sim`) has
history for every PV the DEV zone's screens read. The answer is a JSON object
of columns, one entry per sample, which is the shape a chart library takes.
"""

from __future__ import annotations

import json
import time

import httpx
import pytest

from core.archiver import CpvaArchiver
from core.server import create_app
from core.settings import Settings

#: Drifts between 22.0 and 24.5 degC on DEV's chiller screen.
CHILLER_TEMP = "L4-CHW-PS1225:11:T_out"


@pytest.fixture
async def app():
    app = create_app(
        Settings(
            zone_code="DEV",
            epics_backend="sim",
            sim_tick_seconds=1.0,
            log_level="WARNING",
            dev=True,
            session_secret="test-only-secret",
        )
    )
    # Served for the length of the test (start-up and shutdown run), and
    # handed back as itself, so a test can reach `app.hmi`.
    async with app.test_app():
        yield app


@pytest.fixture
async def client(app):
    client = app.test_client()
    await client.post("/login", form={"username": "test", "password": "test"})
    return client


async def history(client, **query):
    return await client.get("/api/history", query_string=query)


class TestHistory:
    async def test_a_pv_s_history_comes_as_columns_a_chart_can_take(self, client):
        now = time.time()

        response = await history(client, pv=CHILLER_TEMP, start=now - 3600, end=now, count=100)

        assert response.status_code == 200
        body = await response.get_json()
        assert body["pv"] == CHILLER_TEMP
        times, values = body["time"], body["value"]
        assert 50 <= len(times) == len(values) <= 100
        assert all(now - 3600 <= t <= now for t in times)
        assert all(22.0 <= v <= 24.5 for v in values)

    async def test_a_decimated_sample_carries_its_spread_and_every_sample_its_alarm(self, client):
        """So a chart can draw a band from minimum to maximum, and colour a
        stretch in alarm the way the screen colours the reading."""
        now = time.time()

        body = await (await history(client, pv=CHILLER_TEMP, start=now - 86400, end=now, count=50)).get_json()

        assert len(body["minimum"]) == len(body["maximum"]) == len(body["time"])
        assert all(lo <= v <= hi for lo, v, hi in zip(body["minimum"], body["value"], body["maximum"]))
        assert len(body["severity"]) == len(body["status"]) == len(body["time"])
        assert set(body["severity"]) <= {0, 1, 2, 3}

    async def test_a_raw_sample_has_no_spread(self, client):
        now = time.time()

        body = await (await history(client, pv=CHILLER_TEMP, start=now - 60, end=now, count=1000)).get_json()

        assert body["time"]
        assert set(body["minimum"]) == set(body["maximum"]) == {None}


    async def test_without_a_range_it_is_the_last_hour_in_at_most_a_thousand_points(self, client):
        """What a trend asks for first; enough points for a wide chart, few
        enough that a year's range cannot fetch every raw sample."""
        now = time.time()

        body = await (await history(client, pv=CHILLER_TEMP)).get_json()

        assert 0 < len(body["time"]) <= 1000
        assert all(now - 3600 - 1 <= t <= now + 1 for t in body["time"])

    @pytest.mark.parametrize(
        "query, named",
        [
            ({"start": "yesterday"}, "start"),
            ({"end": "now"}, "end"),
            ({"start": 100, "end": 50}, "start"),
            ({"count": "lots"}, "count"),
            ({"count": 0}, "count"),
            ({"count": 100_001}, "count"),
        ],
    )
    async def test_a_question_that_makes_no_sense_is_refused_and_says_which_part(
        self, client, query, named
    ):
        response = await history(client, pv=CHILLER_TEMP, **query)

        assert response.status_code == 400
        assert named in (await response.get_json())["error"]


class TestAnyPv:
    async def test_a_pv_no_screen_shows_is_asked_of_the_archiver(self, app, client):
        """The Data Browser adds a PV by its exact name (OPHMI-59), so a
        signed-in user gets the history of any PV the archiver has, not only
        of what the screens show."""
        asked = []

        def archiver(request):
            asked.append(request.url.path)
            return httpx.Response(200, json=[{
                "time": 1_000_000_000_000_000_000,
                "severity": {"level": "OK", "hasValue": True},
                "status": "NO_ALARM",
                "quality": "Original",
                "type": "double",
                "value": [1.5],
            }])

        TestRefusals.archiver_answering(app, archiver)

        response = await history(client, pv="L4-SOMEWHERE:Else", start=0, end=2e9, count=10)

        assert response.status_code == 200
        assert (await response.get_json())["value"] == [1.5]
        assert any("L4-SOMEWHERE:Else" in path for path in asked)

    @pytest.mark.parametrize("name", ["", "L4-CHW: SupplyPressure", "L4\nCHW", "X" * 257])
    async def test_a_name_that_cannot_be_a_pv_is_refused(self, client, name):
        """Typed by hand, so checked before anything is asked of the archiver:
        no PV name is empty, holds a space or a control character, or runs
        longer than 256 characters."""
        response = await history(client, pv=name, start=0, end=1, count=10)

        assert response.status_code == 400
        assert "PV name" in (await response.get_json())["error"]


class TestRefusals:

    async def test_nobody_signed_out_gets_any(self, app):
        """Behind the same gate as every screen (`core.login`)."""
        response = await app.test_client().get(
            "/api/history",
            query_string={"pv": CHILLER_TEMP},
            headers={"Accept": "application/json"},
        )

        assert response.status_code == 401

    @staticmethod
    def archiver_answering(app, handler):
        """The zone's real archiver, faked at its HTTP boundary."""
        app.hmi.archiver = CpvaArchiver(
            "http://archiver.test:9812/archive-access/api/1.0",
            transport=httpx.MockTransport(handler),
        )

    async def test_a_pv_nobody_archives_says_so(self, app, client):
        self.archiver_answering(app, lambda request: httpx.Response(404))

        response = await history(client, pv=CHILLER_TEMP, start=0, end=1, count=10)

        assert response.status_code == 404
        assert "not archived" in (await response.get_json())["error"]

    async def test_an_archiver_that_is_down_says_so(self, app, client):
        def refuse(request):
            raise httpx.ConnectError("connection refused", request=request)

        self.archiver_answering(app, refuse)

        response = await history(client, pv=CHILLER_TEMP, start=0, end=1, count=10)

        assert response.status_code == 502
        assert "archiver.test:9812" in (await response.get_json())["error"]

    async def test_a_zone_with_no_archiver_says_so(self, app, client):
        app.hmi.archiver = None

        response = await history(client, pv=CHILLER_TEMP, start=0, end=1, count=10)

        assert response.status_code == 503
        assert "no archiver" in (await response.get_json())["error"]


class TestWhatJsonCannotCarry:
    async def test_nan_and_the_infinities_arrive_as_gaps(self, app, client):
        """Python writes them as `NaN` and `Infinity`, which a browser's
        `JSON.parse` refuses, losing the whole answer. A chart draws a null
        as a gap, which is what a reading that is not a number is."""

        def archiver(request):
            sample = {
                "time": 1_000_000_000_000_000_000,
                "severity": {"level": "OK", "hasValue": True},
                "status": "NO_ALARM",
                "quality": "Original",
                "type": "double",
            }
            samples = [{**sample, "value": [value]} for value in ("NaN", "Infinity", 1.5)]
            return httpx.Response(200, json=samples)

        TestRefusals.archiver_answering(app, archiver)

        response = await history(client, pv=CHILLER_TEMP, start=0, end=2e9, count=10)

        def strict(constant):
            raise AssertionError(f"{constant} is not JSON")

        body = json.loads(await response.get_data(as_text=True), parse_constant=strict)
        assert body["value"] == [None, None, 1.5]
