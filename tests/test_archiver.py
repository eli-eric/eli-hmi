"""Archived samples: what the HMI reads back from a zone's archiver.

The archiver is the Cassandra PV Archiver's JSON archive-access protocol 1.0
(port 9812, `/archive-access/api/1.0`), which its successor keeps byte for byte.
It is a system of its own, so it is faked here at the HTTP boundary with what
the protocol sends — never by reaching into the client.
"""

from __future__ import annotations

import dataclasses
import errno
import json
import math
import os
import socket
import time
from urllib.parse import parse_qs, unquote_plus, urlsplit

import httpx
import pytest

from core.archiver import ArchiverUnavailable, CpvaArchiver, NotArchived
from core.server import build_archiver, create_app
from core.settings import Settings, SettingsError
from core.zones import load_zone

URL = "http://archiver.test:9812/archive-access/api/1.0"
SAMPLES_PATH = "/archive-access/api/1.0/archive/1/samples/"
ARCHIVES_PATH = "/archive-access/api/1.0/archive/"

#: 2026-12-17 10:00:00 UTC, in seconds and as the archiver writes it.
T0 = 1797501600
NS = 1_000_000_000


def raw(time_ns: int, value, *, level="OK", status="NO_ALARM", type_="double") -> dict:
    """One sample as the protocol sends it, undecimated."""
    return {
        "time": time_ns,
        "severity": {"level": level, "hasValue": True},
        "status": status,
        "quality": "Original",
        "metaData": {
            "type": "numeric",
            "precision": 2,
            "units": "degC",
            "displayLow": 0.0,
            "displayHigh": 100.0,
            "warnLow": 0.0,
            "warnHigh": 0.0,
            "alarmLow": 0.0,
            "alarmHigh": 0.0,
        },
        "type": type_,
        "value": [value],
    }


class FakeArchiver:
    """An archive-access server holding fixed samples per channel, recording
    what it was asked."""

    def __init__(self, channels: dict[str, list[dict]]):
        self.channels = channels
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.raw_path.decode().split("?")[0]
        if path == ARCHIVES_PATH:
            # The protocol serves a single archive, key 1.
            archives = [{"key": 1, "name": "Cassandra", "description": "Cassandra PV Archive"}]
            return httpx.Response(200, content=json.dumps(archives))
        assert path.startswith(SAMPLES_PATH), path
        # The server decodes the path with java.net.URLDecoder, which is form
        # decoding: a literal `+` is a space (Data Archiver manual, §38.1).
        channel = unquote_plus(path[len(SAMPLES_PATH):])
        if channel not in self.channels:
            return httpx.Response(404)
        return httpx.Response(200, content=json.dumps(self.channels[channel]))

    def archiver(self) -> CpvaArchiver:
        return CpvaArchiver(URL, transport=httpx.MockTransport(self))

    def query(self, index: int = -1) -> dict[str, list[str]]:
        return parse_qs(urlsplit(str(self.requests[index].url)).query)


