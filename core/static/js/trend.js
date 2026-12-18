// PV trends: a screen's trend dialog (core/templates/trend_dialog.html) and
// the Data Browser (core/templates/browser.html).
//
// A double-click on a number that names its PV (`data-trend`: the page gives
// it to a cell showing one number with a history) opens the dialog with that
// PV's trend. The listener is on the document, because an SSE patch can
// replace the cell at any moment and a detail view's cells arrive after the
// page. The Data Browser draws a chart for each PV added by its exact name,
// stacked and sharing one time axis.
//
// A chart draws its PV's history for the chosen range, from the archiver
// (/api/history), and keeps it going with the samples the PV hub receives
// (/api/trend/stream, one stream for all of a page's charts). uPlot draws it,
// loaded before this as a classic script. The colours are hmi.css's tokens,
// read again whenever the palette changes, so the goggles palette reaches the
// charts too. A drag zooms every chart in time and holds while live samples
// arrive; once it settles, the archiver is asked for that stretch at full
// detail. A double-click on a chart goes back to the whole range, following
// now. Closing the dialog, or removing a chart, closes its stream.
//
// The stream opens with what each record says about itself: its units and
// precision, for a chart with no screen cell to read them from, and its alarm
// limits, drawn as dashed lines with their names. The value axis always
// reaches the nearest limit on each side, so the chart shows how far the
// value is from alarming. A limit beyond that is drawn only when the data
// comes near it.

// How long a zoom has to stay put before its detail is asked for: a wheel
// zoom is a burst of small ones.
const ZOOM_SETTLE_MS = 250;
const TONES = { 1: 'minor', 2: 'major', 3: 'invalid' };
// The record's alarm limits: the name drawn on each line, its tone, and the
// side of the line the name goes. An outer limit's name is outside it and an
// inner one's inside, so two limits close together keep their names apart.
const LIMITS = {
  hihi: ['HIHI', 'major', 'above'],
  high: ['HIGH', 'minor', 'below'],
  low: ['LOW', 'minor', 'above'],
  lolo: ['LOLO', 'major', 'below'],
};
// uPlot's own time labels are US (11:10am, 12/17/26). Its format table: tick
// spacing, label, then the label where the year, month, day, hour, minute or
// second rolls over, and a mode.
const DAY = 86400;
const TIME_LABELS = [
  [DAY * 365, '{YYYY}', null, null, null, null, null, null, 1],
  [DAY * 28, '{MMM}', '\n{YYYY}', null, null, null, null, null, 1],
  [DAY, '{D}.{M}.', '\n{YYYY}', null, null, null, null, null, 1],
  [3600, '{HH}:{mm}', '\n{D}.{M}.{YYYY}', null, '\n{D}.{M}.', null, null, null, 1],
  [60, '{HH}:{mm}', '\n{D}.{M}.{YYYY}', null, '\n{D}.{M}.', null, null, null, 1],
  [1, ':{ss}', '\n{D}.{M}.{YYYY} {HH}:{mm}', null, '\n{D}.{M}. {HH}:{mm}', null, '\n{HH}:{mm}', null, 1],
];

const now = () => Date.now() / 1000;
const empty = () => ({ time: [], value: [], minimum: [], maximum: [], severity: [] });
let groups = 0;

// One PV's chart: its samples, archived and live, and what its record says
// about itself. Its time range, zoom, colours and stream are its group's.
class TrendChart {
  constructor(group, box, { pv, units = '', decimals = null, status = null }) {
    this.group = group;
    this.box = box;
    this.pv = pv;
    this.units = units;
    this.decimals = decimals; // the screen's, else the record's precision
    this.status = status;
    this.notes = { stream: '', history: '', live: '' };
    this.data = empty();
    this.limits = null;
    this.plot = null;
    this.gone = false;
    this.build();
  }

  // What the record says about itself. The screen's units and decimals, where
  // the chart was opened from one, win: they are what the operator just read.
  record({ units, precision, hihi, high, low, lolo }) {
    this.limits = { hihi, high, low, lolo };
    if (!this.units && units) this.units = units;
    if (this.decimals == null && precision != null) this.decimals = precision;
  }

