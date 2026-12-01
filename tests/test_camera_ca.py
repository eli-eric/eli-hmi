"""The Channel Access side of the camera gateway (`cameras.ca`,
`cameras.channels`), without an IOC: what the gateway asks the IOC for, and
what it makes of what comes back."""

from __future__ import annotations

import asyncio
import logging
import sys

import numpy as np
import pytest

from cameras.ca import CaFrameSource, array_bytes_problem, frame_from_update
from cameras.channels import channel_for
from cameras.spec import CameraSpec

CAM = CameraSpec(pv="L4:CAM1:Image", width=4, height=3, bits=12, rate=10)
NEW_IOC = CameraSpec(pv="L4:CAM2:Image", width=4, height=3, bits=12, rate=10, filters=True)


class TestChannel:
    """With `filters: true` the IOC drops frames nobody needs, so they never
    cross the network; without it, the gateway receives every frame."""

    def test_without_filters_the_gateway_takes_every_frame(self):
        assert channel_for(CAM, max_fps=2) == "L4:CAM1:Image"

    def test_with_filters_small_tiles_ask_the_ioc_to_decimate(self):
        assert channel_for(NEW_IOC, max_fps=2) == 'L4:CAM2:Image.{"dec":{"n":5}}'

    def test_decimation_never_delivers_fewer_frames_than_asked_for(self):
        assert channel_for(NEW_IOC, max_fps=4) == 'L4:CAM2:Image.{"dec":{"n":2}}'  # 5 fps, not 3.3
        assert channel_for(NEW_IOC, max_fps=3) == 'L4:CAM2:Image.{"dec":{"n":3}}'

    def test_a_viewer_wanting_the_full_rate_gets_the_plain_pv(self):
        assert channel_for(NEW_IOC, max_fps=10) == "L4:CAM2:Image"
        assert channel_for(NEW_IOC, max_fps=6) == "L4:CAM2:Image"


class FakeArray(np.ndarray):
    """What aioca hands a monitor callback for a waveform with FORMAT_TIME:
    a numpy array carrying `ok`, `timestamp` and `severity`."""

    ok = True
    timestamp = 1762780000.5
    severity = 0


def update(values, dtype=np.uint16) -> FakeArray:
    return np.asarray(values, dtype=dtype).view(FakeArray)


class Disconnected(Exception):
    """What aioca delivers when the channel drops (`notify_disconnect`)."""

    ok = False


class TestFrameFromUpdate:
    def test_a_waveform_becomes_an_image_of_the_declared_shape(self):
        frame = frame_from_update(CAM, update(range(12)), seq=7)
        assert frame.ok
        assert frame.pixels.shape == (3, 4)
        assert frame.pixels[1, 0] == 4  # row-major
        assert frame.seq == 7
        assert frame.timestamp == FakeArray.timestamp

    def test_a_signed_short_waveform_is_read_as_unsigned_pixels(self):
        """A 16-bit camera on a SHORT waveform: 40000 arrives as -25536."""
        values = np.array([40000] * 12, dtype=np.uint16).view(np.int16)
        frame = frame_from_update(CAM, update(values, np.int16), seq=1)
        assert frame.pixels.dtype == np.uint16
        assert frame.pixels[0, 0] == 40000

    def test_the_wrong_number_of_elements_is_an_error_not_a_crash(self):
        frame = frame_from_update(CAM, update(range(10)), seq=1)
        assert not frame.ok
        assert "10 elements" in frame.error and "4x3" in frame.error

    def test_a_dropped_channel_is_a_disconnect(self):
        frame = frame_from_update(CAM, Disconnected("channel disconnected"), seq=1)
        assert not frame.ok
        assert frame.disconnected


BIG = CameraSpec(pv="L4:BIG:Image", width=1024, height=1024, bits=16)


class TestArrayBytes:
    """EPICS base >= 3.16.1 sizes CA buffers itself (EPICS_CA_AUTO_ARRAY_BYTES
    defaults to YES). Only a station that turned that off and set a limit
    smaller than a camera frame would silently get no images."""

    def test_the_default_needs_nothing(self):
        assert array_bytes_problem([BIG], {}) is None

    def test_a_limit_is_ignored_while_auto_sizing_is_on(self):
        assert array_bytes_problem([BIG], {"EPICS_CA_MAX_ARRAY_BYTES": "16384"}) is None

    def test_auto_sizing_off_with_a_big_enough_limit_is_fine(self):
        env = {"EPICS_CA_AUTO_ARRAY_BYTES": "NO", "EPICS_CA_MAX_ARRAY_BYTES": "3000000"}
        assert array_bytes_problem([BIG], env) is None

    @pytest.mark.parametrize("limit", ["16384", None])
    def test_auto_sizing_off_with_a_small_limit_names_the_camera_and_the_fix(self, limit):
        env = {"EPICS_CA_AUTO_ARRAY_BYTES": "NO"}
        if limit:
            env["EPICS_CA_MAX_ARRAY_BYTES"] = limit
        problem = array_bytes_problem([CAM, BIG], env)
        assert "L4:BIG:Image" in problem
        assert "EPICS_CA_MAX_ARRAY_BYTES" in problem
        assert str(BIG.nbytes) in problem

    def test_a_camera_reporting_its_own_size_cannot_be_checked_and_is_left_out(self):
        live = CameraSpec(pv="C00-009:image1:ArrayData")
        env = {"EPICS_CA_AUTO_ARRAY_BYTES": "NO", "EPICS_CA_MAX_ARRAY_BYTES": "3000000"}

        assert array_bytes_problem([live, BIG], env) is None


