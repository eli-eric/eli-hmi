// A PV's trend, in the screen's trend dialog (core/templates/trend_dialog.html).
//
// A double-click on a number that names its PV (`data-trend`: the page gives
// it to a cell showing one number with a history) opens the dialog with that
// PV's history for the chosen range, from the archiver (/api/history), and
// keeps it going with the samples the screen's own monitor receives
// (/api/trend/stream). The listener is on the document, because an SSE patch
// can replace the cell at any moment and a detail view's cells arrive after
// the page.
//
// uPlot draws it, loaded before this as a classic script. Its colours are
// hmi.css's tokens, read each time the dialog opens, so the goggles palette
// reaches the chart too. A drag zooms in time and holds while live samples
// arrive; once it settles, the archiver is asked for that stretch at full
// detail. A double-click on the chart goes back to the whole range, following
// now. Closing the dialog closes the stream.
//
// The stream opens with the record's alarm limits, drawn as dashed lines with
// their names. The value axis always reaches the nearest limit on each side,
// so the chart shows how far the value is from alarming. A limit beyond that
// is drawn only when the data comes near it.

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

class Trend {
  constructor(dialog) {
    this.dialog = dialog;
    const q = (name) => dialog.querySelector(`[data-trend-${name}]`);
    this.box = q('chart');
    this.titleText = q('title');
    this.pvText = q('pv');
    this.status = q('status');
    this.ranges = [...dialog.querySelectorAll('[data-trend-range]')];
    this.range = Number(this.ranges.find((b) => b.getAttribute('aria-pressed') === 'true')?.dataset.trendRange || 3600);
    this.pv = null;
    this.data = empty();
    this.plot = null;
    this.source = null;
    this.clock = null;
    this.zoom = null; // [min, max] in seconds while zoomed
    this.asked = 0; // which history answer is still wanted
    this.settle = null;
    this.frame = 0;

    document.addEventListener('dblclick', (event) => {
      const cell = event.target.closest?.('[data-trend]');
      if (!cell || this.dialog.contains(cell)) return;
      // A double-click also selects the word under it, which is the number.
      window.getSelection()?.removeAllRanges();
      this.open(cell);
    });
    q('close').addEventListener('click', () => this.dialog.close());
    this.dialog.addEventListener('close', () => this.stop());
    for (const button of this.ranges) {
      button.addEventListener('click', () => this.choose(Number(button.dataset.trendRange)));
    }
    new ResizeObserver(() => this.fit()).observe(this.box);
  }

  open(cell) {
    this.stop();
    this.pv = cell.dataset.trend;
    this.units = cell.querySelector('.units')?.textContent.trim() || '';
    this.decimals = decimalsOf(cell);
    this.titleText.textContent = labelOf(cell) || this.pv;
    this.pvText.textContent = this.pv;
    this.status.textContent = '';
    this.data = empty();
    this.limits = null;
    this.zoom = null;
    if (!this.dialog.open) this.dialog.showModal();
    // Once shown: a closed dialog's box has no size to build the chart at.
    this.build();
    this.load();
    this.follow();
  }

  stop() {
    this.source?.close();
    this.source = null;
    clearInterval(this.clock);
    clearTimeout(this.settle);
    this.asked++;
    this.plot?.destroy();
    this.plot = null;
  }

  choose(range) {
    this.range = range;
    for (const button of this.ranges) {
      button.setAttribute('aria-pressed', String(Number(button.dataset.trendRange) === range));
    }
    this.zoom = null;
    this.load();
  }

  // The range's history. Live samples that arrived while it was on its way
  // are kept after it.
  async load() {
    const asked = ++this.asked;
    const end = now();
    let answer;
    try {
      answer = await history(this.pv, end - this.range, end, this.count());
    } catch (error) {
      if (asked === this.asked) this.status.textContent = error.message;
      return;
    }
    if (asked !== this.asked) return;
    const last = answer.time.length ? answer.time[answer.time.length - 1] : -Infinity;
    const live = this.data;
    for (let i = 0; i < live.time.length; i++) {
      if (live.time[i] > last) push(answer, live.time[i], live.value[i], live.severity[i]);
    }
    this.data = answer;
    this.status.textContent = answer.time.length ? '' : 'Nothing archived in this range.';
    this.redraw();
  }

  // The PV's own samples, from the screen's monitor. EventSource reconnects
  // by itself after a dropped connection; a refusal (signed out, or a PV
  // that no longer has a trend) closes it for good.
  follow() {
    const source = new EventSource(`/api/trend/stream?${new URLSearchParams({ pv: this.pv })}`);
    this.source = source;
    source.addEventListener('limits', (event) => {
      this.limits = JSON.parse(event.data);
      this.redraw();
    });
    source.addEventListener('sample', (event) => {
      const sample = JSON.parse(event.data);
      const { time } = this.data;
      if (time.length && sample.time <= time[time.length - 1]) return;
      push(this.data, sample.time, sample.value, sample.severity);
      if (this.status.dataset.live) this.status.textContent = '';
      delete this.status.dataset.live;
      this.redraw();
    });
    source.addEventListener('error', async () => {
      if (source !== this.source) return;
      if (source.readyState === EventSource.CLOSED && (await signedOut())) {
        window.location.assign(`/login?next=${encodeURIComponent(window.location.pathname)}`);
        return;
      }
      this.status.dataset.live = 'lost';
      this.status.textContent =
        source.readyState === EventSource.CLOSED
          ? 'Live updates refused: this value has no trend any more. Reload the screen.'
          : 'Live updates lost, reconnecting…';
    });
    // The window follows now even while the PV holds still.
    this.clock = setInterval(() => this.redraw(), 1000);
  }