  // A live sample; whether it was new.
  sample({ time, value, severity }) {
    this.note('live', value == null ? 'No live value' : '');
    const { time: times } = this.data;
    if (times.length && time <= times[times.length - 1]) return false;
    push(this.data, time, value, severity);
    return true;
  }

  // What the chart has to say under its title: the stream's state, the
  // archiver's answer and the live value's, whichever have something.
  note(kind, text) {
    if (this.notes[kind] === text) return;
    this.notes[kind] = text;
    if (this.status) this.status.textContent = Object.values(this.notes).filter(Boolean).join(' · ');
  }

  // The range's history. Live samples that arrived while it was on its way
  // are kept after it.
  async load(start, end) {
    const asked = this.group.asked;
    let answer;
    try {
      answer = await history(this.pv, start, end, this.count());
    } catch (error) {
      if (asked === this.group.asked && !this.gone) this.note('history', error.message);
      return;
    }
    if (asked !== this.group.asked || this.gone) return;
    const last = answer.time.length ? answer.time[answer.time.length - 1] : -Infinity;
    const live = this.data;
    for (let i = 0; i < live.time.length; i++) {
      if (live.time[i] > last) push(answer, live.time[i], live.value[i], live.severity[i]);
    }
    this.data = answer;
    this.note('history', answer.time.length ? '' : 'Nothing archived in this range.');
    this.group.redraw();
  }

  // The zoomed stretch at full detail, in place of the coarser samples the
  // range had there: zooming out again still has the rest.
  async detail(min, max) {
    const asked = this.group.asked;
    let answer;
    try {
      answer = await history(this.pv, min, max, this.count());
    } catch (error) {
      if (!this.gone) this.note('history', error.message);
      return;
    }
    if (asked !== this.group.asked || this.gone || !answer.time.length) return;
    const from = answer.time[0];
    const to = answer.time[answer.time.length - 1];
    const merged = empty();
    const take = (source, i) => {
      for (const name of Object.keys(merged)) merged[name].push(source[name][i]);
    };
    const { time } = this.data;
    let i = 0;
    while (i < time.length && time[i] < from) take(this.data, i++);
    for (let j = 0; j < answer.time.length; j++) take(answer, j);
    while (i < time.length && time[i] <= to) i++;
    while (i < time.length) take(this.data, i++);
    this.data = merged;
    this.group.redraw();
  }

  count() {
    return Math.min(4000, Math.max(200, Math.round(this.box.clientWidth)));
  }

  // A number as the axis, the legend and a limit line write it: with the
  // screen's or the record's decimals, or in powers of ten where those would
  // show nothing (a vacuum gauge's 5e-6) or far too much.
  format(v) {
    if (v == null) return '';
    const size = Math.abs(v);
    if (size !== 0 && (size < 1e-3 || size >= 1e7)) return v.toExponential(2);
    return v.toFixed(this.decimals ?? 3);
  }

