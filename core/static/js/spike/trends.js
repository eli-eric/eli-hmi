// OPHMI-54 spike: the driver both chart pages share (core/spike.py).
//
// Everything but the drawing: which PVs, which time range, how many points,
// fetching /api/history, live updates, the palette, and the timings the page
// compares. The drawing is the adapter the page loaded before this
// (uplot.js or echarts.js), as `window.SpikeAdapter`:
//
//   create(box, chart, theme, onZoom)
//                                  a handle; draws nothing yet. `onZoom` is
//                                  called with [min, max] in seconds when the
//                                  operator zooms, null when they reset
//   draw(handle, data)             a promise, settled once the chart is drawn
//   theme(handle, theme)           repaint in another palette
//   resize(handle, width, height)
//
// `data` is { start, end, fresh, traces: [{ label, time, value, minimum,
// maximum, severity }], alarms: [{ start, end, severity }] }, times in seconds
// and columns as /api/history sends them. Each library shapes it its own way,
// and how much shaping that takes is part of the comparison.
//
// Live (on unless unticked): every LIVE_SECONDS, each trace asks
// /api/history for what came after its last sample, appends it, drops what
// fell out of the window on the left, and the chart is redrawn whole. So the
// newest point is the archiver's newest sample, not the CA monitor's value a
// screen shows: in DEV the two are different simulations.
//
// Zoom is the library's own: it stretches what is loaded, and then, once the
// operator stops for ZOOM_SETTLE_MS, the archiver is asked for the zoomed
// range alone at the chosen points per trace. That detail replaces the
// window's own coarser samples inside the range and nowhere else, so zooming
// out again still has the rest to show. `fresh` says the range or the density
// was just chosen: the adapter drops any zoom and shows the whole window, and
// the detail goes. A live tick is not fresh: a zoomed view stays where the
// operator put it, live samples still arrive outside it, and a double-click
// goes back to the whole window, following it.

