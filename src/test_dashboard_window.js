// Offline chart-window behavior against the actual browser script.
// Run: node src/test_dashboard_window.js
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const element = () => ({addEventListener() {}, querySelectorAll: () => [],
  classList: {toggle() {}}, style: {}, setAttribute() {}});
const elements = new Map();
const context = vm.createContext({URLSearchParams, URL, console,
  location: {search: ''}, window: {LightweightCharts: {}},
  document: {getElementById(id) {
    if (!elements.has(id)) elements.set(id, element());
    return elements.get(id);
  }, querySelectorAll: () => [], addEventListener() {}},
  fetch: () => new Promise(() => {}), // Hold startup; no network or timers.
});
vm.runInContext(fs.readFileSync(__dirname + '/web/lwc_app.js', 'utf8'), context);

async function main() {
  await vm.runInContext(`(async () => {
    timeframeWindows = {'1m': {load_bars: 3, visible_bars: 2},
      '1h': {load_bars: 4, visible_bars: 2}};
    timeframe = '1m'; updateWindowSettings();
    globalThis.initial = [loadedLimits.get('1m'), INITIAL_BARS, loadedLimits.has('1h')];
    let range = {from: 0, to: 2};
    globalThis.urls = [];
    globalThis.dataUpdates = [];
    globalThis.hourlyBoxUpdates = [];
    chart = {timeScale: () => ({getVisibleLogicalRange: () => range,
      setVisibleLogicalRange: value => { range = value; }, options: () => ({rightOffset: 0})})};
    candles = {setData: bars => dataUpdates.push(bars.length), priceScale: () => ({applyOptions() {}})};
    boxes = {setBoxes: () => true}; gaps = boxes;
    hourlyBoxes = {setBoxes: rows => { hourlyBoxUpdates.push(rows.length); return true; }};
    supertrend = {setData() {}, latest: () => null};
    supertrendAi = {setData() {}, setVisible() {}};
    hideCurveHover = renderLegendRows = renderTrendlineList = applySeries = () => {};
    fetch = async url => {
      urls.push(url);
      const query = new URLSearchParams(url.split('?')[1]);
      const limit = Number(query.get('limit'));
      return {ok: true, json: async () => ({timeframe, has_more: limit < 9,
        bars: Array.from({length: limit}, (_, i) => ({time: 100 - limit + i})), trendlines: [],
        hourly_boxes: query.has('include_hourly_boxes') ? [{box_id: 1}] : []})};
    };
    await refreshChart();
    globalThis.firstCount = lastBars.length;
    hourlyBoxesEnabled = true;
    range = {from: -3, to: -1};
    await loadOlderBars(range);
    globalThis.expanded = [lastBars.length, range.from, range.to];
    await refreshChart();
    globalThis.afterRefresh = lastBars.length;
    timeframe = '1h'; updateWindowSettings(); await refreshChart();
    globalThis.hourly = [lastBars.length, INITIAL_BARS];
    timeframe = '1m'; updateWindowSettings(); await refreshChart();
    globalThis.returned = lastBars.length;
    hourlyBoxesEnabled = false;
    await refreshChart();
    fetch = async () => { throw Error('offline fixture failure'); };
    const originalError = console.error; console.error = () => {};
    globalThis.SNRStatus = {setFreshness() {}};
    try { await loadOlderBars({from: -3, to: -1}); }
    finally { console.error = originalError; }
    globalThis.failedLimit = loadedLimits.get('1m');
  })()`, context);
  assert.deepEqual(Array.from(context.initial), [3, 2, false]);
  assert.equal(context.firstCount, 3);
  assert.deepEqual(Array.from(context.expanded), [6, 0, 2]);
  assert.equal(context.afterRefresh, 6);
  assert.deepEqual(Array.from(context.hourly), [4, 2]);
  assert.equal(context.returned, 6);
  assert.equal(context.failedLimit, 6);
  assert.match(context.urls[0], /timeframe=1m&limit=3/);
  assert.doesNotMatch(context.urls[0], /include_hourly_boxes/);
  assert.match(context.urls[3], /timeframe=1h.*include_hourly_boxes=true/);
  assert.deepEqual(Array.from(context.hourlyBoxUpdates), [0, 1, 1, 1, 1, 0]);
  console.log('Dashboard window behavior passed: initial limit, expansion, viewport, refresh, switching, failed retry.');
}
main().catch(error => { console.error(error); process.exitCode = 1; });