  build() {
    const theme = this.group.theme();
    // Whole pixels: uPlot reads the size back with /(\d+)px/, so 12.5px is 5px to it.
    const font = `${Math.round(theme.fontSize)}px ${theme.font}`;
    const axis = { stroke: theme.text, font, grid: { stroke: theme.grid, width: 1 }, ticks: { stroke: theme.grid, width: 1 } };
    const shown = (v) => (v == null ? '–' : `${this.format(v)}${this.units ? ` ${this.units}` : ''}`);
    this.plot = new uPlot(
      {
        width: this.box.clientWidth,
        height: this.box.clientHeight,
        series: [
          { label: 'Time', value: '{YYYY}-{MM}-{DD} {HH}:{mm}:{ss}' },
          { label: this.pv, stroke: theme.line, width: 2, points: { show: false }, value: (u, v) => shown(v) },
          // Where the archiver thinned the data, each point's minimum and
          // maximum: the band between them, and nothing to read in the legend.
          { label: 'min', stroke: 'transparent', points: { show: false } },
          { label: 'max', stroke: 'transparent', points: { show: false } },
        ],
        bands: [{ series: [3, 2], fill: translucent(theme.line, 0.25) }],
        scales: { y: { range: (u, min, max) => this.valueRange(min, max) } },
        axes: [
          { ...axis, size: 44, values: TIME_LABELS },
          // One width for every chart, so stacked charts' plots line up.
          { ...axis, size: 72, values: (u, ticks) => ticks.map((v) => this.format(v)) },
        ],
        legend: { live: true },
        // The group's charts share the cursor: one time, read off every chart.
        cursor: { drag: { x: true, y: false }, sync: { key: this.group.key } },
        hooks: {
          drawClear: [(u) => this.shade(u)],
          draw: [(u) => this.limitLines(u)],
          setSelect: [
            (u) => {
              if (u.select.width <= 0) return;
              this.group.zoomTo(u.posToVal(u.select.left, 'x'), u.posToVal(u.select.left + u.select.width, 'x'));
            },
          ],
        },
      },
      [[], [], [], []],
      this.box,
    );
    this.plot.root.querySelectorAll('.u-legend .u-series').forEach((row, i) => {
      if (i > 1) row.style.display = 'none';
    });
    // After uPlot's own double-click, which fits the chart to its data.
    this.plot.over.addEventListener('dblclick', () => this.group.reset());
    this.fit();
  }

  // Built again in the palette's colours, with the samples it has.
  restyle() {
    this.plot?.destroy();
    this.build();
  }

  // The legend is uPlot's own HTML under the canvas: the plot gets what it
  // leaves of the box.
  fit() {
    if (!this.plot) return;
    const legend = this.plot.root.querySelector('.u-legend');
    this.plot.setSize({
      width: this.box.clientWidth,
      height: Math.max(80, this.box.clientHeight - (legend ? legend.offsetHeight : 0)),
    });
  }

  // The samples from `start` on, shown between `min` and `max`.
  show(min, max, start) {
    trim(this.data, start);
    const { time, value, minimum, maximum } = this.data;
    this.plot.batch(() => {
      this.plot.setData([time, value, minimum, maximum], false);
      this.plot.setScale('x', { min, max });
    });
  }

  destroy() {
    this.gone = true;
    this.plot?.destroy();
    this.plot = null;
  }

  // Shaded where the PV was in alarm: a sample's severity holds until the
  // next sample.
  shade(u) {
    const { ctx } = u;
    const { left, top, width, height } = u.bbox;
    const { time, severity } = this.data;
    const colours = this.group.theme();
    ctx.save();
    for (let i = 0; i < time.length; i++) {
      const tone = TONES[severity[i]];
      if (!tone) continue;
      let j = i;
      while (j + 1 < time.length && severity[j + 1] === severity[i]) j++;
      const end = j + 1 < time.length ? time[j + 1] : now();
      const x0 = Math.max(left, u.valToPos(time[i], 'x', true));
      const x1 = Math.min(left + width, u.valToPos(end, 'x', true));
      if (x1 > x0) {
        ctx.fillStyle = translucent(colours[tone], 0.2);
        ctx.fillRect(x0, top, Math.max(uPlot.pxRatio, x1 - x0), height);
      }
      i = j;
    }
    ctx.restore();
  }

  // The data's range, reaching the nearest limit on each side: the warning
  // limit, or the alarm limit where there is none.
  valueRange(min, max) {
    const { hihi, high, low, lolo } = this.limits || {};
    const values = [min, max, high ?? hihi, low ?? lolo].filter((v) => v != null && Number.isFinite(v));
    if (!values.length) return uPlot.rangeNum(0, 1, 0.1, true);
    return uPlot.rangeNum(Math.min(...values), Math.max(...values), 0.1, true);
  }

