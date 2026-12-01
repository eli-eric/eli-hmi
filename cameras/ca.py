"""Camera frames over Channel Access, through aioca.

One `camonitor` per open camera, opened when the camera's first viewer arrives
(`cameras.hub`). aioca keeps only the newest update when the callback falls
behind (`all_updates=False`, its default), so a busy gateway skips frames at
the CA layer too rather than queueing them.
"""

from __future__ import annotations

import asyncio
import functools
import itertools
import logging
import time
from typing import Any, Callable, Iterable, Mapping

import numpy as np

from cameras.areadetector import PluginSize, no_image
from cameras.source import FrameCallback
from cameras.spec import CameraSpec, Frame

logger = logging.getLogger(__name__)


class CameraError(ValueError):
    """A camera configuration the gateway cannot work with. A `ValueError`, so
    `core.server.main` reports it as a configuration error and stops."""


def frame_from_update(spec: CameraSpec, value: Any, seq: int, size: PluginSize | None = None) -> Frame:
    """What aioca delivered for a camera's waveform, as a frame: shaped by the
    camera's declared size, or by what its areaDetector plugin reports
    (`size`) for a camera declared without one.

    Never raises: a disconnect, a wrong length or a wrong type becomes a frame
    with an `error`, which the tile shows, rather than an exception in
    aioca's callback thread, which nobody would see.
    """
    stamp = float(getattr(value, "timestamp", 0.0) or time.time())
    if not getattr(value, "ok", True):
        return Frame(pixels=None, seq=seq, timestamp=time.time(), error=str(value), disconnected=True)
    array = np.asarray(value)
    if spec.encoding == "png":
        if array.dtype.kind not in "ui":
            return Frame(
                pixels=None, seq=seq, timestamp=stamp,
                error=f"{spec.pv} sent {array.dtype} values, expected the bytes of a PNG file",
            )
        # One byte per element. A CHAR waveform arrives signed; the same bits
        # read as unsigned are the file. Decoded later, on the encode pool.
        return Frame(pixels=None, seq=seq, timestamp=stamp, encoded=array.astype(np.uint8).tobytes())
    if array.size == 0:
        return Frame(pixels=None, seq=seq, timestamp=stamp, error=f"{spec.pv} {no_image(spec.pv)}")
    if size is not None and (problem := size.problem(array.size)):
        return Frame(pixels=None, seq=seq, timestamp=stamp, error=f"{spec.pv} {problem}")
    if size is None and array.size != spec.pixels:
        return Frame(
            pixels=None,
            seq=seq,
            timestamp=stamp,
            error=f"{spec.pv} sent {array.size} elements, expected "
            f"{spec.width}x{spec.height}={spec.pixels}",
        )
    if array.dtype.kind not in "ui":
        return Frame(
            pixels=None, seq=seq, timestamp=stamp,
            error=f"{spec.pv} sent {array.dtype} values, expected integer pixels",
        )
    if array.dtype.itemsize == 2:
        # USHORT as it is; a SHORT waveform carrying 16-bit pixels has them
        # wrapped negative, and the same bits read as unsigned are right.
        pixels = array.view(np.uint16)
    else:
        pixels = np.clip(array, 0, spec.max_value).astype(np.uint16)
    if size is not None:
        return Frame(pixels=size.image(pixels), seq=seq, timestamp=stamp)
    return Frame(pixels=pixels.reshape(spec.height, spec.width), seq=seq, timestamp=stamp)


def array_bytes_problem(cameras: Iterable[CameraSpec], environ: Mapping[str, str]) -> str | None:
    """Why this process's CA client could not receive the biggest camera frame,
    or `None`.

    EPICS base 3.16.1 and later size their buffers as needed
    (`EPICS_CA_AUTO_ARRAY_BYTES`, default YES), which is what aioca's bundled
    base does. Only a station that switched that off is limited by
    `EPICS_CA_MAX_ARRAY_BYTES` — 16384 bytes unless set, a hundredth of one
    1024x1024 frame. That fails silently on a real network (the channel
    connects and no image ever arrives), so it is refused at start-up instead.

    The IOC has a limit of its own when it runs base older than 3.16.1; that is
    the IOC's configuration and cannot be checked from here. Neither can a
    camera that reports its own size: how big its frames are is not known
    until they arrive.
    """
    if environ.get("EPICS_CA_AUTO_ARRAY_BYTES", "YES").strip().upper() != "NO":
        return None
    cameras = [spec for spec in cameras if not spec.live_size]
    if not cameras:
        return None
    biggest = max(cameras, key=lambda spec: spec.nbytes)
    limit = int(environ.get("EPICS_CA_MAX_ARRAY_BYTES", "16384") or 16384)
    # A little headroom for the DBR_TIME header that travels with the array.
    needed = biggest.nbytes + 1024
    if limit >= needed:
        return None
    return (
        f"EPICS_CA_AUTO_ARRAY_BYTES=NO and EPICS_CA_MAX_ARRAY_BYTES={limit}, but camera "
        f"{biggest.pv} sends {biggest.nbytes} bytes a frame. Set EPICS_CA_MAX_ARRAY_BYTES "
        f"to at least {needed}, or unset EPICS_CA_AUTO_ARRAY_BYTES."
    )