class TestStartUp:
    def test_a_station_that_could_not_receive_its_cameras_refuses_to_start(self, monkeypatch):
        """Fails loudly at start-up rather than connecting every camera and
        never showing an image."""
        from core.server import create_app
        from core.settings import Settings

        monkeypatch.setenv("EPICS_CA_AUTO_ARRAY_BYTES", "NO")
        monkeypatch.delenv("EPICS_CA_MAX_ARRAY_BYTES", raising=False)
        settings = Settings(zone_code="DEV", epics_backend="aioca", dev=True, log_level="WARNING")

        with pytest.raises(ValueError, match="EPICS_CA_MAX_ARRAY_BYTES"):
            create_app(settings)


class FakeAioca:
    """Just enough of aioca for `CaFrameSource`: `camonitor` records the
    callback, so the test can deliver updates as aioca would."""

    FORMAT_TIME = 2

    def __init__(self):
        self.callbacks = []
        #: The callback of the newest monitor on each channel.
        self.monitors: dict[str, object] = {}
        self.closed: list[str] = []

    class Subscription:
        def __init__(self, closed: list[str], channel: str):
            self._closed, self._channel = closed, channel

        def close(self):
            self._closed.append(self._channel)

    def camonitor(self, channel, callback, **kwargs):
        self.callbacks.append(callback)
        self.monitors[channel] = callback
        return self.Subscription(self.closed, channel)


class TestCaSource:
    async def test_bad_updates_reach_the_hub_without_a_log_line_each(self, monkeypatch, caplog):
        """The hub logs bad frames, throttled (`cameras.badframes`). The source
        logging each one too is what grew a station's log at the frame rate."""
        aioca = FakeAioca()
        monkeypatch.setitem(sys.modules, "aioca", aioca)
        source = CaFrameSource()
        await source.start()
        frames = []
        source.open(CAM, CAM.pv, frames.append)

        for _ in range(10):
            aioca.callbacks[0](update(range(10)))
        await asyncio.sleep(0.01)

        assert len(frames) == 10 and not frames[0].ok
        assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []

    def test_a_png_waveform_is_kept_as_its_bytes(self):
        png_cam = CameraSpec(pv="L4:PNG:IMG", width=4, height=3, encoding="png")
        signed = np.frombuffer(b"\x89PNG\r\n\x1a\n", dtype=np.int8)  # a CHAR waveform
        frame = frame_from_update(png_cam, update(signed, np.int8), seq=1)
        assert frame.encoded == b"\x89PNG\r\n\x1a\n"
        assert frame.error is None


#: An areaDetector camera declared without width and height.
AD_CAM = CameraSpec(pv="C00-009:image1:ArrayData", bits=12, rate=10)
PLUGIN = "C00-009:image1:"


def plugin_reports(aioca: FakeAioca, *dims: int, colour: int = 0) -> None:
    """What the image1 plugin's size records say about the last array it
    published: its dimensions (fastest first), how many, and its colour mode."""
    for axis in range(3):
        aioca.monitors[f"{PLUGIN}ArraySize{axis}_RBV"](dims[axis] if axis < len(dims) else 0)
    aioca.monitors[f"{PLUGIN}NDimensions_RBV"](len(dims))
    aioca.monitors[f"{PLUGIN}ColorMode_RBV"](colour)


def plugin_sends(aioca: FakeAioca, values, dtype=np.uint16) -> None:
    aioca.monitors[AD_CAM.pv](update(values, dtype))


@pytest.fixture
async def plugin(monkeypatch):
    aioca = FakeAioca()
    monkeypatch.setitem(sys.modules, "aioca", aioca)
    source = CaFrameSource()
    await source.start()
    frames = []
    handle = source.open(AD_CAM, AD_CAM.pv, frames.append)
    yield aioca, frames, source, handle


async def delivered(frames: list, count: int = 1) -> list:
    await asyncio.sleep(0.01)
    assert len(frames) == count, frames
    return frames