  // A dashed line at each limit in the plot, with its name and value, in the
  // limit's tone. Under goggles every alarm is one colour, so the names and
  // the dashes (long for an alarm, short for a warning) tell them apart. The
  // name has the chart's own surface behind it, to stay readable over the trace.
  limitLines(u) {
    if (!this.limits) return;
    const { ctx } = u;
    const { left, top, width, height } = u.bbox;
    const colours = this.group.theme();
    const px = uPlot.pxRatio;
    const size = Math.round(colours.fontSize * px);
    const gap = 3 * px;
    ctx.save();
    ctx.font = `${size}px ${colours.font}`;
    ctx.textAlign = 'left';
    ctx.textBaseline = 'middle';
    const drawn = []; // the name boxes so far, so two never cover each other
    for (const [name, [label, tone, side]] of Object.entries(LIMITS)) {
      const value = this.limits[name];
      if (value == null) continue;
      const y = Math.round(u.valToPos(value, 'y', true));
      if (y < top || y > top + height) continue;
      ctx.strokeStyle = colours[tone];
      ctx.lineWidth = 1.5 * px;
      ctx.setLineDash(tone === 'major' ? [8 * px, 4 * px] : [3 * px, 3 * px]);
      ctx.beginPath();
      ctx.moveTo(left, y);
      ctx.lineTo(left + width, y);
      ctx.stroke();

      const text = `${label} ${this.format(value)}`;
      const box = { w: ctx.measureText(text).width + 2 * gap, h: size + gap };
      // On its side of the line, unless that is outside the plot.
      let above = side === 'above';
      if (above && y - gap - box.h < top) above = false;
      else if (!above && y + gap + box.h > top + height) above = true;
      const y0 = above ? y - gap - box.h : y + gap;
      // Beside a name it would cover, as on a short chart two limits close
      // together can push their names onto the same spot.
      let x0 = left + gap;
      for (const other of drawn) {
        if (y0 < other.y + other.h && other.y < y0 + box.h && x0 < other.x + other.w) x0 = other.x + other.w + gap;
      }
      drawn.push({ x: x0, y: y0, w: box.w, h: box.h });
      ctx.fillStyle = translucent(colours.surface, 0.85);
      ctx.fillRect(x0, y0, box.w, box.h);
      ctx.fillStyle = colours.text;
      ctx.fillText(text, x0 + gap, y0 + box.h / 2);
    }
    ctx.restore();
  }
}

// Charts that share a time range, a zoom, a cursor, the palette's colours and
// one stream: the dialog's one chart, or the Data Browser's stack.
class TrendGroup {
  constructor(root, ranges) {
    this.root = root; // where the colours are read from
    this.key = `trend-${++groups}`;
    this.charts = new Map(); // by PV
    this.ranges = ranges;
    this.range = Number(ranges.find((b) => b.getAttribute('aria-pressed') === 'true')?.dataset.trendRange || 3600);
    this.zoom = null; // [min, max] in seconds while zoomed
    this.asked = 0; // which history answers are still wanted
    this.settle = null;
    this.clock = null;
    this.frame = 0;
    this.source = null;
    this.following = false; // a new stream is on its way
    this.colours = null;
    for (const button of ranges) {
      button.addEventListener('click', () => this.choose(Number(button.dataset.trendRange)));
    }
    // The palette is an attribute on the page's root, set by its own select.
    new MutationObserver(() => this.restyle()).observe(document.documentElement, {
      attributes: true,
      attributeFilter: ['data-palette'],
    });
  }

  // A chart for `pv` in `box`, which must already have its size.
  add(pv, box, options) {
    const chart = new TrendChart(this, box, { pv, ...options });
    this.charts.set(pv, chart);
    const end = now();
    chart.load(end - this.range, end);
    this.refollow();
    return chart;
  }

  remove(pv) {
    this.charts.get(pv)?.destroy();
    this.charts.delete(pv);
    this.refollow();
  }

  clear() {
    for (const chart of this.charts.values()) chart.destroy();
    this.charts.clear();
    this.zoom = null;
    this.asked++;
    clearTimeout(this.settle);
    this.follow();
  }