class CaFrameSource:
    """Frames from real waveform PVs."""

    def __init__(self, *, connect_timeout: float = 5.0):
        self._connect_timeout = connect_timeout
        self._loop: asyncio.AbstractEventLoop | None = None
        self._aioca: Any = None
        self._open: set[Any] = set()

    async def start(self) -> None:
        import aioca

        self._aioca = aioca
        self._loop = asyncio.get_running_loop()

    async def stop(self) -> None:
        for subscription in list(self._open):
            self.close(subscription)

    def open(self, spec: CameraSpec, channel: str, on_frame: FrameCallback) -> Any:
        assert self._aioca is not None and self._loop is not None, "start() first"
        loop, counter = self._loop, itertools.count(1)

        def deliver(frame: Frame) -> None:
            # A bad frame is not logged here: the hub logs it, throttled
            # (`cameras.badframes`), rather than once per frame.
            loop.call_soon_threadsafe(on_frame, frame)

        if spec.live_size and spec.encoding == "raw":
            arrays = _PluginArrays(spec, deliver)
            monitors = _Monitors([self._monitor(channel, lambda value: arrays.on_array(value, next(counter)))])
            for pv in arrays.size.pvs:
                monitors.add(self._monitor(pv, functools.partial(arrays.on_size, pv)))
        else:
            monitors = _Monitors([
                self._monitor(channel, lambda value: deliver(frame_from_update(spec, value, next(counter))))
            ])
        self._open.add(monitors)
        logger.info("camera %s: monitoring %s", spec.pv, channel)
        return monitors

    def close(self, handle: Any) -> None:
        self._open.discard(handle)
        handle.close()

    def _monitor(self, channel: str, callback: Callable[[Any], None]) -> Any:
        return self._aioca.camonitor(
            channel,
            callback,
            format=self._aioca.FORMAT_TIME,
            notify_disconnect=True,
            connect_timeout=self._connect_timeout,
        )


class _PluginArrays:
    """An areaDetector camera's arrays, each paired with the size its plugin
    reports for it (`cameras.areadetector`).

    The array and its size records are separate monitors, so after binning
    or a new region of interest the first array of the new size can arrive
    before the records saying so. It waits for them rather than counting as
    a bad frame. aioca calls every monitor's callback on the event loop's
    thread, in the order updates arrive, so no lock is needed.
    """

    def __init__(self, spec: CameraSpec, deliver: FrameCallback):
        self._spec = spec
        self._deliver = deliver
        self.size = PluginSize(spec.pv)
        #: The newest array the size records do not describe yet, and its seq.
        self._waiting: tuple[Any, int] | None = None
        #: The size of the last image delivered, as logged.
        self._logged_size: str | None = None

    def on_array(self, value: Any, seq: int) -> None:
        if self._waiting is not None:
            # A whole frame period went by without its size arriving: it was
            # never a race, and the frame says why it cannot be shown.
            self._release()
        if self._fits(value):
            self._make(value, seq)
        else:
            self._waiting = (value, seq)

    def on_size(self, pv: str, value: Any) -> None:
        self.size.update(pv, value)
        if self._waiting is not None and self._fits(self._waiting[0]):
            self._release()

    def _release(self) -> None:
        (value, seq), self._waiting = self._waiting, None
        self._make(value, seq)

    def _make(self, value: Any, seq: int) -> None:
        """Deliver the frame: an image, or a bad frame saying why not. The
        log says what size the camera sends when it opens and each time that
        changes, so a station's log is where its real size is read off."""
        frame = frame_from_update(self._spec, value, seq, self.size)
        if frame.ok and (size := self.size.describe()) != self._logged_size:
            self._logged_size = size
            logger.info("camera %s: sends %s images", self._spec.pv, size)
        self._deliver(frame)

    def _fits(self, value: Any) -> bool:
        """The frame can be made now: a disconnect or an empty array needs no
        size, and any other array needs the size the records report to
        describe it."""
        if not getattr(value, "ok", True) or np.size(value) == 0:
            return True
        return self.size.problem(np.size(value)) is None


class _Monitors:
    """Every CA monitor one open camera holds, closed together."""

    def __init__(self, subscriptions: list[Any]):
        self._subscriptions = subscriptions

    def add(self, subscription: Any) -> None:
        self._subscriptions.append(subscription)

    def close(self) -> None:
        for subscription in self._subscriptions:
            subscription.close()