class TestAreaDetectorSize:
    """An areaDetector camera declared without width and height. Its plugin
    says the size of every array it publishes, and the gateway shapes frames
    by that, so binning or a region of interest needs no change to the
    screen."""

    async def test_frames_take_the_size_the_plugin_reports(self, plugin):
        aioca, frames, *_ = plugin

        plugin_reports(aioca, 4, 3)
        plugin_sends(aioca, range(12))

        (frame,) = await delivered(frames)
        assert frame.ok
        assert frame.pixels.shape == (3, 4)
        assert frame.pixels[1, 0] == 4  # row-major, dimension 0 fastest

    async def test_a_frame_that_arrives_before_its_new_size_waits_for_it(self, plugin):
        """Binning 2x2 set on the IOC. The array and the records describing it
        are separate monitors, so the first binned array can arrive first.
        It is shown once the records catch up, never as a bad frame."""
        aioca, frames, *_ = plugin
        plugin_reports(aioca, 4, 4)
        plugin_sends(aioca, range(16))

        plugin_sends(aioca, range(4))
        await delivered(frames, 1)
        plugin_reports(aioca, 2, 2)

        _, binned = await delivered(frames, 2)
        assert binned.ok
        assert binned.pixels.shape == (2, 2)
        assert binned.seq == 2

    async def test_an_array_its_plugin_never_describes_is_a_bad_frame_naming_both_sizes(self, plugin):
        """A waveform whose NELM is smaller than the image: the IOC truncates
        every array. Once the next array arrives the waiting one has had its
        chance, and is reported with both sizes."""
        aioca, frames, *_ = plugin
        plugin_reports(aioca, 4, 4)

        plugin_sends(aioca, range(12))
        plugin_sends(aioca, range(12))

        (bad,) = await delivered(frames, 1)
        assert not bad.ok
        assert bad.seq == 1
        assert "12 elements" in bad.error and "4x4=16" in bad.error

    async def test_a_lost_channel_is_a_disconnect_at_once(self, plugin):
        aioca, frames, *_ = plugin
        plugin_reports(aioca, 4, 3)

        aioca.monitors[AD_CAM.pv](Disconnected("channel disconnected"))

        (frame,) = await delivered(frames)
        assert frame.disconnected

    async def test_an_empty_array_says_the_ioc_has_published_no_image(self, plugin):
        """C00-007 on TESTZ: connected, but its plugin has published nothing
        since the IOC started. No size will ever describe that, so it is
        reported at once, with where to look."""
        aioca, frames, *_ = plugin

        plugin_sends(aioca, [])

        (frame,) = await delivered(frames)
        assert not frame.ok and not frame.disconnected
        assert "no image" in frame.error
        assert f"{PLUGIN}EnableCallbacks" in frame.error

    @pytest.mark.parametrize(
        ("colour", "dims", "colour_axis"),
        [
            pytest.param(2, (3, 4, 3), -1, id="RGB1 pixel-interleaved"),
            pytest.param(3, (4, 3, 3), 1, id="RGB2 row-interleaved"),
            pytest.param(4, (4, 3, 3), 0, id="RGB3 planar"),
        ],
    )
    async def test_a_colour_camera_is_shown_as_grey(self, plugin, colour, dims, colour_axis):
        aioca, frames, *_ = plugin
        grey = np.arange(12, dtype=np.uint16).reshape(3, 4) * 300
        rgb = np.stack([grey, grey, grey], axis=colour_axis)
        plugin_reports(aioca, *dims, colour=colour)

        plugin_sends(aioca, rgb.ravel())

        (frame,) = await delivered(frames)
        assert frame.ok, frame.error
        assert (frame.pixels == grey).all()

    async def test_a_lost_size_record_leaves_the_size_unknown_until_it_returns(self, plugin):
        aioca, frames, *_ = plugin
        plugin_reports(aioca, 4, 3)

        aioca.monitors[f"{PLUGIN}ArraySize1_RBV"](Disconnected("channel disconnected"))
        plugin_sends(aioca, range(12))
        plugin_sends(aioca, range(12))
        plugin_reports(aioca, 4, 3)

        bad, good = await delivered(frames, 2)
        assert "ArraySize1_RBV" in bad.error
        assert good.ok and good.seq == 2

    async def test_closing_the_camera_closes_its_size_monitors_too(self, plugin):
        """A camera nobody watches costs nothing, its size records included."""
        aioca, _, source, handle = plugin

        source.close(handle)

        assert sorted(aioca.closed) == sorted(aioca.monitors)
        assert len(aioca.closed) == 6

    async def test_the_log_says_what_size_it_sends_when_it_opens_and_when_that_changes(self, plugin, caplog):
        """The station's log is where a camera's real size is read off, as a
        PNG camera's is, and a binning change shows up there too. Once per
        size, never once per frame."""
        aioca, frames, *_ = plugin
        caplog.set_level(logging.INFO, logger="cameras")

        plugin_reports(aioca, 4, 4)
        plugin_sends(aioca, range(16))
        plugin_sends(aioca, range(16))
        plugin_reports(aioca, 3, 2, 3, colour=4)
        plugin_sends(aioca, range(18))
        await delivered(frames, 3)

        sizes = [r.getMessage() for r in caplog.records if "sends" in r.getMessage()]
        assert sizes == [f"camera {AD_CAM.pv}: sends 4x4 images", f"camera {AD_CAM.pv}: sends 3x2 RGB3 images"]

    async def test_a_colour_array_without_three_colours_is_a_bad_frame_not_a_crash(self, plugin):
        aioca, frames, *_ = plugin
        plugin_reports(aioca, 3, 2, 2, colour=4)

        plugin_sends(aioca, range(12))
        plugin_sends(aioca, range(12))

        (bad, *_) = await delivered(frames, 1)
        assert not bad.ok
        assert "RGB3" in bad.error and "2 colours" in bad.error