  // One new stream for however many charts came or went together, as a
  // link's do when the page opens.
  refollow() {
    if (this.following) return;
    this.following = true;
    queueMicrotask(() => {
      this.following = false;
      this.follow();
    });
  }

  // The chosen range as a Data Browser link names it (`24h`).
  get rangeName() {
    return this.ranges.find((b) => b.getAttribute('aria-pressed') === 'true')?.dataset.browserRange;
  }

  choose(range) {
    this.range = range;
    for (const button of this.ranges) {
      button.setAttribute('aria-pressed', String(Number(button.dataset.trendRange) === range));
    }
    this.zoom = null;
    this.asked++;
    const end = now();
    for (const chart of this.charts.values()) chart.load(end - range, end);
  }

  // The charts' PVs' own samples, from the PV hub, on one stream opened anew
  // whenever the PVs change. EventSource reconnects by itself after a dropped
  // connection; a refusal closes it for good.
  follow() {
    this.source?.close();
    this.source = null;
    clearInterval(this.clock);
    this.clock = null;
    if (!this.charts.size) return;
    const query = new URLSearchParams([...this.charts.keys()].map((pv) => ['pv', pv]));
    const source = new EventSource(`/api/trend/stream?${query}`);
    this.source = source;
    source.addEventListener('record', (event) => {
      const record = JSON.parse(event.data);
      this.charts.get(record.pv)?.record(record);
      this.redraw();
    });
    source.addEventListener('sample', (event) => {
      const sample = JSON.parse(event.data);
      this.say('');
      if (this.charts.get(sample.pv)?.sample(sample)) this.redraw();
    });
    source.addEventListener('error', async () => {
      if (source !== this.source) return;
      if (source.readyState === EventSource.CLOSED && (await signedOut())) {
        // With the query: the Data Browser's names its plot.
        const here = window.location.pathname + window.location.search;
        window.location.assign(`/login?next=${encodeURIComponent(here)}`);
        return;
      }
      this.say(
        source.readyState === EventSource.CLOSED
          ? 'Live updates refused. Reload the page.'
          : 'Live updates lost, reconnecting…',
      );
    });
    // The window follows now even while the PVs hold still.
    this.clock = setInterval(() => this.redraw(), 1000);
  }

  say(text) {
    for (const chart of this.charts.values()) chart.note('stream', text);
  }

  // One draw per frame, however many samples arrived in it.
  redraw() {
    if (this.frame) return;
    this.frame = requestAnimationFrame(() => {
      this.frame = 0;
      const end = now();
      const start = end - this.range;
      if (this.zoom && this.zoom[1] <= start) this.zoom = null; // the window has moved past it
      const [min, max] = this.zoom || [start, end];
      for (const chart of this.charts.values()) chart.show(min, max, start);
    });
  }

  zoomTo(min, max) {
    this.zoom = [min, max];
    this.redraw();
    clearTimeout(this.settle);
    this.settle = setTimeout(() => {
      for (const chart of this.charts.values()) chart.detail(min, max);
    }, ZOOM_SETTLE_MS);
  }

  reset() {
    this.zoom = null;
    clearTimeout(this.settle);
    this.redraw();
  }

  fit() {
    for (const chart of this.charts.values()) chart.fit();
  }

  // The colours, from hmi.css: the canvas is out of CSS's reach.
  theme() {
    if (this.colours) return this.colours;
    const css = getComputedStyle(this.root);
    const token = (name) => css.getPropertyValue(name).trim();
    this.colours = {
      line: token('--trend-1'),
      text: token('--color-text'),
      surface: token('--trend-surface'),
      grid: token('--trend-grid'),
      minor: token('--color-warning'),
      major: token('--color-error'),
      invalid: token('--color-invalid'),
      font: css.fontFamily,
      fontSize: parseFloat(css.fontSize),
    };
    return this.colours;
  }

  restyle() {
    this.colours = null;
    for (const chart of this.charts.values()) chart.restyle();
    this.redraw();
  }
}

