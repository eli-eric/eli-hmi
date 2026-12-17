// OPHMI-54 spike: the trends drawn with ECharts (core/spike.py, trends.js).
//
// Each series carries its own [time, value] pairs, so traces need no common
// x column; ECharts wants the time in milliseconds. The band between a
// trace's minimum and maximum is the usual stacked-area pair, limit lines are
// a markLine and alarm shading a markArea, all on the library's own terms. A
// palette or the data changing is the same call: the whole option, merged.

(() => {
  const LIMITS = { hihi: ['HIHI', 'major'], high: ['HIGH', 'minor'], low: ['LOW', 'minor'], lolo: ['LOLO', 'major'] };
  const TONES = { 1: 'minor', 2: 'major', 3: 'invalid' };
  const GROUP = 'spike';
  const handles = new Set();
  // Whether the page is zoomed. ECharts keeps a zoom as a share of the axis,
  // so an axis moving on with every live tick would slide a zoomed view along
  // with it: while zoomed, each chart's axis is held where it was (`held`).
  // Zooming all the way out or a double-click lets go; choosing a range or a
  // density starts unzoomed.
  let zoomed = false;
  // trends.js, told of every zoom and reset so it can fetch the detail.
  let report = () => {};

  function create(box, chart, theme, onZoom) {
    report = onZoom;
    const plot = echarts.init(box, null, { renderer: 'canvas' });
    // Cursor, tooltip and zoom follow each other across the page.
    plot.group = GROUP;
    echarts.connect(GROUP);
    const handle = { chart, theme, plot, data: null, held: null };
    handles.add(handle);
    // The wheel and the toolbox say a zoom as a share of the axis or as two
    // times; either way it becomes two times. Every chart of the group hears
    // every zoom, and trends.js waits for them to settle.
    plot.on('datazoom', (event) => {
      if (!handle.data) return;
      const zoom = event.batch ? event.batch[0] : event;
      const [start, end] = (handle.held || [handle.data.start, handle.data.end]).map((t) => t * 1000);
      const [from, to] = zoom.startValue != null
        ? [zoom.startValue, zoom.endValue]
        : [start + ((end - start) * zoom.start) / 100, start + ((end - start) * zoom.end) / 100];
      zoomed = from > start + 1 || to < end - 1;
      report(zoomed ? [from / 1000, to / 1000] : null);
      if (!zoomed) followAll();
    });
    plot.getZr().on('dblclick', () => plot.dispatchAction({ type: 'dataZoom', start: 0, end: 100 }));
    plot.setOption(options(handle));
    return handle;
  }

  function followAll() {
    for (const each of handles) {
      if (!each.held) continue;
      each.held = null;
      each.plot.setOption(options(each));
    }
  }

  function options(handle) {
    const { chart, theme, data } = handle;
    const [start, end] = handle.held || (data ? [data.start, data.end] : [null, null]);
    const ms = (t) => t * 1000;
    const pairs = (time, column) => time.map((t, k) => [ms(t), column[k]]);
    const none = { time: [], value: [], minimum: [], maximum: [] };
    const series = [];
    chart.traces.forEach((trace, i) => {
      const t = data ? data.traces[i] : none;
      const colour = theme.series[i];
      const band = { type: 'line', stack: `band-${i}`, symbol: 'none', silent: true, lineStyle: { opacity: 0 } };
      series.push({
        id: `value-${i}`,
        name: trace.label,
        type: 'line',
        symbol: 'none',
        color: colour,
        lineStyle: { width: 2 },
        emphasis: { disabled: true },
        data: pairs(t.time, t.value),
      });
      series.push({ ...band, id: `min-${i}`, data: pairs(t.time, t.minimum) });
      series.push({
        ...band,
        id: `span-${i}`,
        areaStyle: { color: colour, opacity: 0.25 },
        data: t.time.map((x, k) => [ms(x), t.maximum[k] == null ? null : t.maximum[k] - t.minimum[k]]),
      });
    });
    series.push({
      id: 'marks',
      type: 'line',
      data: [],
      silent: true,
      markLine: {
        symbol: 'none',
        silent: true,
        label: { formatter: '{b}', color: theme.text },
        data: Object.entries(chart.limits || {}).map(([name, value]) => ({
          name: `${LIMITS[name][0]} ${format(value, chart.log)}`,
          yAxis: value,
          // Inside the plot: under a high limit's line, over a low one's.
          label: { position: name.startsWith('h') ? 'insideEndBottom' : 'insideEndTop' },
          lineStyle: { color: theme[LIMITS[name][1]], type: [6, 4], width: 1.5 },
        })),
      },
      markArea: {
        silent: true,
        data: (data ? data.alarms : []).map((alarm) => [
          { xAxis: ms(alarm.start), itemStyle: { color: theme[TONES[alarm.severity]], opacity: 0.2 } },
          { xAxis: ms(alarm.end) },
        ]),
      },
    });

    // The y range covers the alarm limits too, so their lines are on the chart.
    const limits = Object.values(chart.limits || {});
    const line = { lineStyle: { color: theme.text } };
    return {
      animation: false,
      textStyle: { fontFamily: theme.font, fontSize: theme.fontSize, color: theme.text },
      // The top row is the legend's on the left and the zoom tools' on the right.
      grid: { left: 64, right: 12, top: 34, bottom: 24 },
      legend: {
        show: chart.traces.length > 1,
        top: 4,
        left: 64,
        data: chart.traces.map((trace) => trace.label),
        textStyle: { color: theme.text },
      },
      tooltip: {
        trigger: 'axis',
        confine: true,
        axisPointer: { type: 'cross', label: { formatter: ({ value, axisDimension }) => axisDimension === 'y' ? format(value, chart.log) : echarts.time.format(value, '{HH}:{mm}:{ss}', false) } },
        backgroundColor: theme.surface,
        borderColor: theme.text,
        textStyle: { color: theme.text, fontFamily: theme.font, fontSize: theme.fontSize },
        formatter: (params) => {
          const rows = params.filter((p) => p.seriesId.startsWith('value-'));
          if (!rows.length) return '';
          const value = (p) => (p.value?.[1] == null ? '–' : format(p.value[1], chart.log));
          return [rows[0].axisValueLabel, ...rows.map((p) => `${p.marker}${p.seriesName} <b>${value(p)}</b>`)].join('<br>');
        },
      },
      toolbox: {
        right: 8,
        top: 4,
        itemSize: 12,
        iconStyle: { borderColor: theme.text },
        // No `restore`: it puts a chart back to its first option, which here
        // is the empty one it was created with. Double-click resets instead.
        feature: { dataZoom: { yAxisIndex: 'none' } },
      },
      dataZoom: [{ type: 'inside', xAxisIndex: 0, filterMode: 'none' }],
      xAxis: {
        type: 'time',
        min: start === null ? null : ms(start),
        max: end === null ? null : ms(end),
        axisLine: line,
        axisTick: line,
        axisLabel: { color: theme.text, hideOverlap: true },
        splitLine: { show: true, lineStyle: { color: theme.grid } },
      },
      yAxis: {
        type: chart.log ? 'log' : 'value',
        scale: true,
        min: ({ min }) => bound(Math.min(min, ...limits), Math.max(min, ...limits), chart.log, -1),
        max: ({ max }) => bound(Math.max(max, ...limits), Math.min(max, ...limits), chart.log, 1),
        axisLine: { show: true, ...line },
        axisTick: { show: true, ...line },
        axisLabel: { color: theme.text, formatter: (v) => format(v, chart.log) },
        splitLine: { lineStyle: { color: theme.grid } },
      },
      series,
    };
  }

  // One end of the y range: past the furthest of data and limits by a little,
  // on a round number. `other` is the opposite end, for the span; `side` -1
  // rounds down, 1 up. Log ranges end on whole decades.
  function bound(value, other, log, side) {
    if (!Number.isFinite(value)) return null;
    if (log) return 10 ** (side < 0 ? Math.floor(Math.log10(value)) : Math.ceil(Math.log10(value)));
    const span = Math.abs(value - other) || Math.abs(value) || 1;
    const step = 10 ** Math.floor(Math.log10(span)) / 2;
    const padded = value + side * span * 0.05;
    return (side < 0 ? Math.floor(padded / step) : Math.ceil(padded / step)) * step;
  }

  function draw(handle, data) {
    if (data.fresh && zoomed) {
      zoomed = false;
      for (const each of handles) each.unzoom = true;
    }
    handle.held = zoomed ? handle.held || [handle.data.start, handle.data.end] : null;
    handle.data = data;
    // Not lazy: ECharts renders before setOption returns, so this is timed.
    handle.plot.setOption(options(handle));
    if (handle.unzoom) {
      // Silent: every chart is drawn fresh in turn, so none needs telling.
      handle.plot.dispatchAction({ type: 'dataZoom', start: 0, end: 100 }, true);
      handle.unzoom = false;
    }
    return Promise.resolve();
  }

  function theme(handle, now) {
    handle.theme = now;
    handle.plot.setOption(options(handle));
  }

  function resize(handle, width, height) {
    handle.plot.resize({ width, height });
  }

  function format(value, log) {
    return log ? value.toExponential(1) : value.toFixed(2);
  }

  window.SpikeAdapter = { create, draw, theme, resize };
})();
