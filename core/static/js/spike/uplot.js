// OPHMI-54 spike: the trends drawn with uPlot (core/spike.py, trends.js).
//
// uPlot takes one shared x column for every series of a chart, so traces
// sampled at different times are merged with uPlot.join first. It leaves
// `undefined` where a trace has no sample, which uPlot spans, and keeps the
// archiver's `null`, which it draws as a gap. Limit lines and alarm shading
// are not uPlot features: they are drawn on its canvas in hooks.

(() => {
  const LIMITS = { hihi: ['HIHI', 'major'], high: ['HIGH', 'minor'], low: ['LOW', 'minor'], lolo: ['LOLO', 'major'] };
  const TONES = { 1: 'minor', 2: 'major', 3: 'invalid' };
  // uPlot's own time labels are US (11:10am, 12/17/26). Its format table:
  // tick spacing, label, then the label where the year, month, day, hour,
  // minute or second rolls over, and a mode.
  const DAY = 86400;
  const TIME_LABELS = [
    [DAY * 365, '{YYYY}', null, null, null, null, null, null, 1],
    [DAY * 28, '{MMM}', '\n{YYYY}', null, null, null, null, null, 1],
    [DAY, '{D}.{M}.', '\n{YYYY}', null, null, null, null, null, 1],
    [3600, '{HH}:{mm}', '\n{D}.{M}.{YYYY}', null, '\n{D}.{M}.', null, null, null, 1],
    [60, '{HH}:{mm}', '\n{D}.{M}.{YYYY}', null, '\n{D}.{M}.', null, null, null, 1],
    [1, ':{ss}', '\n{D}.{M}.{YYYY} {HH}:{mm}', null, '\n{D}.{M}. {HH}:{mm}', null, '\n{HH}:{mm}', null, 1],
  ];
  const handles = new Set();
  // The page's zoom, one for every chart: [min, max] in seconds, or null to
  // show each chart's whole window. A drag sets it, a double-click clears it,
  // and so does choosing a range or a density. A live tick leaves it alone:
  // uPlot itself would put the x scale back to the data on every setData.
  let zoom = null;
  // trends.js, told of every zoom and reset so it can fetch the detail.
  let report = () => {};

  function create(box, chart, theme, onZoom) {
    report = onZoom;
    const handle = { box, chart, theme, plot: null, data: null, alarms: [], window: null, drawn: null };
    handles.add(handle);
    build(handle);
    return handle;
  }

  function show(handle) {
    const range = zoom || handle.window;
    if (range) handle.plot.setScale('x', { min: range[0], max: range[1] });
  }

  // A palette is part of the options, which uPlot reads once: a new palette
  // is a new plot, given the data and window the old one had.
  function build(handle) {
    if (handle.plot) handle.plot.destroy();
    const empty = [[], ...handle.chart.traces.flatMap(() => [[], [], []])];
    handle.plot = new uPlot(options(handle), handle.data || empty, handle.box);
    // After uPlot's own double-click, which fits this chart to its data.
    handle.plot.over.addEventListener('dblclick', () => {
      zoom = null;
      for (const each of handles) show(each);
      report(null);
    });
    // Each trace's minimum and maximum are series for the band between them,
    // but nothing to read in the legend.
    handle.plot.root.querySelectorAll('.u-legend .u-series').forEach((row, i) => {
      if (i > 0 && i % 3 !== 1) row.style.display = 'none';
    });
    fit(handle, handle.box.clientWidth, handle.box.clientHeight);
    show(handle);
  }

  function options(handle) {
    const { chart, theme } = handle;
    // Whole pixels: uPlot reads the size back with /(\d+)px/, so 12.5px is 5px to it.
    const font = `${Math.round(theme.fontSize)}px ${theme.font}`;
    const axis = { stroke: theme.text, font, grid: { stroke: theme.grid, width: 1 }, ticks: { stroke: theme.grid, width: 1 } };
    const series = [{ label: 'Time', value: '{YYYY}-{MM}-{DD} {HH}:{mm}:{ss}' }];
    const bands = [];
    chart.traces.forEach((trace, i) => {
      const colour = theme.series[i];
      const at = series.length;
      const value = (u, v) => (v == null ? '–' : format(v, chart.log));
      series.push({ label: trace.label, stroke: colour, width: 2, points: { show: false }, value });
      series.push({ label: 'min', stroke: 'transparent', points: { show: false } });
      series.push({ label: 'max', stroke: 'transparent', points: { show: false } });
      bands.push({ series: [at + 2, at + 1], fill: translucent(colour, 0.25) });
    });
    // The y range covers the alarm limits too, so their lines are on the chart.
    const limits = Object.values(chart.limits || {});
    const around = (min, max) => [Math.min(min ?? Infinity, ...limits), Math.max(max ?? -Infinity, ...limits)];
    return {
      width: handle.box.clientWidth,
      height: handle.box.clientHeight,
      series,
      bands,
      scales: {
        y: chart.log
          ? { distr: 3, range: (u, min, max) => uPlot.rangeLog(...around(min, max), 10, true) }
          : { range: (u, min, max) => uPlot.rangeNum(...around(min, max), 0.1, true) },
      },
      axes: [
        { ...axis, size: 44, values: TIME_LABELS },
        { ...axis, size: 64, values: (u, ticks) => ticks.map((v) => (v == null ? '' : format(v, chart.log))) },
      ],
      legend: { live: true },
      cursor: { sync: { key: 'spike' }, drag: { x: true, y: false } },
      hooks: {
        drawClear: [(u) => shade(u, handle)],
        draw: [(u) => limitLines(u, handle), () => handle.drawn?.()],
        // The drag that zooms this chart zooms all of them.
        setSelect: [(u) => u.select.width > 0 && zoomTo(u)],
      },
    };
  }

  function zoomTo(source) {
    const min = source.posToVal(source.select.left, 'x');
    const max = source.posToVal(source.select.left + source.select.width, 'x');
    zoom = [min, max];
    for (const each of handles) if (each.plot !== source) show(each);
    report(zoom);
  }

  function draw(handle, data) {
    // A new range or density, or a zoom the window has moved past: whole window.
    if (data.fresh || (zoom && (zoom[1] <= data.start || zoom[0] >= data.end))) zoom = null;
    handle.alarms = data.alarms;
    handle.window = [data.start, data.end];
    handle.data = uPlot.join(data.traces.map((t) => [t.time, t.value, t.minimum, t.maximum]));
    return new Promise((resolve) => {
      handle.drawn = resolve;
      handle.plot.batch(() => {
        handle.plot.setData(handle.data, false);
        show(handle);
      });
    });
  }

  function shade(u, handle) {
    const { ctx } = u;
    const { left, top, width, height } = u.bbox;
    ctx.save();
    for (const alarm of handle.alarms) {
      const x0 = Math.max(left, u.valToPos(alarm.start, 'x', true));
      const x1 = Math.min(left + width, u.valToPos(alarm.end, 'x', true));
      if (x1 <= x0) continue;
      ctx.fillStyle = translucent(handle.theme[TONES[alarm.severity]], 0.2);
      ctx.fillRect(x0, top, Math.max(uPlot.pxRatio, x1 - x0), height);
    }
    ctx.restore();
  }

  function limitLines(u, handle) {
    const { ctx } = u;
    const { left, top, width, height } = u.bbox;
    const px = uPlot.pxRatio;
    ctx.save();
    ctx.font = `${handle.theme.fontSize * px}px ${handle.theme.font}`;
    ctx.textAlign = 'right';
    ctx.lineWidth = 1.5 * px;
    ctx.setLineDash([6 * px, 4 * px]);
    for (const [name, value] of Object.entries(handle.chart.limits || {})) {
      const y = Math.round(u.valToPos(value, 'y', true));
      if (y < top || y > top + height) continue;
      const [label, tone] = LIMITS[name];
      ctx.strokeStyle = handle.theme[tone];
      ctx.beginPath();
      ctx.moveTo(left, y);
      ctx.lineTo(left + width, y);
      ctx.stroke();
      // Inside the plot: under a high limit's line, over a low one's.
      const high = name.startsWith('h');
      ctx.textBaseline = high ? 'top' : 'bottom';
      ctx.fillStyle = handle.theme.text;
      ctx.fillText(`${label} ${format(value, handle.chart.log)}`, left + width - 4 * px, y + (high ? 3 : -3) * px);
    }
    ctx.restore();
  }

  function theme(handle, now) {
    handle.theme = now;
    build(handle);
  }

  // The legend is uPlot's own HTML under the canvas: the plot gets what it
  // leaves of the box.
  function fit(handle, width, height) {
    const legend = handle.plot.root.querySelector('.u-legend');
    handle.plot.setSize({ width, height: Math.max(80, height - (legend ? legend.offsetHeight : 0)) });
  }

  function resize(handle, width, height) {
    fit(handle, width, height);
  }

  function format(value, log) {
    return log ? value.toExponential(1) : value.toFixed(2);
  }

  function translucent(colour, alpha) {
    const hex = colour.replace('#', '');
    const full = hex.length === 3 ? [...hex].map((c) => c + c).join('') : hex;
    const [r, g, b] = [0, 2, 4].map((at) => parseInt(full.slice(at, at + 2), 16));
    return `rgba(${r}, ${g}, ${b}, ${alpha})`;
  }

  window.SpikeAdapter = { create, draw, theme, resize };
})();
