"""Zones and GUIs: the folder layout, and how a station knows which zone it is.

Each control-system zone is a separate network, and this app is deployed once
per zone. So the repository is laid out the way the facility is:

    zones/
    ├── 01/
    │   ├── zone.yaml              which hostnames are this zone
    │   ├── l4-opcpa/gui.yaml      a screen  ->  /l4-opcpa  ->  a menu entry
    │   └── vacuum/gui.yaml        another   ->  /vacuum
    ├── 02/ …
    └── TESTZ/ …

Two consequences worth stating plainly, because they are the whole point:

* **A folder is a screen.** Adding a GUI to a zone is creating a folder with a
  `gui.yaml` in it; removing one is deleting the folder. There is no registry to
  edit, no route to declare, and the main menu is the folder listing — so the
  menu cannot disagree with what the app actually serves.
* **A zone owns its own identity.** `zone.yaml` lists the hostnames it runs on,
  so a new zone is still just a folder.

ZONE RESOLUTION
---------------
`ZONE_CODE` wins when it is set. Otherwise the machine's hostname is matched
against every zone's `hostnames:` globs. Matching none, or matching more than
one, is a **start-up failure**: a control room screen that is quietly showing
the wrong zone's PVs is worse than one that did not start, because every value
on it looks plausible.
"""

from __future__ import annotations

import fnmatch
import logging
import os
import socket
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from core.archiver.cpva import archive_access_url
from core.components import Component, ComponentConfig, ComponentError, get as get_component, slug
from core.macros import MacroError, checked, expand

logger = logging.getLogger(__name__)

#: Repository root (the folder that holds core/, components/ and zones/).
APP_ROOT = Path(__file__).resolve().parent.parent
#: Overridable so tests and containers can point elsewhere.
ZONES_ENV = "ZONES_ROOT"

ZONE_FILE = "zone.yaml"
GUI_FILE = "gui.yaml"


#: Paths the app serves itself. A screen is a route named after its folder, so a
#: folder with one of these names would be shadowed: in the menu, never openable.
RESERVED_SLUGS = frozenset(
    {"api", "browser", "health", "login", "logout", "monitor", "static", "stats"}
)


class ZoneError(Exception):
    """Something about the zone layout an operator or engineer must fix."""


def zones_root() -> Path:
    override = os.getenv(ZONES_ENV)
    return Path(override) if override else APP_ROOT / "zones"


# ---------------------------------------------------------------------------
# File shapes
# ---------------------------------------------------------------------------


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)


class ArchiverFile(Strict):
    """`archiver:` in `zone.yaml`: where the zone's PVs are archived."""

    url: str = Field(
        description="The archiver's archive-access address, as CS-Studio's Data "
        "Browser shows it under Archive Info, e.g. "
        "'http://10.64.0.75:9812/archive-access/api/1.0'. A leading 'json:' is dropped.",
    )

    @field_validator("url")
    @classmethod
    def _http_url(cls, value: str) -> str:
        return archive_access_url(value)


class ZoneFile(Strict):
    """`zones/<CODE>/zone.yaml`."""

    title: str = Field(description="Shown in the header, so an operator can see which zone this is.")
    hostnames: list[str] = Field(
        default_factory=list,
        description="Glob patterns for the hosts that are this zone, e.g. '*-z01-*'. "
        "Matched case-insensitively against the machine's hostname when ZONE_CODE is unset.",
    )
    description: str = Field(default="", description="Free text for whoever reads the folder.")
    #: Menu order for GUIs that do not set one of their own.
    menu: list[str] = Field(
        default_factory=list,
        description="Optional explicit menu order, by folder name. Folders not "
        "listed follow, ordered by their own `order:` then name.",
    )
    archiver: ArchiverFile | None = Field(
        default=None,
        description="Where this zone's PVs are archived, for trends and history. "
        "None: the zone has no archiver the HMI can read.",
    )


class GuiFile(Strict):
    """`zones/<CODE>/<slug>/gui.yaml`."""

    title: str = Field(description="Menu label and page heading.")
    order: int = Field(default=100, description="Menu position; lower comes first.")
    description: str = Field(default="", description="Free text, shown under the heading.")
    selectable: bool = Field(
        default=False,
        description="Offer each top-level component as a checkbox in the "
        "header, so a workstation shows only the ones its operator controls.",
    )
    components: list[dict[str, Any]] = Field(
        default_factory=list,
        description="The screen: a list of component blocks. Each needs a "
        "`component:` naming which component renders it.",
    )
    anchors: Any = Field(
        default=None,
        description="YAML anchors for the components to use (`&name` here, "
        "`*name` or `<<: *name` there), kept apart from any one component. "
        "Read by YAML and by nothing else.",
    )