  count() {
    return Math.min(4000, Math.max(200, Math.round(this.box.clientWidth)));
  }

  // The colours, from hmi.css: the canvas is out of CSS's reach.
  theme() {
    const css = getComputedStyle(this.dialog);
    const token = (name) => css.getPropertyValue(name).trim();
    return {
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
  }

  build() {
    const theme = this.theme();
    this.colours = theme;
    // Whole pixels: uPlot reads the size back with /(\d+)px/, so 12.5px is 5px to it.
    const font = `${Math.round(theme.fontSize)}px ${theme.font}`;
    const axis = { stroke: theme.text, font, grid: { stroke: theme.grid, width: 1 }, ticks: { stroke: theme.grid, width: 1 } };
    const shown = (v) => (v == null ? '–' : `${v.toFixed(this.decimals)}${this.units ? ` ${this.units}` : ''}`);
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
          { ...axis, size: 64, values: (u, ticks) => ticks.map((v) => (v == null ? '' : v.toFixed(this.decimals))) },
        ],
        legend: { live: true },
        cursor: { drag: { x: true, y: false } },
        hooks: {
          drawClear: [(u) => this.shade(u)],
          draw: [(u) => this.limitLines(u)],
          setSelect: [(u) => u.select.width > 0 && this.zoomTo(u)],
        },
      },
      [[], [], [], []],
      this.box,
    );
    this.plot.root.querySelectorAll('.u-legend .u-series').forEach((row, i) => {
      if (i > 1) row.style.display = 'none';
    });
    // After uPlot's own double-click, which fits the chart to its data.
    this.plot.over.addEventListener('dblclick', () => {
      this.zoom = null;
      clearTimeout(this.settle);
      this.redraw();
    });
    this.fit();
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

  // One draw per frame, however many samples arrived in it.
  redraw() {
    if (this.frame || !this.plot) return;
    this.frame = requestAnimationFrame(() => {
      this.frame = 0;
      if (!this.plot) return;
      const end = now();
      const start = end - this.range;
      if (this.zoom && this.zoom[1] <= start) this.zoom = null; // the window has moved past it
      trim(this.data, start);
      const { time, value, minimum, maximum } = this.data;
      const [min, max] = this.zoom || [start, end];
      this.plot.batch(() => {
        this.plot.setData([time, value, minimum, maximum], false);
        this.plot.setScale('x', { min, max });
      });
    });
  }

  zoomTo(u) {
    const min = u.posToVal(u.select.left, 'x');
    const max = u.posToVal(u.select.left + u.select.width, 'x');
    this.zoom = [min, max];
    this.redraw();
    clearTimeout(this.settle);
    this.settle = setTimeout(() => this.detail(min, max), ZOOM_SETTLE_MS);
  }

  // The zoomed stretch at full detail, in place of the coarser samples the
  // range had there: zooming out again still has the rest.
  async detail(min, max) {
    const asked = this.asked;
    let answer;
    try {
      answer = await history(this.pv, min, max, this.count());
    } catch (error) {
      this.status.textContent = error.message;
      return;
    }
    if (asked !== this.asked || !answer.time.length) return;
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
    this.redraw();
  }

  // Shaded where the PV was in alarm: a sample's severity holds until the
  // next sample.
  shade(u) {
    const { ctx } = u;
    const { left, top, width, height } = u.bbox;
    const { time, severity } = this.data;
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
        ctx.fillStyle = translucent(this.colours[tone], 0.2);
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
    const px = uPlot.pxRatio;
    const size = Math.round(this.colours.fontSize * px);
    const gap = 3 * px;
    ctx.save();
    ctx.font = `${size}px ${this.colours.font}`;
    ctx.textAlign = 'left';
    ctx.textBaseline = 'middle';
    for (const [name, [label, tone, side]] of Object.entries(LIMITS)) {
      const value = this.limits[name];
      if (value == null) continue;
      const y = Math.round(u.valToPos(value, 'y', true));
      if (y < top || y > top + height) continue;
      ctx.strokeStyle = this.colours[tone];
      ctx.lineWidth = 1.5 * px;
      ctx.setLineDash(tone === 'major' ? [8 * px, 4 * px] : [3 * px, 3 * px]);
      ctx.beginPath();
      ctx.moveTo(left, y);
      ctx.lineTo(left + width, y);
      ctx.stroke();

      const text = `${label} ${value.toFixed(this.decimals)}`;
      const box = { w: ctx.measureText(text).width + 2 * gap, h: size + gap };
      // On its side of the line, unless that is outside the plot.
      let above = side === 'above';
      if (above && y - gap - box.h < top) above = false;
      else if (!above && y + gap + box.h > top + height) above = true;
      const y0 = above ? y - gap - box.h : y + gap;
      const x0 = left + gap;
      ctx.fillStyle = translucent(this.colours.surface, 0.85);
      ctx.fillRect(x0, y0, box.w, box.h);
      ctx.fillStyle = this.colours.text;
      ctx.fillText(text, x0 + gap, y0 + box.h / 2);
    }
    ctx.restore();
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

const dialog = document.querySelector('[data-trend-dialog]');
if (dialog && window.uPlot) new Trend(dialog);