class TestSamples:
    async def test_a_pv_s_samples_for_a_time_range_come_back_timestamped_in_seconds(self):
        fake = FakeArchiver(
            {"L4-OPCPA:Temp": [raw(T0 * NS, 21.5), raw((T0 + 60) * NS + 250_000_000, 21.75)]}
        )

        samples = await fake.archiver().samples("L4-OPCPA:Temp", T0, T0 + 120)

        assert [(s.time, s.value) for s in samples] == [(T0, 21.5), (T0 + 60.25, 21.75)]
        assert fake.query() == {"start": [str(T0 * NS)], "end": [str((T0 + 120) * NS)]}

    async def test_a_channel_name_with_a_plus_in_it_is_found(self):
        fake = FakeArchiver({"TEST:NAME+PLUS": [raw(T0 * NS, 1.0)]})

        samples = await fake.archiver().samples("TEST:NAME+PLUS", T0, T0 + 1)

        assert [s.value for s in samples] == [1.0]

    async def test_asking_for_a_count_gets_decimated_samples_with_their_spread(self):
        """A chart asks for about as many points as it has pixels; the archiver
        then picks the decimation level closest to that, and each decimated
        sample is the mean of its period with the minimum and maximum."""
        decimated = raw(T0 * NS, 21.6, type_="minMaxDouble")
        decimated.update(quality="Interpolated", minimum=21.2, maximum=22.0)
        fake = FakeArchiver({"L4-OPCPA:Temp": [decimated]})

        [sample] = await fake.archiver().samples("L4-OPCPA:Temp", T0, T0 + 86400, count=500)

        assert fake.query()["count"] == ["500"]
        assert (sample.value, sample.minimum, sample.maximum) == (21.6, 21.2, 22.0)
        assert sample.decimated

    async def test_a_sample_in_alarm_carries_its_severity_and_status(self):
        """As the live reading does (`PvSample`): 0 none, 1 minor, 2 major,
        3 invalid — so the same tone rule can colour a trend."""
        fake = FakeArchiver({"L4-OPCPA:Temp": [raw(T0 * NS, 31.0, level="MAJOR", status="HIHI")]})

        [sample] = await fake.archiver().samples("L4-OPCPA:Temp", T0, T0 + 1)

        assert (sample.severity, sample.status) == (2, "HIHI")

    async def test_a_sample_without_a_value_is_a_gap_not_a_reading(self):
        """The archiver records the channel going away. A trend must break
        there rather than draw a line through the time nobody could see."""
        gone = raw((T0 + 5) * NS, 0.0, level="INVALID", status="DISCONNECTED")
        gone["severity"]["hasValue"] = False
        fake = FakeArchiver({"L4-OPCPA:Temp": [raw(T0 * NS, 21.5), gone]})

        samples = await fake.archiver().samples("L4-OPCPA:Temp", T0, T0 + 10)

        assert [(s.value, s.severity) for s in samples] == [(21.5, 0), (None, 3)]
        assert samples[1].status == "DISCONNECTED"

    async def test_a_value_the_json_cannot_hold_arrives_as_a_float(self):
        """The protocol writes NaN and the infinities as strings."""
        fake = FakeArchiver({"X:NAN": [raw(T0 * NS, "NaN"), raw((T0 + 1) * NS, "-Infinity")]})

        samples = await fake.archiver().samples("X:NAN", T0, T0 + 2)

        assert math.isnan(samples[0].value)
        assert samples[1].value == -math.inf


