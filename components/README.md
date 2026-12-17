# components — the vocabulary a screen is written in

A **component** is a reusable piece of screen, written once in Python and then
used any number of times from YAML. Building a screen does not mean opening this
folder: it means picking components and configuring them under
[`../zones/`](../zones/README.md). You come in here to add a new *kind* of thing
a screen can show.

| Component | What it is |
| --- | --- |
| `panel` | A titled box that groups other components. The only container. |
| `value` | One row: label, reading, optional buttons and setpoint. Most of any screen is these. |
| `group` | Several related signals as one pill that expands into a list — twenty error codes, eight interlocks. |
| `grid` | A table of readings: devices down the side, quantities across the top. |
| `tally` | How many channels are in each state, expanding into the per-channel detail. |
| `motor` | A motor: position, setpoint, jog presets, stop, limit switches. |
| `valve` | A valve: state, Open and Close. The smallest one — copy it. |
| `register-tree` | Every module of one device, and every register under it. Built by `laser-panel` twice: from its `modules:` for the Registers button, and from the fixed ModBox table (`laser_panel/modbox.py`, read-only) for the ModBox button. Either is shown in the laser's place, as its modules' headers: a module's rows are fetched, and streamed, only while it is open. |
| `camera` | A live image from a waveform PV. Its frames bypass widgets and SSE entirely: see [`../cameras/`](../cameras/README.md). |
| `laser-panel` | One L4 OPCPA laser. The one bespoke component, and the escape hatch. |

Every setting of every component is documented in its `Config` class, which is
also what produces the error message when a screen misconfigures it. Read the
module docstring first: each one opens with the YAML that uses it.

Every component also takes `macros:` (`macros: {P: L4-OPCPA-NL2}`, then
`pv: $(P):FullPower`). The zone loader expands them before your `Config` sees
the block (`core/macros.py`), so a component never handles a macro, and every
field holds the full name. See [`../zones/README.md`](../zones/README.md).

## Writing a component

Four things, and the rest of the framework never needs to know which component
it is dealing with (the full contract is in
[`../core/components.py`](../core/components.py)):

```python
@register
class Valve(Component):
    name = "valve"                      # what YAML calls it
    Config = Config                     # a pydantic model for its YAML block
    template = "valve/valve.html"       # static markup + widget slots

    def setup(self) -> None:            # declare the live parts
        self.add("state", "pill", [PvId(self.config.pv, Datatype.ENUM_STRING)], self._state)

    def pv_specs(self) -> list[PvSpec]:  # say what each PV *is*
        return [PvSpec(name=self.config.pv, kind="enum", states=STATES, ...)]
```

A folder with an `__init__.py` is a component; importing `components` imports
all of them, which is how they register. There is no list to keep in step.

### The five rules that matter