#: The keys an extra `*.yaml` in a screen folder may have: its components, and
#: its own anchors (YAML scopes an anchor to one file).
EXTRA_FILE_KEYS = {"components", "anchors"}


# ---------------------------------------------------------------------------
# Loaded objects
# ---------------------------------------------------------------------------


@dataclass
class Gui:
    """One screen in one zone."""

    #: Folder name: the URL path and the menu key.
    slug: str
    title: str
    order: int
    description: str
    path: Path
    #: Top-level components, already built.
    components: list[Component]
    #: Whether a workstation chooses which top-level components it shows.
    selectable: bool = False
    #: For a component's detail view: the id of the element on its screen
    #: that it is patched into, in place of the component. None for a screen,
    #: which is a page of its own.
    slot: str | None = None
    #: For a component's detail view: the unit of control of the component it
    #: belongs to, whose strip it shows (`core.locks`). None for a screen.
    owner: str | None = None

    @property
    def url(self) -> str:
        return f"/{self.slug}"

    @property
    def stream_url(self) -> str:
        return f"/{self.slug}/stream"

    def walk(self) -> Iterable[Component]:
        for component in self.components:
            yield from component.walk()

    def all_widgets(self):
        for component in self.components:
            yield from component.all_widgets()

    def all_pvs(self):
        pvs = set()
        for component in self.components:
            pvs |= component.all_pvs()
        return pvs

    def all_pv_specs(self):
        specs = []
        for component in self.components:
            specs.extend(component.all_pv_specs())
        return specs

    def signals(self) -> dict[str, Any]:
        signals: dict[str, Any] = {}
        for component in self.components:
            signals.update(component.all_signals())
        return signals

    def control_units(self) -> list[Any]:
        """This screen's units of control (`core.locks`).

        A component that writes PVs itself is a unit, covering everything
        under it and its detail views; the outermost one on a path wins, so a
        device's views and parts are taken with it. Its PVs are everything it
        writes under control. Keyed `<screen>/<component key>`.
        """
        from core.locks import Unit

        def under(component: Component) -> list[Unit]:
            if not component.writes():
                return [unit for child in component.children for unit in under(child)]
            if getattr(component.config, "exclusive", True) is False:
                # The screen left this component out of control, all of it.
                return []
            pvs: set[str] = set()
            for part in component.walk():
                pvs |= part.writes()
                for detail in part.details():
                    for view in detail.components:
                        for inner in view.walk():
                            pvs |= inner.writes()
            label = getattr(component.config, "label", None)
            name = label if isinstance(label, str) and label else component.label
            return [Unit(key=f"{self.slug}/{component.key}", name=name, pvs=frozenset(pvs))]

        return [unit for component in self.components for unit in under(component)]

    def cameras(self) -> list[Any]:
        """Every camera this screen shows, in screen order."""
        return [spec for component in self.components for spec in component.all_cameras()]


@dataclass
class Zone:
    code: str
    title: str
    description: str
    hostnames: list[str]
    path: Path
    guis: list[Gui] = field(default_factory=list)
    #: How this zone came to be selected, for `/stats` and the start-up log.
    resolved_by: str = "explicit"
    #: The archive-access address of the zone's archiver (`core.archiver`), or
    #: None when `zone.yaml` names none.
    archiver: str | None = None

    def gui(self, slug: str) -> Gui | None:
        return next((gui for gui in self.guis if gui.slug == slug), None)

    def control_units(self) -> list[Any]:
        """Every unit of control on every screen of the zone (`core.locks`)."""
        return [unit for gui in self.guis for unit in gui.control_units()]

    def cameras(self) -> dict[str, Any]:
        """Every camera any screen shows, by image PV — what the camera gateway
        serves, and the only images a browser may ask it for.

        The first declaration of a PV wins. Two that disagree on its geometry
        are a `ZoneError`: one of the screens would draw garbage, and which one
        would depend on which loaded first.
        """
        cameras: dict[str, Any] = {}
        for gui in self.guis:
            for spec in gui.cameras():
                first = cameras.setdefault(spec.pv, spec)
                if first.geometry != spec.geometry:
                    raise ZoneError(
                        f"zone {self.code}: camera {spec.pv} is declared twice with "
                        f"different geometry (width, height, bits, encoding): {first.geometry} "
                        f"and {spec.geometry} on /{gui.slug}"
                    )
        return cameras

    @property
    def home(self) -> str:
        return self.guis[0].url if self.guis else "/"

    def menu(self) -> list[dict[str, Any]]:
        """The main menu — literally this zone's folders."""
        return [{"href": gui.url, "label": gui.title, "slug": gui.slug} for gui in self.guis]