class TestFailures:
    """A chart that shows nothing must say why: a quiet hour, a PV nobody
    archives and an archiver that is down are three different answers."""

    async def test_a_range_with_nothing_in_it_is_empty_not_an_error(self):
        fake = FakeArchiver({"L4-OPCPA:Temp": []})

        assert await fake.archiver().samples("L4-OPCPA:Temp", T0, T0 + 1) == []

    async def test_a_pv_the_archiver_does_not_know_is_not_archived(self):
        fake = FakeArchiver({})

        with pytest.raises(NotArchived, match="L4-OPCPA:Nope"):
            await fake.archiver().samples("L4-OPCPA:Nope", T0, T0 + 1)

    async def test_an_archiver_that_does_not_answer_is_unavailable(self):
        def refuse(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("connection refused", request=request)

        archiver = CpvaArchiver(URL, transport=httpx.MockTransport(refuse))

        with pytest.raises(ArchiverUnavailable, match="archiver.test:9812"):
            await archiver.samples("L4-OPCPA:Temp", T0, T0 + 1)

    async def test_an_archiver_that_answers_with_an_error_is_unavailable(self):
        archiver = CpvaArchiver(
            URL, transport=httpx.MockTransport(lambda request: httpx.Response(503))
        )

        with pytest.raises(ArchiverUnavailable, match="503"):
            await archiver.samples("L4-OPCPA:Temp", T0, T0 + 1)


@pytest.fixture
def no_proxy_in_the_environment(monkeypatch):
    """What a station's environment says about web proxies is not this
    machine's to decide: every test here starts with none."""
    for name in ("http_proxy", "https_proxy", "all_proxy", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.upper(), raising=False)


@pytest.fixture
def refusing_port() -> int:
    """A port on this machine nothing listens on: a connection is refused."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture
def silent_port():
    """A port that takes a connection and never answers it."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        yield sock.getsockname()[1]


@pytest.mark.usefixtures("no_proxy_in_the_environment")
class TestWhyItDidNotAnswer:
    """On a real connection, not a fake one: the reason is in what the
    operating system said, which httpx wraps as "All connection attempts
    failed". A station's log has to carry the reason itself, or nobody can
    tell a firewall from a proxy from an archiver that is down (OPHMI-58)."""

    async def test_a_refused_connection_says_so_and_where(self, refusing_port):
        archiver = CpvaArchiver(f"http://127.0.0.1:{refusing_port}/archive-access/api/1.0")

        with pytest.raises(ArchiverUnavailable) as raised:
            await archiver.samples("L4-OPCPA:Temp", T0, T0 + 1)

        said = str(raised.value)
        assert f"{os.strerror(errno.ECONNREFUSED)} (127.0.0.1:{refusing_port})" in said
        assert "All connection attempts failed" not in said

    async def test_one_that_takes_the_question_and_never_answers_says_how_long_it_waited(
        self, silent_port
    ):
        archiver = CpvaArchiver(
            f"http://127.0.0.1:{silent_port}/archive-access/api/1.0", timeout=0.2
        )

        with pytest.raises(ArchiverUnavailable, match=r"did not answer: no answer within 0\.2 s$"):
            await archiver.samples("L4-OPCPA:Temp", T0, T0 + 1)

    async def test_through_a_proxy_the_environment_names_it_says_so(
        self, monkeypatch, refusing_port
    ):
        """`docker run` copies the Docker client's proxy settings into every
        container, where the host's own `curl` never sees them. A proxy's
        address may carry a password, which is never repeated."""
        proxy = f"http://someone:secret@127.0.0.1:{refusing_port}"
        monkeypatch.setenv("http_proxy", proxy)
        monkeypatch.setenv("HTTP_PROXY", proxy)
        archiver = CpvaArchiver(URL)

        with pytest.raises(ArchiverUnavailable) as raised:
            await archiver.samples("L4-OPCPA:Temp", T0, T0 + 1)

        said = str(raised.value)
        assert said.endswith(
            f"{os.strerror(errno.ECONNREFUSED)} (127.0.0.1:{refusing_port}), "
            f"through the proxy http://127.0.0.1:{refusing_port} set in the environment"
        )
        assert "secret" not in said

    async def test_a_name_that_does_not_resolve_says_so(self, monkeypatch):
        """An archiver named by its host name, as a zone may name it. The
        lookup fails as the operating system's resolver fails it."""

        def unknown(host, *args, **kwargs):
            raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")

        monkeypatch.setattr(socket, "getaddrinfo", unknown)
        archiver = CpvaArchiver(URL)

        with pytest.raises(ArchiverUnavailable) as raised:
            await archiver.samples("L4-OPCPA:Temp", T0, T0 + 1)

        assert str(raised.value).endswith(
            "did not answer: its name does not resolve (Name or service not known)"
        )

    async def test_monitor_says_the_same(self, refusing_port):
        """`/monitor`'s Archiver line: the first place to look."""
        archiver = CpvaArchiver(f"http://127.0.0.1:{refusing_port}/archive-access/api/1.0")

        health = await archiver.health()

        assert health.detail == (
            f"not answering: {os.strerror(errno.ECONNREFUSED)} (127.0.0.1:{refusing_port})"
        )



class TestHealth:
    """Whether the archiver answers, for `/monitor`: the first question when a
    trend comes up empty."""

    async def test_an_archiver_that_answers_is_up(self):
        health = await FakeArchiver({}).archiver().health()

        assert health.ok
        assert health.detail.startswith("answering in ")

    async def test_an_archiver_that_does_not_answer_is_down_and_says_why(self):
        def refuse(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("connection refused", request=request)

        health = await CpvaArchiver(URL, transport=httpx.MockTransport(refuse)).health()

        assert not health.ok
        assert "connection refused" in health.detail

    async def test_it_is_asked_at_most_once_in_a_while(self):
        """Every open dashboard re-renders every heartbeat; the archiver is
        shared by the whole zone and should not hear about each one."""
        fake = FakeArchiver({})
        archiver = fake.archiver()

        await archiver.health()
        await archiver.health()

        assert len(fake.requests) == 1


def build_settings(**over) -> Settings:
    fields = dict(
        zone_code="DEV",
        epics_backend="sim",
        sim_tick_seconds=1.0,
        log_level="WARNING",
        dev=True,
        session_secret="test-secret-that-is-long-enough-for-the-codec",
    )
    return Settings(**{**fields, **over})


#: Drifts between 22.0 and 24.5 degC on DEV's chiller screen.
CHILLER_TEMP = "L4-CHW-PS1225:11:T_out"


class TestSimulatedArchiver:
    """A station on the simulator has history for every PV its screens show,
    so a trend can be developed on a laptop with no archiver behind it."""

    async def test_a_simulated_station_has_history_for_what_its_screens_show(self):
        app = create_app(build_settings())
        now = time.time()

        samples = await app.hmi.archiver.samples(CHILLER_TEMP, now - 3600, now, count=100)

        assert 50 <= len(samples) <= 100
        assert all(now - 3600 <= s.time <= now for s in samples)
        assert all(22.0 <= s.minimum <= s.value <= s.maximum <= 24.5 for s in samples)
        assert [s.time for s in samples] == sorted(s.time for s in samples)

    async def test_it_never_sends_more_than_the_count_asked_for(self):
        """Even when the range lines up with the periods exactly, so that both
        of its ends could start one."""
        app = create_app(build_settings())
        hour = (time.time() // 3600 - 2) * 3600

        samples = await app.hmi.archiver.samples(CHILLER_TEMP, hour, hour + 3600, count=100)

        assert len(samples) == 100

    async def test_the_same_question_gets_the_same_answer(self):
        """As from a real archiver: zooming into a range already shown, or
        reloading a trend, must not redraw a different past."""
        app = create_app(build_settings())
        now = time.time()

        hour = await app.hmi.archiver.samples(CHILLER_TEMP, now - 3600, now - 60)
        again = await app.hmi.archiver.samples(CHILLER_TEMP, now - 1800, now - 60)

        assert again == [s for s in hour if s.time >= now - 1800]

    async def test_a_pv_that_only_changes_when_written_holds_its_state(self):
        """A device state does not wander on its own in the simulator, so its
        past is the state it is in: one sample, as an archiver answers for a
        PV that has not changed (an enum, by its index)."""
        app = create_app(build_settings())
        now = time.time()

        samples = await app.hmi.archiver.samples(
            "L4-OPCPA-NL2:SY3PL50M:32:State", now - 3600, now, count=100
        )

        assert [(s.time, s.value) for s in samples] == [(now - 3600, 1)]

    async def test_a_pv_the_simulator_does_not_have_is_not_archived(self):
        app = create_app(build_settings())

        with pytest.raises(NotArchived):
            await app.hmi.archiver.samples("NOT:IN:THE:SIMULATOR", 0, 1)


class TestWhichArchiver:
    """A real station reads its zone's archiver; the simulator makes its own."""

    ZONE_ARCHIVER = "http://10.64.0.75:9812/archive-access/api/1.0"

    def zone(self, archiver: str | None):
        return dataclasses.replace(load_zone("DEV"), archiver=archiver)

    def test_a_station_on_epics_reads_the_archiver_its_zone_names(self):
        archiver = build_archiver(
            build_settings(epics_backend="aioca"), self.zone(self.ZONE_ARCHIVER), backend=None
        )

        assert isinstance(archiver, CpvaArchiver)
        assert archiver.url == self.ZONE_ARCHIVER

    def test_a_zone_that_names_none_has_none(self):
        settings = build_settings(epics_backend="aioca")

        assert build_archiver(settings, self.zone(None), backend=None) is None

    def test_archiver_url_overrides_the_zone_and_the_simulator(self):
        """For pointing a laptop at a real archiver while the screens run on
        the simulator, to see the client against the real thing."""
        settings = build_settings(archiver_url="json:http://laptop-tunnel:9812/archive-access/api/1.0")

        archiver = build_archiver(settings, self.zone(self.ZONE_ARCHIVER), backend=None)

        assert archiver.url == "http://laptop-tunnel:9812/archive-access/api/1.0"

    def test_an_archiver_url_that_is_not_an_address_stops_the_start(self, monkeypatch):
        monkeypatch.setenv("ARCHIVER_URL", "10.64.0.75:9812")

        with pytest.raises(SettingsError, match="ARCHIVER_URL"):
            Settings.from_env()
