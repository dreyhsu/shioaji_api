// Offline browser-controller checks against the real Dashboard Trend Speed script.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const elements = new Map();
function element(id) {
  if (!elements.has(id)) {
    elements.set(id, {
      hidden: id === 'trend-speed-panel', checked: true, handlers: {}, dataset: {}, parentElement: {},
      addEventListener(name, handler) { this.handlers[name] = handler; },
      getAttribute() { return id === 'trading-chart-tab' ? 'trading-chart-panel' : 'trend-speed-panel'; },
      setAttribute() {}, toggleAttribute() {}, focus() {}, style: {},
    });
  }
  return elements.get(id);
}

const frames = ['15m', '1h', '4h', '1d'].map(timeframe => {
  const button = element('frame-' + timeframe);
  button.dataset = {trendTimeframe: timeframe, visibleBars: '1'};
  return button;
});
element('trend-speed-frames').children = frames;

const document = {hidden: false, getElementById: element, handlers: {},
  addEventListener(name, handler) { this.handlers[name] = handler; }, dispatchEvent() {}};
let timer, range, rangeChanged, renders = 0;
const scale = {
  options: () => ({barSpacing: 6}),
  getVisibleLogicalRange: () => range,
  setVisibleLogicalRange(value) { range = value; },
  subscribeVisibleLogicalRangeChange(handler) { rangeChanged = handler; },
};
const pane = {setStretchFactor() {}, priceScale: () => ({applyOptions() {}})};
const window = {LightweightCharts: {CrosshairMode: {Normal: 0}, createChart() {
  return {
    addSeries: () => ({setData() { renders++; }, createPriceLine() {}, attachPrimitive(primitive) { primitives.push(primitive); }}),
    panes: () => [pane, pane], timeScale: () => scale, subscribeCrosshairMove() {},
  };
}}};
const requests = [], primitives = [];
const context = vm.createContext({
  document, window, AbortController, ResizeObserver: class { observe() {} },
  CustomEvent: class {}, requestAnimationFrame() {},
  setInterval(handler, delay) { assert.equal(delay, 60000); timer = handler; return 1; },
  clearInterval() { timer = null; },
  fetch: (url, options) => new Promise(resolve => requests.push({url, options, resolve})),
});
vm.runInContext(fs.readFileSync(__dirname + '/web/trend_speed_chart.js', 'utf8'), context);

const bar = time => ({time, end: time + 900, open: 10, high: 20, low: 9, close: 15, volume: 3, trend: 13, speed: 4});
const page = bars => ({bars, code: 'TMFR1', recent_days: 30, version: 'saved', recent_from: 29700, has_more: true,
  last_closed_at: 31500});
const response = (status, data) => ({status, ok: status === 200, headers: new Headers({ETag: '"saved"'}), json: async () => data});
const flush = () => new Promise(resolve => setImmediate(resolve));

async function main() {
  const openTrend = element('trend-speed-tab').handlers.click;
  assert.equal(requests.length, 0);
  assert.equal(timer, undefined);
  openTrend();
  assert.equal(element('trading-chart-panel').hidden, true);
  assert.equal(requests.length, 1);
  assert.equal(requests[0].url, '/api/chart/15m-trend-speed');
  requests[0].resolve(response(200, page([bar(29700), bar(30600)])));
  await flush();
  assert.equal(renders, 3);
  assert.match(element('trend-speed-status').textContent, /2 根 15 分鐘 K 棒/);
  assert.equal(element('trend-speed-title').textContent, '微型臺指期 15 分鐘圖');
  assert.equal(range.from, -2);
  // The other timeframes arrive one at a time without touching the chart.
  for (const [i, timeframe] of ['1h', '4h', '1d'].entries()) {
    assert.equal(requests.length, 2 + i);
    assert.equal(requests[1 + i].url, `/api/chart/${timeframe}-trend-speed`);
    requests[1 + i].resolve(response(200, page([bar(29700), bar(30600), bar(31500)])));
    await flush();
  }
  assert.equal(renders, 3);
  // Switching draws at once from memory; the request only revalidates.
  for (const primitive of primitives) {
    primitive.paneViews()[0].renderer().draw({useBitmapCoordinateSpace: draw => draw({context: {}, bitmapSize: {}})});
  }
  const quarterRange = range;
  frames[3].handlers.click();
  assert.equal(renders, 6);
  assert.equal(element('trend-speed-title').textContent, '微型臺指期 日線圖');
  assert.equal(element('trend-speed-night').parentElement.hidden, true);
  assert.equal(requests[4].url, '/api/chart/1d-trend-speed');
  assert.equal(requests[4].options.headers['If-None-Match'], '"saved"');
  frames[0].handlers.click();
  assert.equal(renders, 9);
  assert.equal(requests[4].options.signal.aborted, true);
  assert.deepEqual(range, quarterRange);
  assert.equal(element('trend-speed-night').parentElement.hidden, false);
  requests[5].resolve(response(304));
  await flush();
  requests.splice(1, 5);
  renders = 3;
  element('trend-speed-recent').handlers.click();
  assert.equal(range.from, -3);
  void timer();
  assert.equal(requests[1].options.headers['If-None-Match'], '"saved"');
  requests[1].resolve(response(304));
  await flush();
  assert.equal(renders, 3);

  range = {from: -6, to: 1};
  rangeChanged(range);
  assert.match(requests[2].url, /before=29700$/);
  requests[2].resolve(response(200, page([bar(28800)])));
  await flush();
  assert.equal(renders, 6);
  assert.equal(range.from, -5);
  void timer();
  assert.match(requests[3].url, /since=28800$/);
  const hiddenRange = range;
  element('trend-speed-tab').handlers.keydown({key: 'ArrowLeft', preventDefault() {}});
  assert.equal(element('trend-speed-panel').hidden, true);
  assert.equal(requests[3].options.signal.aborted, true);
  assert.equal(timer, null);
  requests[3].resolve(response(200, page([bar(31500)])));
  await flush();
  assert.equal(renders, 6);
  await window.DashboardChartTabs.refreshTrend();
  assert.equal(requests.length, 4);

  range = null;
  openTrend();
  assert.deepEqual(range, hiddenRange);
  document.hidden = true;
  document.handlers.visibilitychange();
  assert.equal(requests[4].options.signal.aborted, true);
  assert.equal(timer, null);
  console.log('Trend Speed timeframe switching, lazy loading, ETags, paging, viewport, keyboard switching, and hidden-tab aborts passed.');
}
main().catch(error => { console.error(error); process.exitCode = 1; });