(() => {
  const scriptsReady = performance.now();
  const LIVE_SECONDS = 2;
  // How long a zoom has to stay put before its detail is asked for: a wheel
  // zoom is a burst of small ones.
  const ZOOM_SETTLE_MS = 250;
  const COLUMNS = ['time', 'value', 'minimum', 'maximum', 'severity', 'status'];

  const adapter = window.SpikeAdapter;
  const root = document.querySelector('.spike');
  const { charts } = JSON.parse(document.getElementById('spike-config').textContent);
  const state = {
    range: 3600,
    count: 2000,
    generation: 0,
    live: null,
    busy: false,
    updates: [],
    zoom: null, // [min, max] in seconds while zoomed
    zoomAsked: 0,
    zoomTimer: null,
  };
  const shown = charts.map((chart) => ({
    chart,
    box: root.querySelector(`[data-chart="${chart.id}"]`),
    handle: null,
    answers: [], // the window, per trace
    detail: null, // the zoomed range, per trace, at full density
    start: 0,
    end: 0,
  }));

  // The canvas is out of CSS's reach, so the palette is read from it here and
  // handed to the library: hmi.css (and spike.css) still own every colour.
  function theme() {
    const css = getComputedStyle(root);
    const token = (name) => css.getPropertyValue(name).trim();
    return {
      series: [1, 2, 3, 4].map((n) => token(`--trend-${n}`)),
      text: token('--color-text'),
      grid: token('--trend-grid'),
      surface: token('--trend-surface'),
      minor: token('--color-warning'),
      major: token('--color-error'),
      invalid: token('--color-invalid'),
      font: css.fontFamily,
      fontSize: parseFloat(css.fontSize),
    };
  }

  async function history(pv, start, end, count) {
    const query = new URLSearchParams({ pv, start, end });
    if (count) query.set('count', count);
    const response = await fetch(`/api/history?${query}`);
    const body = await response.json();
    if (!response.ok) throw new Error(`${pv}: ${body.error || response.status}`);
    return body;
  }

  // Shaded where any trace of the chart is in alarm: a sample's severity holds
  // until the next sample. Runs of one severity are merged across traces, so
  // overlaps do not darken, and the worse severity is drawn last, on top.
  function alarms(answers, end) {
    const runs = [];
    for (const { time, severity } of answers) {
      let open = null;
      for (let i = 0; i < time.length; i++) {
        const level = severity[i] || 0;
        if (open && open.severity === level) continue;
        if (open) {
          open.end = time[i];
          runs.push(open);
          open = null;
        }
        if (level) open = { start: time[i], end, severity: level };
      }
      if (open) runs.push(open);
    }
    runs.sort((a, b) => a.severity - b.severity || a.start - b.start);
    const merged = [];
    for (const run of runs) {
      const last = merged[merged.length - 1];
      if (last && last.severity === run.severity && run.start <= last.end) last.end = Math.max(last.end, run.end);
      else merged.push(run);
    }
    return merged;
  }

  // The window's samples with the detail in place of those it covers. Cut at
  // the detail's own first and last sample, not the zoom's edges: an archiver
  // answers with one sample before the range and one after it.
  function withDetail(answer, detail) {
    if (!detail?.time.length) return answer;
    const first = detail.time[0];
    const last = detail.time[detail.time.length - 1];
    const before = answer.time.findIndex((t) => t >= first);
    const after = answer.time.findIndex((t) => t > last);
    const cut = before < 0 ? answer.time.length : before;
    const resume = after < 0 ? answer.time.length : after;
    const next = { ...answer };
    for (const key of COLUMNS) next[key] = answer[key].slice(0, cut).concat(detail[key], answer[key].slice(resume));
    return next;
  }

  function dataOf(one, fresh) {
    const answers = one.answers.map((answer, i) => withDetail(answer, one.detail?.[i]));
    return {
      start: one.start,
      end: one.end,
      fresh,
      traces: answers.map((answer, i) => ({ label: one.chart.traces[i].label, ...answer })),
      alarms: alarms(answers, one.end),
    };
  }

  // Each chart in turn, timed from handing it the data until it is drawn.
  // One redraw at a time: a load, a live tick and a zoom's detail can all
  // arrive together, and a chart must finish one drawing before the next.
  let drawing = Promise.resolve();
  function drawAll(fresh) {
    const run = drawing.then(() => drawEach(fresh));
    drawing = run.catch(() => {});
    return run;
  }

  async function drawEach(fresh) {
    let took = 0;
    let points = 0;
    for (const one of shown) {
      const data = dataOf(one, fresh);
      const started = performance.now();
      await adapter.draw(one.handle, data);
      took += performance.now() - started;
      points += data.traces.reduce((n, trace) => n + trace.time.length, 0);
    }
    fact('points', `${points.toLocaleString('en')} in ${shown.reduce((n, one) => n + one.answers.length, 0)} traces`);
    fact('heap', performance.memory ? `${(performance.memory.usedJSHeapSize / 1048576).toFixed(1)} MB` : 'n/a');
    return took;
  }

  // The adapters call this on every zoom; the detail is asked for once the
  // zoom settles, and dropped at once on a reset.
  function onZoom(range) {
    clearTimeout(state.zoomTimer);
    state.zoomTimer = setTimeout(() => zoomDetail(range), range ? ZOOM_SETTLE_MS : 0);
  }

  async function zoomDetail(range) {
    const generation = state.generation;
    const asked = ++state.zoomAsked;
    state.zoom = range;
    if (!range) {
      for (const one of shown) one.detail = null;
      fact('zoom', 'none');
      await drawAll(false);
      return;
    }
    fact('zoom', `${clock(range[0])}–${clock(range[1])}: …`);
    const started = performance.now();
    let answers;
    try {
      answers = await Promise.all(
        shown.map((one) => Promise.all(one.chart.traces.map((trace) => history(trace.pv, range[0], range[1], state.count)))),
      );
    } catch (error) {
      showError(error.message);
      return;
    }
    // A newer zoom, a reset or a new window overtook this one.
    if (generation !== state.generation || asked !== state.zoomAsked) return;
    const fetched = performance.now() - started;
    shown.forEach((one, i) => (one.detail = answers[i]));
    const drawn = await drawAll(false);
    const points = answers.flat().reduce((n, answer) => n + answer.time.length, 0);
    fact('zoom', `${clock(range[0])}–${clock(range[1])}: ${points.toLocaleString('en')} points, fetch ${ms(fetched)}, draw ${ms(drawn)}`);
  }

  function dropZoom() {
    clearTimeout(state.zoomTimer);
    state.zoomAsked++;
    state.zoom = null;
    for (const one of shown) one.detail = null;
    fact('zoom', 'none');
  }

  async function load() {
    const generation = ++state.generation;
    const end = Date.now() / 1000;
    const start = end - state.range;
    showError('');
    fact('fetch', '…');
    fact('draw', '…');
    const started = performance.now();
    let answers;
    try {
      answers = await Promise.all(
        shown.map((one) => Promise.all(one.chart.traces.map((trace) => history(trace.pv, start, end, state.count)))),
      );
    } catch (error) {
      showError(error.message);
      return;
    }
    if (generation !== state.generation) return; // a newer choice overtook this one
    fact('fetch', ms(performance.now() - started));
    dropZoom();
    shown.forEach((one, i) => Object.assign(one, { answers: answers[i], start, end }));
    fact('draw', ms(await drawAll(true)));
  }

  // What came after each trace's last sample, appended; what fell out of the
  // window on the left, dropped (all but one, so the line still enters it).
  function append(answer, more, start) {
    const last = answer.time.length ? answer.time[answer.time.length - 1] : -Infinity;
    const from = more.time.findIndex((t) => t > last);
    const inside = answer.time.findIndex((t) => t >= start);
    const keep = inside < 0 ? Math.max(0, answer.time.length - 1) : Math.max(0, inside - 1);
    const next = { ...answer };
    for (const key of COLUMNS) next[key] = answer[key].slice(keep).concat(from < 0 ? [] : more[key].slice(from));
    return next;
  }

  async function tick() {
    // Nothing to extend until the window's history is in.
    if (state.busy || shown.some((one) => !one.answers.length)) return;
    state.busy = true;
    const generation = state.generation;
    try {
      const end = Date.now() / 1000;
      const start = end - state.range;
      const answers = await Promise.all(
        shown.map((one) =>
          Promise.all(
            one.answers.map((answer, i) => {
              const last = answer.time.length ? answer.time[answer.time.length - 1] : one.end;
              return last < end ? history(one.chart.traces[i].pv, last, end) : { ...answer, time: [] };
            }),
          ),
        ),
      );
      if (generation !== state.generation) return;
      shown.forEach((one, i) => {
        one.answers = one.answers.map((answer, j) => append(answer, answers[i][j], start));
        Object.assign(one, { start, end });
      });
      // A zoom the window has moved past has nothing left to show.
      if (state.zoom && state.zoom[1] <= start) dropZoom();
      const took = await drawAll(false);
      state.updates.push(took);
      const mean = state.updates.reduce((a, b) => a + b, 0) / state.updates.length;
      fact('update', `${ms(took)}, mean ${ms(mean)} over ${state.updates.length}`);
    } catch (error) {
      showError(error.message);
    } finally {
      state.busy = false;
    }
  }

  function fact(name, text) {
    root.querySelector(`[data-fact="${name}"]`).textContent = text;
  }

  function showError(text) {
    root.querySelector('.spike-error').textContent = text;
  }

  const ms = (value) => `${value < 10 ? value.toFixed(1) : value.toFixed(0)} ms`;
  const clock = (seconds) => {
    const date = new Date(seconds * 1000);
    const time = date.toLocaleTimeString('en-GB');
    return state.range > 86400 ? `${date.getDate()}.${date.getMonth() + 1}. ${time}` : time;
  };

  root.querySelectorAll('[data-range]').forEach((button) =>
    button.addEventListener('click', () => {
      root.querySelectorAll('[data-range]').forEach((b) => b.setAttribute('aria-pressed', String(b === button)));
      state.range = Number(button.dataset.range);
      load();
    }),
  );
  root.querySelector('.spike-count').addEventListener('change', (event) => {
    state.count = Number(event.target.value);
    load();
  });
  function follow(live) {
    clearInterval(state.live);
    state.live = live ? setInterval(tick, LIVE_SECONDS * 1000) : null;
    state.updates = [];
    fact('update', live ? '…' : 'off');
  }
  const liveBox = root.querySelector('.spike-live');
  liveBox.addEventListener('change', () => follow(liveBox.checked));

  // The palette selector rewrites <html data-palette>; the tokens follow it.
  new MutationObserver(() => {
    const now = theme();
    for (const one of shown) adapter.theme(one.handle, now);
  }).observe(document.documentElement, { attributes: true, attributeFilter: ['data-palette'] });

  const resizes = new ResizeObserver((entries) => {
    for (const entry of entries) {
      const one = shown.find((candidate) => candidate.box === entry.target);
      const { width, height } = entry.contentRect;
      if (one?.handle && width && height) adapter.resize(one.handle, width, height);
    }
  });

  fact('ready', ms(scriptsReady));
  const first = theme();
  for (const one of shown) {
    one.handle = adapter.create(one.box, one.chart, first, onZoom);
    resizes.observe(one.box);
  }
  load();
  follow(liveBox.checked);
})();
