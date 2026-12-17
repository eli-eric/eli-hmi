"""An areaDetector camera whose image size is read live.

An areaDetector IOC publishes its images through an NDStdArrays plugin as a
waveform named `$(P)$(R)ArrayData`, `C00-009:image1:ArrayData` say. The
waveform carries only the pixels. The same plugin's records say what shape
the last array it published had, so a camera declared without `width` and
`height` is shaped from those. Binning or a region of interest set on the IOC
then needs no change to the screen.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np

#: How an NDStdArrays plugin's waveform record is named, after `$(P)$(R)`.
ARRAY_RECORD = "ArrayData"
#: The plugin's records describing the last array it published.
SIZE_RECORDS = ("ArraySize0_RBV", "ArraySize1_RBV", "ArraySize2_RBV", "NDimensions_RBV", "ColorMode_RBV")

#: areaDetector's NDColorMode_t, the values of ColorMode_RBV.
MONO, BAYER, RGB1, RGB2, RGB3 = 0, 1, 2, 3, 4
COLOUR_MODES = {0: "Mono", 1: "Bayer", 2: "RGB1", 3: "RGB2", 4: "RGB3", 5: "YUV444", 6: "YUV422", 7: "YUV421"}
#: Which NDArray dimension holds the colour, per RGB mode: RGB1 is
#: [colour, x, y] (pixel-interleaved), RGB2 [x, colour, y], RGB3 [x, y, colour].
_COLOUR_DIM = {RGB1: 0, RGB2: 1, RGB3: 2}


@dataclass(frozen=True)
class _Layout:
    #: The array's numpy shape, slowest dimension first.
    shape: tuple[int, ...]
    #: Which numpy axis holds red, green and blue, or `None` for one value
    #: per pixel. A Bayer mosaic is shown as it is, one value per pixel.
    colour_axis: int | None
    mode: int

    @property
    def elements(self) -> int:
        return math.prod(self.shape)

    @property
    def size(self) -> str:
        """`1626x1236`, or `1024x1024 RGB1` for colour."""
        height, width = (n for axis, n in enumerate(self.shape) if axis != self.colour_axis)
        colour = f" {COLOUR_MODES[self.mode]}" if self.colour_axis is not None else ""
        return f"{width}x{height}{colour}"

    def __str__(self) -> str:
        return f"{self.size}={self.elements}"


def plugin_prefix(pv: str) -> str | None:
    """`$(P)$(R)` of a plugin's ArrayData PV, or `None` for another PV."""
    if not pv.endswith(ARRAY_RECORD) or pv == ARRAY_RECORD:
        return None
    return pv[: -len(ARRAY_RECORD)]


def no_image(pv: str) -> str:
    """Why a camera's waveform is empty, and where to look: an IOC that has
    published no image since it started. Said of any camera; an areaDetector
    plugin's names the switch most often off."""
    prefix = plugin_prefix(pv)
    if prefix is None:
        return "holds no image: its IOC has published none since it started"
    return (
        "holds no image: its IOC has published none since it started. "
        f"Is the camera acquiring, and is {prefix}EnableCallbacks on?"
    )


class PluginSize:
    """What a plugin's size records last said."""

    def __init__(self, pv: str):
        prefix = plugin_prefix(pv)
        if prefix is None:
            raise ValueError(f"{pv} is not an areaDetector plugin's {ARRAY_RECORD}")
        #: PV name -> record name, for every record to monitor.
        self.pvs = {prefix + record: record for record in SIZE_RECORDS}
        self._values: dict[str, int] = {}

    def update(self, pv: str, value: object) -> None:
        """A record's new value, or its disconnect (aioca's value with `ok`
        false), which leaves it unknown until it returns."""
        record = self.pvs[pv]
        if getattr(value, "ok", True):
            self._values[record] = int(value)
        else:
            self._values.pop(record, None)

    def problem(self, elements: int) -> str | None:
        """Why the reported size does not describe an array of `elements`, or
        `None` when it does."""
        layout = self._layout()
        if isinstance(layout, str):
            return f"sent {elements} elements, but {layout}"
        if layout.elements != elements:
            return f"sent {elements} elements, but its plugin reports {layout}"
        return None

    def describe(self) -> str | None:
        """The size of the last array, `1626x1236` say, if it is known."""
        layout = self._layout()
        return None if isinstance(layout, str) else layout.size

    def image(self, array: np.ndarray) -> np.ndarray:
        """`array` as a (height, width) image of the size the plugin reports,
        colour reduced to grey. Only for an array without a `problem`."""
        layout = self._layout()
        assert isinstance(layout, _Layout), layout
        shaped = array.reshape(layout.shape)
        if layout.colour_axis is None:
            return shaped
        red, green, blue = np.moveaxis(shaped, layout.colour_axis, 0).astype(np.uint32)
        # ITU-R 601 luma, what Pillow's "L" is, so a colour PNG camera and a
        # colour areaDetector one show the same grey.
        return ((299 * red + 587 * green + 114 * blue) // 1000).astype(np.uint16)

    def _layout(self) -> "_Layout | str":
        """How the last array is laid out, or why that is not known."""
        missing = [record for record in SIZE_RECORDS if record not in self._values]
        if missing:
            return f"its plugin's {', '.join(missing)} {'is' if len(missing) == 1 else 'are'} not known yet"
        ndims, mode = self._values["NDimensions_RBV"], self._values["ColorMode_RBV"]
        dims = [self._values[f"ArraySize{axis}_RBV"] for axis in range(3)][:ndims]
        # NDArray dimension 0 varies fastest: numpy's shape is the reverse.
        shape = tuple(reversed(dims))
        if ndims == 2 and mode in (MONO, BAYER):
            return _Layout(shape=shape, colour_axis=None, mode=mode)
        if ndims == 3 and mode in _COLOUR_DIM:
            colours = dims[_COLOUR_DIM[mode]]
            if colours != 3:
                return f"its plugin reports colour mode {COLOUR_MODES[mode]} with {colours} colours, not 3"
            return _Layout(shape=shape, colour_axis=ndims - 1 - _COLOUR_DIM[mode], mode=mode)
        return (
            f"its plugin reports a {ndims}-dimensional array in colour mode "
            f"{COLOUR_MODES.get(mode, mode)}, which is not an image this gateway can show"
        )