# ---------------------------------------------------------------------------
# Discovery
# ---------------------------------------------------------------------------


def _read_yaml(path: Path) -> dict[str, Any]:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ZoneError(f"{path} is not valid YAML: {exc}") from exc
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ZoneError(f"{path} should contain a mapping, not {type(data).__name__}")
    return data


def _prettify(error: ValidationError, path: Path) -> str:
    lines = [f"{path} is invalid:"]
    for item in error.errors():
        where = ".".join(str(part) for part in item["loc"]) or "(root)"
        lines.append(f"  {where}: {item['msg']}")
    return "\n".join(lines)


def zone_codes() -> list[str]:
    """Every zone folder, in the order a human would list them."""
    root = zones_root()
    if not root.is_dir():
        raise ZoneError(f"no zones directory at {root}")
    return sorted(
        path.name
        for path in root.iterdir()
        if path.is_dir() and (path / ZONE_FILE).is_file()
    )


def resolve_zone_code(hostname: str | None = None) -> tuple[str, str]:
    """Which zone this process is. Returns `(code, how)`.

    See the module docstring: the environment wins, then the hostname, and
    ambiguity is a failure rather than a guess.
    """
    explicit = os.getenv("ZONE_CODE", "").strip()
    if explicit:
        if explicit not in zone_codes():
            raise ZoneError(
                f"ZONE_CODE={explicit!r} has no folder. "
                f"Zones here: {', '.join(zone_codes()) or 'none'}"
            )
        return explicit, "ZONE_CODE"

    host = (hostname or socket.gethostname()).strip()
    matches = [code for code in zone_codes() if _host_matches(host, code)]
    if len(matches) == 1:
        return matches[0], f"hostname {host!r}"
    if not matches:
        raise ZoneError(
            f"this host ({host!r}) matches no zone's `hostnames:` patterns, and "
            f"ZONE_CODE is not set.\n"
            f"Either set ZONE_CODE, or add a pattern to one of: "
            f"{', '.join(zone_codes()) or 'no zones found'}"
        )
    raise ZoneError(
        f"this host ({host!r}) matches several zones: {', '.join(matches)}.\n"
        f"Tighten their `hostnames:` patterns, or set ZONE_CODE to settle it."
    )


def _host_matches(host: str, code: str) -> bool:
    patterns = load_zone_file(code).hostnames
    lowered = host.lower()
    # The short name too: a fully-qualified host would otherwise need every
    # pattern to end in `*`, which is the kind of detail that gets forgotten
    # once and then costs an afternoon.
    short = lowered.split(".")[0]
    return any(
        fnmatch.fnmatch(lowered, pattern.lower()) or fnmatch.fnmatch(short, pattern.lower())
        for pattern in patterns
    )


def load_zone_file(code: str) -> ZoneFile:
    path = zones_root() / code / ZONE_FILE
    if not path.is_file():
        raise ZoneError(f"{path} is missing — every zone folder needs a {ZONE_FILE}")
    try:
        return ZoneFile.model_validate(_read_yaml(path))
    except ValidationError as exc:
        raise ZoneError(_prettify(exc, path)) from exc


def load_zone(code: str, *, resolved_by: str = "explicit") -> Zone:
    """Read a zone folder: its `zone.yaml` and every GUI folder inside it."""
    path = zones_root() / code
    meta = load_zone_file(code)
    zone = Zone(
        code=code,
        title=meta.title,
        description=meta.description,
        hostnames=list(meta.hostnames),
        path=path,
        resolved_by=resolved_by,
        archiver=meta.archiver.url if meta.archiver else None,
    )

    folders = sorted(
        child for child in path.iterdir() if child.is_dir() and (child / GUI_FILE).is_file()
    )
    guis = [load_gui(folder) for folder in folders]
    taken = sorted(gui.slug for gui in guis if gui.slug in RESERVED_SLUGS)
    if taken:
        raise ZoneError(
            f"zone {code}: screen folder {', '.join(repr(s) for s in taken)} is reserved — "
            f"the app already serves /{taken[0]}, so the screen could never be opened. "
            f"Rename the folder (reserved: {', '.join(sorted(RESERVED_SLUGS))})"
        )

    # Explicit `menu:` order first, then everyone else by their own `order:`.
    explicit = {name: index for index, name in enumerate(meta.menu)}
    guis.sort(key=lambda gui: (explicit.get(gui.slug, len(explicit)), gui.order, gui.slug))
    zone.guis = guis
    # Checked here, at start-up, rather than when the gateway first asks.
    zone.cameras()

    stray = [
        child.name
        for child in path.iterdir()
        if child.is_dir() and not (child / GUI_FILE).is_file()
    ]
    if stray:
        # Not fatal, but it is almost always a GUI whose gui.yaml is misnamed,
        # and the symptom (a missing menu entry) gives no hint on its own.
        logger.warning(
            "zone %s: folder(s) with no %s, so they are not screens: %s",
            code,
            GUI_FILE,
            ", ".join(sorted(stray)),
        )
    return zone