// The screen's dialog: one chart, for whichever number was double-clicked.
class TrendDialog {
  constructor(dialog) {
    this.dialog = dialog;
    const q = (name) => dialog.querySelector(`[data-trend-${name}]`);
    this.box = q('chart');
    this.titleText = q('title');
    this.pvText = q('pv');
    this.status = q('status');
    this.browser = q('browser');
    this.browserPath = this.browser.getAttribute('href');
    const ranges = [...dialog.querySelectorAll('[data-trend-range]')];
    this.group = new TrendGroup(dialog, ranges);

    document.addEventListener('dblclick', (event) => {
      const cell = event.target.closest?.('[data-trend]');
      if (!cell || this.dialog.contains(cell)) return;
      // A double-click also selects the word under it, which is the number.
      window.getSelection()?.removeAllRanges();
      this.open(cell);
    });
    q('close').addEventListener('click', () => this.dialog.close());
    // After the group's own listener, which presses the button.
    for (const button of ranges) button.addEventListener('click', () => this.link());
    // It opens in a tab of its own; the screen goes back to how it was.
    this.browser.addEventListener('click', () => this.dialog.close());
    this.dialog.addEventListener('close', () => this.group.clear());
    new ResizeObserver(() => this.group.fit()).observe(this.box);
  }

  // The Data Browser with this PV and the chosen range.
  link() {
    this.browser.href = plotLink(this.browserPath, [this.pv], this.group.rangeName);
  }

  open(cell) {
    this.group.clear();
    const pv = cell.dataset.trend;
    this.pv = pv;
    this.link();
    this.titleText.textContent = labelOf(cell) || pv;
    this.pvText.textContent = pv;
    this.status.textContent = '';
    if (!this.dialog.open) this.dialog.showModal();
    // Once shown: a closed dialog's box has no size to build the chart at.
    this.group.add(pv, this.box, {
      units: cell.querySelector('.units')?.textContent.trim() || '',
      decimals: decimalsOf(cell),
      status: this.status,
    });
  }
}

// The Data Browser: a chart for each PV added by its exact name, stacked. The
// page's URL holds the plot (`?pv=A&pv=B&range=24h`): the server draws a
// link's charts, and every change is written back, so a reload or a pasted
// link opens the same plot.
class DataBrowser {
  constructor(root) {
    this.max = Number(root.dataset.maxPvs) || 10;
    this.list = root.querySelector('[data-browser-charts]');
    this.template = root.querySelector('template[data-browser-chart]');
    this.message = root.querySelector('[data-browser-message]');
    this.empty = root.querySelector('[data-browser-empty]');
    const form = root.querySelector('[data-browser-add]');
    this.input = form.elements.pv;
    this.ranges = [...root.querySelectorAll('[data-trend-range]')];
    this.group = new TrendGroup(root, this.ranges);
    form.addEventListener('submit', (event) => {
      event.preventDefault();
      this.add(this.input.value.trim());
    });
    // After the group's own listener, which presses the button.
    for (const button of this.ranges) button.addEventListener('click', () => this.remember());
    for (const chart of this.list.querySelectorAll('[data-browser-shown]')) this.show(chart.dataset.browserShown, chart);
    new ResizeObserver(() => this.group.fit()).observe(this.list);
  }

  // The plot as a link, in place of the page's URL: no new history entry, so
  // Back still leaves the page.
  remember() {
    const link = plotLink(window.location.pathname, [...this.group.charts.keys()], this.group.rangeName);
    window.history.replaceState(null, '', link);
  }

  add(pv) {
    const problem = !pv
      ? 'Type a PV name.'
      : /\s/.test(pv)
        ? `“${pv}” is not a PV name: it has a space in it.`
        : this.group.charts.has(pv)
          ? `${pv} is already shown.`
          : this.group.charts.size >= this.max
            ? `At most ${this.max} PVs at once: remove one first.`
            : '';
    this.message.textContent = problem;
    if (problem) return;
    const chart = this.template.content.firstElementChild.cloneNode(true);
    chart.dataset.browserShown = pv;
    chart.querySelector('[data-browser-pv]').textContent = pv;
    this.list.append(chart);
    this.show(pv, chart);
    this.input.value = '';
    this.remember();
  }