**1. A widget is a value cell, never a whole row.** Labels, buttons and inputs
are rendered once with the page and never patched, so an SSE update cannot land
in the middle of an operator typing a setpoint or close a panel they just
opened. `self.add(...)` declares the cell; the template puts the label and the
cog around it. A cell the page doesn't draw, because a request of its own draws
it later (the register tree's NV box, which only a write panel holds), takes
`on_demand=True`. The update a stream opens with then leaves it out, and a
change to its PVs still redraws it.

**2. Never decide colour.** Ask `core.render` for a `Readout` and emit the tone
it gives you. The tone layer in `core/static/css/hmi.css` decides what a tone
looks like, and `core/render/severity.py` is the only thing that decides *which*
tone applies — transport loss beats EPICS severity beats a component's own
emphasis. That ordering is why a component cannot paint over an alarm.

**3. Declare every PV you read.** `pv_specs()` is what the simulator invents
values from and what `ioc/generate.py` turns into a real EPICS record. A
component that reads an undeclared PV works against the real network and shows
`<>` for ever anywhere else — found late, and in the worst place.
`tests/test_components.py` fails a component that forgets one.

**4. Say what a setting is for, not what it is.** The field descriptions are the
component's documentation as far as a controls engineer is concerned: they are
what the error message shows. "Which state is good news, and therefore green"
beats "the good state".

**5. Never decide width either.** A reading sits in a fixed field
(`--hmi-value-width`, 7.5rem), not the rest of the row. Two reasons, and both
are about reading a card rather than a line: a one-word state stretched across a
panel reads as emphasis nobody meant, and readings all one width can be scanned
down a column, decimals included. Call `rows.row(...)` and you get this for
free. A cell that genuinely carries more than a reading — two channels with
their own labels — passes `wide=true` and takes the rest of the card; a screen
author can ask for the same with `wide: true` in YAML. Anything you reach for
beyond those two belongs in a review, not in a template.

### Declaring a command

A button that triggers a chain of writes — one press, many records — is one
`PvSpec`:

```python
PvSpec(
    name=cfg.open_pv, kind="int", command=True, value=1,
    effects=((cfg.pv, OPEN),),      # what the press writes
    busy=(cfg.moving_pv,),          # held at 1 while it runs
    busy_seconds=2.0,
)
```

The simulator applies the writes; `ioc/generate.py` renders the same declaration
as a `bo` record whose FLNK fires a `seq` with a delayed release step — and
collapses "one value to many records" into a `dfanout`. Neither of them needs
changing when you add a component.

### Writes and control

Everything your component writes is under control (`core/locks.py`): one tab
at a time may use it, and your component is the unit that is taken and
released, together with everything nested in it and its detail views. You
don't declare control; you declare what you write, and that is your unit:

- PVs your `pv_specs()` marks `writable` or `command`, and
- PVs you declare with `self.writable(pv, rule)`.

A write your component type knows to be harmless — one that changes nothing on
the device, like the register tree's refresh — is declared shared:

```python
self.writable(process_pv(item.pv), WriteRule.integer(min=1, max=1), exclusive=False)
```

That is a decision of the component type, never the default. A screen can
leave a whole component out with `exclusive: false` (the `Exclusive` field type
in `components/common.py`; give your config one if your component writes).

The write controls in `controls.html` handle the rest. A button, preset field
or drop-down whose PV is under control renders `disabled` and follows the
page's `_locks` signal (`lock_gate`). Your template draws its unit's one strip
with `{{ controls.unit_strip(unit) }}` where an operator will look for it — in
the cog with the controls, or under a panel's header. When the strip is not
in the cog, pass `held=unit` to `controls.cog` so the cog itself waits for
control, as the laser panel does; a cog holding the strip must stay openable. `unit` is in every
component's context, and is none for a component that is not a unit.
`tests/test_locks.py` checks that every control on a DEV screen writes a PV
the screen declares.

### Shared pieces

- `components/common.py` — `Readable` (label, pv, units, format, range, alarm,
  demo, actions, setpoint), `Action`, `Setpoint`, and the helpers that turn them
  into `PvSpec`s. Inherit `Readable` and `units:` means the same thing in your
  component as everywhere else.
- `components/templates/readouts.html` — every widget macro: `value_cell`,
  `num_cell`, `pill`, `state_pill`, `detail_list`, `state_list`, `tally_cells`,
  `pair_row`. Declare `macros = "…"` on your class to add one of your own; it is
  searched before these. A macro that takes a `trend` argument is given the
  PV when its widget shows one number with a history, and should draw
  `data-trend="{{ trend }}"` on the cell (`_trend` does it), which makes a
  double-click open that PV's trend. `value_cell` and `num_cell` do.
- `components/templates/rows.html` — `row`, `expandable_row`, `module` (a
  section that collapses under a full-width header), `card_open`, and
  `write_controls`, which builds the cog and its contents from `actions:` and
  `setpoint:` so a component never has to know how `@post` works.
- `components/templates/controls.html` — the buttons, the cog, the setpoint
  field and the drop-down, if you need an arrangement of your own.