def load_gui(folder: Path) -> Gui:
    """Read one GUI folder.

    `gui.yaml` carries the screen. Any *other* `*.yaml` in the folder is read
    for its `components:` too, in filename order — so a screen with one device
    per file (five lasers, twenty motors) can be split up, and adding a device
    is adding a file.
    """
    main = folder / GUI_FILE
    try:
        meta = GuiFile.model_validate(_read_yaml(main))
    except ValidationError as exc:
        raise ZoneError(_prettify(exc, main)) from exc

    blocks: list[tuple[str, dict[str, Any]]] = [
        (f"{main.name}#{index}", block) for index, block in enumerate(meta.components)
    ]
    for extra in sorted(folder.glob("*.yaml")):
        if extra.name == GUI_FILE:
            continue
        data = _read_yaml(extra)
        unknown = sorted(set(data) - EXTRA_FILE_KEYS)
        if unknown:
            raise ZoneError(
                f"{extra}: only `components:` and `anchors:` belong in an extra file "
                f"(found {', '.join(unknown)}). Screen-wide settings go in {GUI_FILE}."
            )
        for index, block in enumerate(data.get("components") or []):
            blocks.append((f"{extra.name}#{index}", block))

    counters: dict[str, int] = {}
    components = [build_component(block, source, counters) for source, block in blocks]

    return Gui(
        slug=folder.name,
        title=meta.title,
        order=meta.order,
        description=meta.description,
        path=folder,
        components=components,
        selectable=meta.selectable,
    )


def build_component(
    block: dict[str, Any],
    source: str,
    counters: dict[str, int],
) -> Component:
    """Turn one YAML block into a component instance, children and all."""
    if not isinstance(block, dict):
        raise ZoneError(f"{source}: each component must be a mapping, not {type(block).__name__}")
    name = block.get("component")
    if not name:
        raise ZoneError(f"{source}: missing `component:` — what should render this block?")

    try:
        cls = get_component(name)
    except KeyError as exc:
        raise ZoneError(f"{source}: {exc.args[0]}") from exc

    nested = block.get("components")
    if nested and not cls.accepts_children:
        raise ZoneError(
            f"{source}: component {name!r} takes no nested `components:`. "
            f"Wrap them in a `panel` instead."
        )

    payload = {key: value for key, value in block.items() if key != "components"}
    # A component's own macros, not its parent's: a nested block is expanded
    # when it is built, from what it says itself.
    try:
        macros = checked(payload.get("macros"))
        payload = {
            key: value if key == "macros" else expand(value, macros)
            for key, value in payload.items()
        }
    except MacroError as exc:
        raise ZoneError(f"{source}: component {name!r}: {exc}") from exc
    try:
        config = cls.Config.model_validate(payload)
    except ValidationError as exc:
        raise ZoneError(_component_error(exc, source, cls)) from exc

    children: list[Component] = []
    if cls.accepts_children:
        children = [
            build_component(child, f"{source}.{index}", counters)
            for index, child in enumerate(nested or [])
        ]

    counters[name] = counters.get(name, 0) + 1
    key = slug(config.id) if config.id else f"{slug(name)}{counters[name]}"
    try:
        return cls(key=key, config=config, children=children, source=source)
    except ComponentError:
        raise
    except Exception as exc:  # noqa: BLE001 - reported with its origin
        raise ZoneError(f"{source}: component {name!r} failed to build: {exc}") from exc


def _component_error(exc: ValidationError, source: str, cls: type[Component]) -> str:
    known = ", ".join(sorted(cls.Config.model_fields))
    lines = [f"{source}: component {cls.name!r} is misconfigured:"]
    for item in exc.errors():
        where = ".".join(str(part) for part in item["loc"]) or "(root)"
        lines.append(f"  {where}: {item['msg']}")
    lines.append(f"  keys {cls.name!r} accepts: {known}")
    return "\n".join(lines)