  // A chart's section, in the page already: its chart, and its Remove.
  show(pv, chart) {
    chart.querySelector('[data-browser-remove]').addEventListener('click', () => this.remove(pv, chart));
    this.group.add(pv, chart.querySelector('[data-browser-plot]'), {
      status: chart.querySelector('[data-browser-status]'),
    });
    this.empty.hidden = true;
  }

  remove(pv, chart) {
    this.group.remove(pv);
    chart.remove();
    this.message.textContent = '';
    this.empty.hidden = this.group.charts.size > 0;
    this.remember();
  }
}

async function history(pv, start, end, count) {
  const query = new URLSearchParams({ pv, start, end, count });
  const response = await fetch(`/api/history?${query}`, { headers: { Accept: 'application/json' } });
  const body = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(`History: ${body.error || response.status}`);
  return {
    time: body.time,
    value: body.value,
    minimum: body.minimum,
    maximum: body.maximum,
    severity: body.severity,
  };
}

function push(data, time, value, severity) {
  data.time.push(time);
  data.value.push(value);
  data.minimum.push(null);
  data.maximum.push(null);
  data.severity.push(severity);
}

// Drop what fell out of the window on the left, keeping one sample before it
// so the line still enters from the edge.
function trim(data, start) {
  let cut = 0;
  while (cut + 1 < data.time.length && data.time[cut + 1] < start) cut++;
  if (cut) for (const name of Object.keys(data)) data[name].splice(0, cut);
}

// What the screen calls the number: its row's label, or in a table its row's
// and its column's.
// A Data Browser plot as a link: `path?pv=A&pv=B&range=24h`.
function plotLink(path, pvs, range) {
  // A PV name's colons are fine in a query, and far easier to read.
  const part = (name, value) => `${name}=${encodeURIComponent(value).replace(/%3A/gi, ':')}`;
  const query = [...pvs.map((pv) => part('pv', pv)), range && part('range', range)].filter(Boolean);
  return query.length ? `${path}?${query.join('&')}` : path;
}

function labelOf(cell) {
  const row = cell.closest('.row');
  if (row) return row.querySelector('.label')?.textContent.trim();
  const line = cell.closest('.contents');
  if (!line) return null;
  const column = [...line.children].indexOf(cell) - 1; // after the row's label
  const header = line.parentElement.querySelectorAll(':scope > .col-header')[column];
  return [line.querySelector('.row-label')?.textContent.trim(), header?.textContent.trim()]
    .filter(Boolean)
    .join(' · ');
}

// As many decimals as the screen shows.
function decimalsOf(cell) {
  const text = cell.querySelector('.number')?.textContent.trim() || '';
  const match = /\.(\d+)$/.exec(text);
  return match ? match[1].length : text && /^-?\d+$/.test(text) ? 0 : 3;
}

function translucent(colour, alpha) {
  const hex = colour.replace('#', '');
  const full = hex.length === 3 ? [...hex].map((c) => c + c).join('') : hex;
  const [r, g, b] = [0, 2, 4].map((at) => parseInt(full.slice(at, at + 2), 16));
  return `rgba(${r}, ${g}, ${b}, ${alpha})`;
}

// Signed out, as against a server that is down or a stream it refused: the
// one case the login form is the answer to.
async function signedOut() {
  try {
    const response = await fetch('/api/session', { headers: { Accept: 'application/json' }, cache: 'no-store' });
    return response.status === 401;
  } catch {
    return false;
  }
}

if (window.uPlot) {
  const dialog = document.querySelector('[data-trend-dialog]');
  if (dialog) new TrendDialog(dialog);
  const browser = document.querySelector('[data-browser]');
  if (browser) new DataBrowser(browser);
}
