'use strict';
// The chart half of the dashboard, on lightweight-charts 5.2.1.
//
// The server sends plain data (/api/chart) and the drawing happens here, making
// pan/zoom a canvas redraw.
//
// Note there is no equivalent of snr_core.session_rangebreaks here, and none is
// needed: lightweight-charts' horizontal scale is a *logical index* scale, so it
// only ever allocates one slot per data point.  TMF's two session gaps per day
// collapse for free.

const LWC = window.LightweightCharts;

let REFRESH_MS = 60000;
let INITIAL_BARS = 120; // ~6 trading days at 19 bars/day; 380 at once is unreadable
const PANE_PRICE = 0;
const PANE_VOLUME = 1;
// Volume shares the price pane, using its own scale at the bottom.
const PANE_STRETCH = [1];

const C = {
  bg: '#1a1c23',
  text: '#e6e8ee',
  muted: '#9aa0ae',
  line: '#2e323d',
  grid: '#23262f',
  up: '#26a69a',
  down: '#ef5350',
};

const params = new URLSearchParams(location.search);
let CODE = params.get('code') || '';
let displayedCode = null;
let boxExitDrawing = null;
let customBoxDrawing = null;
let DAYS = Number(params.get('days')) || 0;
let curveHoverPixels = 8;
let hoverCurves = [];
const TIMEFRAMES = ['1m', '5m', '15m', '1h'];
let timeframe = TIMEFRAMES.includes(params.get('timeframe')) ? params.get('timeframe') : '1h';
let displayedTimeframe = null;
let chartRequest = 0;
let switchingTimeframe = false;
let timeframeWindows = {};
const loadedLimits = new Map();
let hasMoreBars = false;
let loadingOlderBars = false;
let applyingChart = false;

function updateWindowSettings() {
  const settings = timeframeWindows[timeframe];
  INITIAL_BARS = settings.visible_bars;
  if (!loadedLimits.has(timeframe)) loadedLimits.set(timeframe, settings.load_bars);
  document.getElementById('recent').title = `顯示最近 ${INITIAL_BARS} 根 K 棒`;
}

async function loadOlderBars(range) {
  if (!range || range.from >= -2 || !framed || !hasMoreBars || applyingChart
      || switchingTimeframe || loadingOlderBars || draw.kind || draw.drag || boxDrag.hit) return;
  const frame = timeframe;
  const previous = loadedLimits.get(frame);
  if (previous >= 10000) return;
  loadingOlderBars = true;
  loadedLimits.set(frame, Math.min(10000, previous + timeframeWindows[frame].load_bars));
  try {
    await refreshChart();
  } catch (error) {
    loadedLimits.set(frame, previous);
    SNRStatus.setFreshness('較舊 K 棒載入失敗，請再捲動重試', 'bad');
    console.error(error);
  } finally {
    loadingOlderBars = false;
  }
}

let chart = null;
let candles = null;
let boxes = null;
let hourlyBoxes = null;
let hourlyBoxesEnabled = false;
let gaps = null;
let supertrend = null;
let supertrendPriceLabel = null;
let supertrendAi = null;
let supertrendAiEnabled = true;
try { supertrendAiEnabled = localStorage.getItem('dashboard.supertrendAi15m.visible') !== 'false'; } catch (_) {}
let framed = false;
const indicators = new Map(); // name -> { series, spec }
let lastBars = [];
let tradeOrder = null;
let pnlPrimitive = null;
let tradePnlHovered = false;
let tradeLevelScaleKey = null;
const tradePriceLines = { entry: null, stop: null, target: null };
const tradeLevelDrag = { part: null, startY: 0, startPrice: 0, levels: null, moved: false, autoScale: true };

// ---------------------------------------------------------------- formatters
// Every timestamp is a naive Taipei stamp sent as if it were UTC, and the
// library formats UTCTimestamps with getUTC* accessors, so reading them back
// with getUTC* prints the original Taipei wall clock.
const pad2 = (n) => (n < 10 ? '0' + n : String(n));

function utcParts(epochSeconds) {
  const d = new Date(epochSeconds * 1000);
  return {
    year: d.getUTCFullYear(),
    month: d.getUTCMonth() + 1,
    day: d.getUTCDate(),
    hour: d.getUTCHours(),
    minute: d.getUTCMinutes(),
  };
}

// tickMarkType: 0 Year, 1 Month, 2 DayOfMonth, 3 Time, 4 TimeWithSeconds.
function tickMarkFormatter(time, tickMarkType) {
  const t = utcParts(time);
  switch (tickMarkType) {
    case 0:
      return String(t.year);
    case 1:
      return t.month + '月';
    case 2:
      return t.month + '/' + t.day;
    default:
      return pad2(t.hour) + ':' + pad2(t.minute);
  }
}

function crosshairTimeFormatter(time) {
  const t = utcParts(time);
  return t.month + '/' + t.day + ' ' + pad2(t.hour) + ':' + pad2(t.minute);
}

// ---------------------------------------------------------------- chart setup
function initChart() {
  chart = LWC.createChart(document.getElementById('chart'), {
    autoSize: true,
    layout: {
      background: { type: 'solid', color: C.bg },
      textColor: C.muted,
      fontSize: 11,
      fontFamily: '-apple-system, "Helvetica Neue", "PingFang TC", "Noto Sans TC", sans-serif',
      panes: {
        enableResize: true,
        separatorColor: C.line,
        separatorHoverColor: 'rgba(154, 160, 174, 0.25)',
      },
    },
    grid: {
      // The boxes are drawn in the 'bottom' z-bucket, which paints before the
      // grid as well as before the candles -- vertical grid lines would show
      // through all 18 of them.  Faint horizontals are still worth keeping.
      vertLines: { visible: false },
      horzLines: { color: C.grid },
    },
    crosshair: {
      mode: 0, // Normal. The default (Magnet) snaps to OHLC and fights reading a box edge.
      vertLine: { color: C.muted, width: 1, style: 3, labelBackgroundColor: '#2a2d36' },
      horzLine: { color: C.muted, width: 1, style: 3, labelBackgroundColor: '#2a2d36' },
    },
    rightPriceScale: { borderColor: C.line, scaleMargins: { top: 0.08, bottom: 0.25 } },
    timeScale: {
      borderColor: C.line,
      timeVisible: true,
      secondsVisible: false,
      barSpacing: 6,
      minBarSpacing: 0.5,
      rightOffset: 8,
      tickMarkFormatter: tickMarkFormatter,
    },
    localization: {
      locale: 'zh-TW',
      timeFormatter: crosshairTimeFormatter,
      priceFormatter: (price) => price.toFixed(0),
    },
  });

  // Reserve one price pane; volume uses an independent overlay scale.
  while (chart.panes().length < PANE_STRETCH.length) chart.addPane(true);
  const panes = chart.panes();
  for (let i = 0; i < PANE_STRETCH.length; i++) {
    panes[i].setStretchFactor(PANE_STRETCH[i]);
    if (i > 0 && panes[i].setPreserveEmptyPane) panes[i].setPreserveEmptyPane(true);
  }

  candles = chart.addSeries(
    LWC.CandlestickSeries,
    {
      upColor: C.up,
      downColor: C.down,
      borderUpColor: C.up,
      borderDownColor: C.down,
      wickUpColor: C.up,
      wickDownColor: C.down,
      priceFormat: { type: 'price', precision: 0, minMove: 1 },
    },
    PANE_PRICE,
  );

  hourlyBoxes = new BoxesPrimitive({ visible: false, editable: false, labelPrefix: '1h ' });
  candles.attachPrimitive(hourlyBoxes);
  const hourlyBoxesToggle = document.getElementById('hourly-sr-boxes-toggle');
  hourlyBoxesToggle.checked = false;
  hourlyBoxesToggle.addEventListener('change', () => {
    hourlyBoxesEnabled = hourlyBoxesToggle.checked;
    hourlyBoxes.setVisible(hourlyBoxesEnabled);
    if (hourlyBoxesEnabled) refreshChart().catch(error => {
      SNRStatus.setFreshness('1h 支撐／壓力箱載入失敗', 'bad');
      console.error(error);
    });
  });
  boxes = new BoxesPrimitive({ showLabels: true, visible: false });
  candles.attachPrimitive(boxes);
  const boxesToggle = document.getElementById('sr-boxes-toggle');
  boxesToggle.checked = false;
  boxesToggle.addEventListener('change', () => {
    boxes.setVisible(boxesToggle.checked);
  });
  gaps = new BoxesPrimitive({ showLabels: false });
  candles.attachPrimitive(gaps);
  supertrend = new SupertrendPrimitive();
  candles.attachPrimitive(supertrend);
  supertrendAi = new SupertrendPrimitive({ upColor: '#00897b', downColor: '#ff5252', fill: false });
  candles.attachPrimitive(supertrendAi);
  supertrendAi.setVisible(supertrendAiEnabled);
  const aiToggle = document.getElementById('supertrend-ai-toggle');
  aiToggle.checked = supertrendAiEnabled;
  aiToggle.addEventListener('change', () => {
    supertrendAiEnabled = aiToggle.checked;
    try { localStorage.setItem('dashboard.supertrendAi15m.visible', String(supertrendAiEnabled)); } catch (_) {}
    supertrendAi.setVisible(supertrendAiEnabled && displayedTimeframe === '15m');
    document.getElementById('legend-ohlc').textContent = '';
    renderLegendRows();
  });
  pnlPrimitive = new PnlPrimitive();
  candles.attachPrimitive(pnlPrimitive);

  chart.subscribeCrosshairMove(onCrosshairMove);
  customBoxDrawing = window.CustomBoxChart?.attach(chart,candles,document.getElementById('chart'), {
    code:() => displayedCode, timeframe:() => displayedTimeframe, anchor:anchorFromPoint,
    busy:() => switchingTimeframe || Boolean(boxDrag.hit) || Boolean(tradeLevelDrag.part),
    cancelOthers:() => { setDrawing(null); boxExitDrawing?.cancel(); },
  });
  boxExitDrawing = window.BoxExitChart?.attach(chart,candles,document.getElementById('chart'), {
    code:() => displayedCode, timeframe:() => displayedTimeframe, anchor:anchorFromPoint,
    hint:text => { const el=document.getElementById('draw-hint'); el.hidden=!text; el.textContent=text; },
  });
  listenForCurveHover(document.getElementById('chart'));
  chart.timeScale().subscribeVisibleLogicalRangeChange(hideCurveHover);
  chart.timeScale().subscribeVisibleLogicalRangeChange(loadOlderBars);
  listenForBoxEdits(document.getElementById('chart'));
  listenForTradeLevelEdits(document.getElementById('chart'));
  listenForDrawClicks(document.getElementById('chart'));
  chart.subscribeCrosshairMove(onDrawHover);
}

// -------------------------------------------------------- series registry
// /api/chart's series list is deliberately open-ended: a new indicator on the
// server shows up here with no front-end change, as long as its type is known.
const SERIES_TYPES = {
  line: () => LWC.LineSeries,
  histogram: () => LWC.HistogramSeries,
  area: () => LWC.AreaSeries,
  baseline: () => LWC.BaselineSeries,
};

function seriesOptions(spec) {
  const options = {
    priceLineVisible: false,
    lastValueVisible: spec.last_value_visible !== false,
    priceFormat: spec.price_format || { type: 'price', precision: 1, minMove: 0.1 },
    color: spec.color || C.muted,
  };
  if (spec.type === 'histogram') {
    options.base = spec.base === undefined ? 0 : spec.base;
  } else {
    options.lineWidth = spec.line_width || 1;
  }
  if (spec.name === 'volume') {
    options.priceScaleId = 'volume';
    options.priceFormat = { type: 'volume', precision: 0, minMove: 1 };
    options.lastValueVisible = false;
  }
  // Trendlines opt out, so the price zoom fits the candles rather than a line
  // extended far above or below them.
  if (spec.autoscale === false) options.autoscaleInfoProvider = () => null;
  return options;
}

function applySeries(specs) {
  const seen = new Set();
  for (const spec of specs) {
    const factory = SERIES_TYPES[spec.type];
    if (!factory) {
      console.warn('unknown series type', spec.type, 'for', spec.name);
      continue;
    }
    seen.add(spec.name);

    let entry = indicators.get(spec.name);
    if (entry && (entry.spec.type !== spec.type || entry.spec.pane !== spec.pane)) {
      chart.removeSeries(entry.series);
      indicators.delete(spec.name);
      entry = undefined;
    }
    if (!entry) {
      // The API retains its volume-pane metadata; placement is a display choice.
      const pane = spec.name === 'volume' ? PANE_PRICE : (spec.pane === undefined ? PANE_VOLUME : spec.pane);
      entry = { series: chart.addSeries(factory(), seriesOptions(spec), pane), spec: spec };
      indicators.set(spec.name, entry);
    } else {
      entry.series.applyOptions(seriesOptions(spec));
      entry.spec = spec;
    }
    // Histogram items carry the server's candle-direction colour.
    entry.series.setData(spec.data);
    if (spec.name === 'volume') {
      entry.series.priceScale().applyOptions({
        visible: false,
        scaleMargins: { top: 0.78, bottom: 0 },
      });
    }
  }

  for (const [name, entry] of indicators) {
    if (!seen.has(name)) {
      chart.removeSeries(entry.series);
      indicators.delete(name);
    }
  }
}

// ---------------------------------------------------------------- legend
function labelText(value) {
  return String(value).replace(/[&<>"']/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c]));
}

function renderLegendRows() {
  const rows = [
    '<span class="lg"><i style="background:' + C.up + '"></i>' + (CODE || 'TMF') + ' ' + (displayedTimeframe || timeframe) + '</span>',
  ];
  rows.push('<span class="lg"><i style="background:#808080"></i>1h 跳空缺口</span>');
  const trend = supertrend?.latest();
  const trendColor = trend?.direction === 1 ? '#4caf50' : '#ff4054';
  const trendText = Number.isFinite(trend?.value)
    ? (trend.direction === 1 ? '多頭 ' : '空頭 ') + trend.value.toFixed(0) : '暖機中／資料不足';
  rows.push('<span class="lg" title="使用已收定 1 小時 K；小週期於該小時收定後更新"><i style="background:'
    + trendColor + '"></i>Supertrend · 1h · 10 / 3 · ' + trendText + '</span>');
  if (displayedTimeframe === '15m' && supertrendAiEnabled) {
    rows.push('<span class="lg" title="LuxAlgo SuperTrend AI · 已收定 15m · Best"><i style="background:#00897b"></i>SuperTrend AI · 15m</span>');
  }
  for (const [, entry] of indicators) {
    rows.push('<span class="lg"><i style="background:' + (entry.spec.color || C.muted) + '"></i>' + labelText(entry.spec.name === 'volume' ? '成交量' : entry.spec.label) + '</span>');
  }
  document.getElementById('legend-series').innerHTML = rows.join('');
}

function onCrosshairMove(param) {
  const el = document.getElementById('legend-ohlc');
  if (!param || !param.time || !param.seriesData) {
    el.textContent = '';
    return;
  }
  const bar = param.seriesData.get(candles);
  if (!bar) {
    el.textContent = '';
    return;
  }
  const change = bar.close - bar.open;
  const cls = change >= 0 ? 'up' : 'down';
  const volume = indicators.get('volume');
  const volumePoint = volume ? param.seriesData.get(volume.series) : null;
  const volumeText = volumePoint && Number.isFinite(volumePoint.value)
    ? '　成交量 ' + volumePoint.value.toLocaleString('zh-TW', { maximumFractionDigits: 0 })
    : '';
  const trendPoint = supertrend?.pointAt(param.time);
  const trendText = Number.isFinite(trendPoint?.value)
    ? '　ST 1h ' + (trendPoint.direction === 1 ? '多 ' : '空 ') + trendPoint.value.toFixed(0) : '';
  const aiPoint = displayedTimeframe === '15m' && supertrendAiEnabled ? supertrendAi?.pointAt(param.time) : null;
  const aiText = Number.isFinite(aiPoint?.value)
    ? '　ST AI 15m ' + (aiPoint.direction === 1 ? '多 ' : '空 ') + aiPoint.value.toFixed(0) : '';
  el.innerHTML =
    crosshairTimeFormatter(param.time) +
    '　開 ' + bar.open.toFixed(0) +
    ' 高 ' + bar.high.toFixed(0) +
    ' 低 ' + bar.low.toFixed(0) +
    ' 收 ' + bar.close.toFixed(0) +
    ' <b class="' + cls + '">' + (change >= 0 ? '+' : '') + change.toFixed(0) + '</b>' + volumeText + trendText + aiText;
}

// ----------------------------------------------------------- curve identity
function hideCurveHover() {
  document.getElementById('curve-tooltip').hidden = true;
}

function listenForCurveHover(element) {
  element.addEventListener('pointermove', event => {
    const tooltip = document.getElementById('curve-tooltip');
    if (draw.kind || boxDrag.hit || tradeLevelDrag.part || switchingTimeframe || event.buttons) {
      hideCurveHover();
      return;
    }
    const rect = element.getBoundingClientRect();
    const point = {x: event.clientX - rect.left, y: event.clientY - rect.top};
    const logical = chart.timeScale().coordinateToLogical(point.x);
    if (logical === null || point.x < 0 || point.x > chart.timeScale().width() ||
        point.y < 0 || point.y > chart.panes()[PANE_PRICE].getHeight()) {
      hideCurveHover();
      return;
    }
    const closest = CurveHover.hit(hoverCurves, point, {
      logical, tolerance: curveHoverPixels, barSpacing: chart.timeScale().options().barSpacing,
      x: time => chart.timeScale().timeToCoordinate(time),
      y: (curve, price) => curve.series.priceToCoordinate(price),
    });
    if (!closest) { hideCurveHover(); return; }
    const curve = closest.curve;
    tooltip.textContent = `${curve.label || (curve.kind === 'line' ? '直線' : '曲線')} · [${curve.timeframe || '1h'}] · #${curve.id}`;
    tooltip.hidden = false;
    tooltip.style.left = Math.max(0, Math.min(point.x + 14, element.clientWidth - tooltip.offsetWidth - 6)) + 'px';
    tooltip.style.top = Math.max(0, Math.min(point.y + 14, chart.panes()[PANE_PRICE].getHeight() - tooltip.offsetHeight - 6)) + 'px';
  });
  for (const name of ['pointerleave', 'pointerdown', 'pointercancel']) {
    element.addEventListener(name, hideCurveHover, {capture: true, passive: true});
  }
  element.addEventListener('wheel', event => {
    if (event.deltaX || event.deltaY) hideCurveHover();
  }, {passive: true});
  window.addEventListener('resize', hideCurveHover);
}

// ---------------------------------------------------------------- viewport
function frameInitialViewport(barCount) {
  if (!barCount) return;
  const timeScale = chart.timeScale();
  timeScale.setVisibleLogicalRange({
    from: Math.max(-2, barCount - 1 - INITIAL_BARS),
    to: barCount - 1 + timeScale.options().rightOffset,
  });
}

// ---------------------------------------------------------------- trendlines
// Drawing only places anchors; the saved shape comes back from the server as a
// pane-0 series in /api/chart (trendline.line_values), so what is drawn is
// exactly what the monitor alerts on.  Anchors snap to the clicked bar's time:
// the maths is in bar-index space, and bar times are what map back to indices.
//
// Two tools:
//   line  -- 2 clicks = straight line, more = polyline; 完成 / Enter saves.
//   curve -- TradingView's Curve: click start, click end, then move the mouse to
//            bend it toward a control point and click to place it. Enter saves
//            after optional handle/body drags. The control must
//            sit between start and end in time (keeps one value per bar).
const draw = { kind: null, anchors: [], hover: null, preview: null, frame: 0,
  overlayFrame: 0, drag: null, saving: false, revision: 0, sampled: [] };
const TRENDLINE_COLOR = '#f5c542';
const HINTS = {
  line: '畫線模式：點 K 棒放錨點（2 點 = 直線，3+ 點 = 折線），按「完成」或 Enter 儲存 · Esc 取消',
  curve: [
    '曲線模式：點起點',
    '曲線模式：點終點',
    '曲線模式：移動滑鼠拉彎曲線，點一下放置彎曲點（須在起點與終點之間）· Esc 取消',
    '拖曳端點／彎曲點調整形狀，拖曳曲線整體移動 · Enter 儲存 · Esc 取消',
  ],
};

function setDrawing(kind) {
  if (kind) customBoxDrawing?.cancelDrawing();
  if (kind) boxExitDrawing?.cancel();
  hideCurveHover();
  if (kind && (switchingTimeframe || displayedTimeframe !== timeframe
    || !canDraw(kind, timeframe))) return;
  finishCurveDrag(false);
  if (draw.frame) cancelAnimationFrame(draw.frame);
  if (draw.overlayFrame) cancelAnimationFrame(draw.overlayFrame);
  draw.frame = draw.overlayFrame = 0;
  draw.revision++;
  draw.kind = kind;
  draw.anchors = [];
  draw.sampled = [];
  draw.hover = null;
  document.getElementById('curve-draft-handles').replaceChildren();
  document.getElementById('chart').style.cursor = '';
  if (draw.preview) {
    chart.removeSeries(draw.preview);
    draw.preview = null;
  }
  for (const tool of ['line', 'curve']) {
    const button = document.getElementById('draw-' + tool);
    button.classList.toggle('active', kind === tool);
  }
  document.getElementById('draw-done').hidden = true;
  updateHint();
}

function updateHint() {
  const el = document.getElementById('draw-hint');
  el.hidden = !draw.kind;
  if (draw.kind === 'line') el.textContent = HINTS.line;
  else if (draw.kind === 'curve') el.textContent = draw.saving ? '曲線儲存中…' : HINTS.curve[Math.min(draw.anchors.length, 3)];
}

// Mirrors trendline._bezier_at, so the preview is the shape that will be saved.
function bezierAt(p0, p1, p2, x) {
  const a = p0.i - 2 * p1.i + p2.i;
  const b = 2 * (p1.i - p0.i);
  const c = p0.i - x;
  let t = Math.abs(a) < 1e-12 ? -c / b : (-b + Math.sqrt(Math.max(b * b - 4 * a * c, 0))) / (2 * a);
  t = Math.min(Math.max(t, 0), 1);
  return (1 - t) * (1 - t) * p0.price + 2 * (1 - t) * t * p1.price + t * t * p2.price;
}

function barIndex(time) {
  for (let i = lastBars.length - 1; i >= 0; i--) if (lastBars[i].time === time) return i;
  return -1;
}

// [start, control, end] in bar-index form, or null if the control is not
// strictly between start and end.
function curvePoints(anchors) {
  const [start, end, control] = anchors;
  const pts = [start, control, end].map((a) => ({ i: barIndex(a.time), price: a.price, time: a.time }));
  if (pts.some((p) => p.i < 0)) return null;
  if (pts[0].i > pts[2].i) [pts[0], pts[2]] = [pts[2], pts[0]];
  if (!(pts[0].i < pts[1].i && pts[1].i < pts[2].i)) return null;
  return pts;
}

function previewData() {
  if (draw.kind === 'curve') {
    const anchors = draw.anchors.slice();
    if (anchors.length === 2) {
      // Before the control is placed, show the straight chord (TradingView does too).
      anchors.push(draw.hover);
    }
    if (anchors.length === 3 && anchors[2]) {
      const pts = curvePoints(anchors);
      if (pts) {
        const data = [];
        for (let i = pts[0].i; i <= pts[2].i; i++) {
          data.push({ time: lastBars[i].time, value: bezierAt(pts[0], pts[1], pts[2], i) });
        }
        return data;
      }
    }
  }
  return draw.anchors
    .slice()
    .sort((a, b) => a.time - b.time)
    .map((a) => ({ time: a.time, value: a.price }));
}

function renderPreview() {
  if (!draw.preview) {
    draw.preview = chart.addSeries(
      LWC.LineSeries,
      {
        color: TRENDLINE_COLOR,
        lineWidth: 2,
        lineStyle: 2, // dashed until saved
        priceLineVisible: false,
        lastValueVisible: false,
        crosshairMarkerVisible: false,
        pointMarkersVisible: draw.kind === 'line',
        // Kept out of autoscale: a preview that rescaled the axis would move the
        // price under the cursor while you are placing the point.
        autoscaleInfoProvider: () => null,
      },
      PANE_PRICE,
    );
  }
  draw.sampled = previewData();
  draw.preview.setData(draw.sampled);
  if (draw.kind === 'curve' && draw.anchors.length === 3 && !draw.overlayFrame) {
    draw.overlayFrame = requestAnimationFrame(renderCurveHandles);
  }
  document.getElementById('draw-done').hidden = !(draw.kind === 'line' && draw.anchors.length >= 2);
  updateHint();
}

// A pointer-transparent SVG follows the chart's current transforms, including
// price-axis changes and pane resizing (which don't emit time-range events).
function renderCurveHandles() {
  draw.overlayFrame = 0;
  const overlay = document.getElementById('curve-draft-handles');
  overlay.replaceChildren();
  if (draw.kind !== 'curve' || draw.anchors.length !== 3) return;
  overlay.style.width = chart.timeScale().width() + 'px';
  overlay.style.height = chart.panes()[PANE_PRICE].getHeight() + 'px';
  for (const anchor of draw.anchors) {
    const x = chart.timeScale().timeToCoordinate(anchor.time);
    const y = candles.priceToCoordinate(anchor.price);
    if (x === null || y === null) continue;
    const circle = document.createElementNS('http://www.w3.org/2000/svg', 'circle');
    circle.setAttribute('cx', x);
    circle.setAttribute('cy', y);
    circle.setAttribute('r', 5);
    overlay.appendChild(circle);
  }
  draw.overlayFrame = requestAnimationFrame(renderCurveHandles);
}

function curveDraftHit(x, y) {
  if (draw.kind !== 'curve' || draw.anchors.length !== 3 || draw.saving) return null;
  if (x < 0 || x > chart.timeScale().width() || y < 0 || y > chart.panes()[PANE_PRICE].getHeight()) return null;
  let nearest = null, distance = 8;
  draw.anchors.forEach((anchor, index) => {
    const ax = chart.timeScale().timeToCoordinate(anchor.time);
    const ay = candles.priceToCoordinate(anchor.price);
    if (ax === null || ay === null) return;
    const gap = Math.hypot(x - ax, y - ay);
    if (gap <= distance) { nearest = { index }; distance = gap; }
  });
  if (nearest) return nearest;
  const data = draw.sampled;
  const hit = CurveHover.hit([{ id: 0, data }], { x, y }, {
    logical: chart.timeScale().coordinateToLogical(x) - barIndex(data[0].time),
    tolerance: 8, barSpacing: chart.timeScale().options().barSpacing,
    x: time => chart.timeScale().timeToCoordinate(time),
    y: (_curve, price) => candles.priceToCoordinate(price),
  });
  return hit ? { index: null } : null;
}

function moveCurveDraft(x, y) {
  const drag = draw.drag;
  const logical = chart.timeScale().coordinateToLogical(x);
  const price = candles.coordinateToPrice(y);
  if (!drag || logical === null || price === null) return;
  const indices = drag.anchors.map(anchor => barIndex(anchor.time));
  if (indices.some(index => index < 0)) return;
  const clamp = (value, low, high) => Math.max(low, Math.min(high, value));
  const anchors = drag.anchors.map(anchor => ({ ...anchor }));
  if (drag.index === null) {
    const delta = clamp(Math.round(logical - drag.logical), -Math.min(...indices), lastBars.length - 1 - Math.max(...indices));
    const shift = Math.round(price - drag.price);
    anchors.forEach((anchor, i) => { anchor.time = lastBars[indices[i] + delta].time; anchor.price += shift; });
  } else {
    const i = drag.index;
    let low = 0, high = lastBars.length - 1;
    if (i === 2) { low = Math.min(indices[0], indices[1]) + 1; high = Math.max(indices[0], indices[1]) - 1; }
    else if (indices[i] < indices[2]) high = indices[2] - 1;
    else low = indices[2] + 1;
    anchors[i] = { time: lastBars[clamp(Math.round(logical), low, high)].time, price: Math.round(price) };
  }
  draw.anchors = anchors;
  renderPreview();
}

function finishCurveDrag(commit) {
  const drag = draw.drag;
  if (!drag) return;
  draw.drag = null;
  if (!commit) draw.anchors = drag.anchors;
  if (drag.el.hasPointerCapture(drag.pointerId)) drag.el.releasePointerCapture(drag.pointerId);
  chart.applyOptions({ handleScroll: drag.handleScroll, handleScale: drag.handleScale });
  candles.priceScale().applyOptions({ autoScale: drag.autoScale });
  drag.el.style.cursor = '';
  renderPreview();
}

// Clicks come from raw pointer events, not chart.subscribeClick: the library
// swallows a second click that lands within its double-click window (even on a
// different bar), so placing anchors at a normal pace dropped every other one.
// A press that moves more than a few px is a pan, not a click.
function listenForDrawClicks(el) {
  let down = null;
  const position = event => {
    const rect = el.getBoundingClientRect();
    return { x: event.clientX - rect.left, y: event.clientY - rect.top };
  };
  el.addEventListener('pointerdown', event => {
    if (draw.drag) { event.stopPropagation(); event.preventDefault(); return; }
    if (event.button !== 0 || draw.saving) return;
    const { x, y } = position(event);
    const hit = curveDraftHit(x, y);
    if (!hit) return;
    event.stopPropagation();
    event.preventDefault();
    down = null;
    const options = chart.options();
    draw.drag = { ...hit, el, pointerId: event.pointerId,
      anchors: draw.anchors.map(anchor => ({ ...anchor })),
      logical: chart.timeScale().coordinateToLogical(x), price: candles.coordinateToPrice(y),
      autoScale: candles.priceScale().options().autoScale,
      handleScroll: { ...options.handleScroll }, handleScale: { ...options.handleScale } };
    el.setPointerCapture(event.pointerId);
    chart.applyOptions({ handleScroll: false, handleScale: false });
    candles.priceScale().applyOptions({ autoScale: false });
    el.style.cursor = 'grabbing';
  }, true);
  for (const type of ['mousedown', 'touchstart', 'dblclick']) {
    el.addEventListener(type, event => {
      if (draw.drag || (type === 'dblclick' && draw.kind === 'curve' && draw.anchors.length === 3)) event.stopPropagation();
    }, true);
  }
  el.addEventListener('pointermove', event => {
    const { x, y } = position(event);
    if (draw.drag) {
      if (event.pointerId !== draw.drag.pointerId) return;
      event.stopPropagation();
      moveCurveDraft(x, y);
    } else if (draw.kind === 'curve' && draw.anchors.length === 3) {
      el.style.cursor = curveDraftHit(x, y) ? 'grab' : '';
    }
  }, true);
  for (const type of ['pointerup', 'pointercancel', 'lostpointercapture']) {
    el.addEventListener(type, event => {
      if (type !== 'pointerup') down = null;
      if (!draw.drag || event.pointerId !== draw.drag.pointerId) return;
      down = null;
      event.stopPropagation();
      if (type === 'pointerup') {
        const { x, y } = position(event);
        moveCurveDraft(x, y);
      }
      finishCurveDrag(type === 'pointerup');
    }, true);
  }
  el.addEventListener('pointerdown', (event) => {
    down = draw.kind && !draw.saving && event.button === 0 ? { x: event.clientX, y: event.clientY } : null;
  });
  el.addEventListener('pointerup', (event) => {
    if (!down) return;
    const moved = Math.hypot(event.clientX - down.x, event.clientY - down.y);
    down = null;
    if (moved > 4) return;
    const rect = el.getBoundingClientRect();
    onChartClick(anchorFromPoint(event.clientX - rect.left, event.clientY - rect.top));
  });
}

function anchorFromPoint(x, y) {
  if (y < 0 || y > chart.panes()[PANE_PRICE].getHeight()) return null;
  const logical = chart.timeScale().coordinateToLogical(x);
  if (logical === null) return null;
  const index = Math.round(logical);
  if (index < 0 || index >= lastBars.length) return null; // empty space right of the last bar
  const price = candles.coordinateToPrice(y);
  if (price === null) return null;
  return { time: lastBars[index].time, price: Math.round(price) };
}

function anchorFromParam(param) {
  if (!param || !param.point || param.time === undefined) return null;
  if (param.paneIndex !== undefined && param.paneIndex !== PANE_PRICE) return null;
  const price = candles.coordinateToPrice(param.point.y);
  if (price === null) return null;
  return { time: Number(param.time), price: Math.round(price) };
}

function onChartClick(anchor) {
  if (!draw.kind || !anchor || draw.saving) return;

  if (draw.kind === 'curve') {
    if (draw.anchors.length === 3) return;
    if (draw.anchors.length < 2) {
      if (draw.anchors.length === 1 && draw.anchors[0].time === anchor.time) return;
      // Three distinct candle slots are needed for the bend control.
      if (draw.anchors.length === 1 && Math.abs(barIndex(draw.anchors[0].time) - barIndex(anchor.time)) < 2) return;
      draw.anchors.push(anchor);
      renderPreview();
      return;
    }
    if (!curvePoints([draw.anchors[0], draw.anchors[1], anchor])) return; // control out of range
    draw.anchors.push(anchor);
    draw.hover = null;
    renderPreview();
    return;
  }

  // Re-clicking a bar moves that anchor instead of making a vertical segment.
  draw.anchors = draw.anchors.filter((a) => a.time !== anchor.time);
  draw.anchors.push(anchor);
  draw.anchors.sort((a, b) => a.time - b.time);
  renderPreview();
}

function onDrawHover(param) {
  if (draw.kind !== 'curve' || draw.anchors.length !== 2) return;
  const anchor = anchorFromParam(param);
  if (!anchor) return;
  if (draw.hover && draw.hover.time === anchor.time && draw.hover.price === anchor.price) return;
  draw.hover = anchor;
  // setData fires a crosshair move synchronously, so rendering from inside this
  // handler recursed until the stack overflowed.  Defer to the next frame.
  if (!draw.frame) {
    draw.frame = requestAnimationFrame(() => {
      draw.frame = 0;
      if (draw.kind === 'curve' && draw.anchors.length === 2) renderPreview();
    });
  }
}

async function saveDrawing() {
  const enough = draw.kind === 'curve' ? draw.anchors.length === 3 : draw.anchors.length >= 2;
  if (!draw.kind || !enough || draw.saving || draw.drag) return;
  if (draw.kind === 'curve' && !curvePoints(draw.anchors)) return;
  const body = { kind: draw.kind, anchors: draw.anchors, timeframe: displayedTimeframe };
  if (CODE) body.code = CODE;
  const revision = draw.revision;
  draw.saving = true;
  updateHint();
  try {
    const response = await fetch('/api/trendlines', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    if (!response.ok) throw new Error(String(response.status));
    if (draw.revision === revision) setDrawing(null);
    document.dispatchEvent(new Event('trendlines-changed'));
    refresh();
  } catch (error) {
    alert('儲存失敗：' + error.message);
  } finally {
    draw.saving = false;
    updateHint();
  }
}

async function deleteTrendline(id) {
  const accepted = await window.TradingUI.confirm('刪除 #' + id + '？');
  if (!accepted) return;
  const response = await fetch('/api/trendlines/' + id, { method: 'DELETE' });
  if (!response.ok && response.status !== 404) {
    alert('刪除失敗：' + response.status);
    return;
  }
  document.dispatchEvent(new Event('trendlines-changed'));
  refresh();
}

function renderTrendlineList(lines) {
  const el = document.getElementById('trendlines');
  el.innerHTML = lines
    .map((line) => {
      const noun = line.kind === 'curve' ? '曲線' : '趨勢線';
      return (
        '<span class="tl"><i style="background:' + (line.color || TRENDLINE_COLOR) + '"></i>' +
        '[' + (line.timeframe || '1h') + '] ' + labelText(line.label || noun + ' #' + line.id) +
        (line.kind === 'curve' ? '' : ' <small>(' + line.anchors.length + ' 點)</small>') +
        '<button type="button" data-id="' + line.id + '" title="刪除">✕</button></span>'
      );
    })
    .join('');
}

document.getElementById('trendlines').addEventListener('click', (event) => {
  const button = event.target.closest('button[data-id]');
  if (button) deleteTrendline(Number(button.dataset.id));
});
for (const tool of ['line', 'curve']) {
  document.getElementById('draw-' + tool).addEventListener('click', () => {
    setDrawing(draw.kind === tool ? null : tool);
  });
}
document.getElementById('draw-done').addEventListener('click', saveDrawing);
document.addEventListener('keydown', (event) => {
  if (!draw.kind) return;
  if (globalThis.window?.DashboardChartTabs?.tradingVisible() === false || event.target?.closest('[role="tab"]')) return;
  if (event.target?.closest('input, textarea, select, [contenteditable]:not([contenteditable="false"])')) return;
  if (event.key === 'Escape') { event.preventDefault(); setDrawing(null); }
  else if (event.key === 'Enter') { event.preventDefault(); if (!event.repeat) saveDrawing(); }
});

// ---------------------------------------------------------------- box edits
// The live support and resistance boxes can be reshaped by hand: drag the top
// or bottom edge to move just that edge, drag the body to move the whole box,
// double-click an edited box to reset it.  The edit is saved per box
// (/api/boxes/override) and the monitor recomputes the box from it, so the
// alerts follow the edges you set, not the computed ones.
//
// Listeners are on the capture phase so a press on a box never reaches the
// library: otherwise the same drag would also pan the chart.
const MIN_BOX_HEIGHT = 1;
const boxDrag = { hit: null, startY: 0, startTop: 0, startBottom: 0, moved: false, autoScale: true };

function boxHitAt(el, event) {
  if (customBoxDrawing?.isDrawing()) return null;
  if (draw.kind) return null; // drawing a trendline owns the clicks
  const rect = el.getBoundingClientRect();
  const x = event.clientX - rect.left;
  const y = event.clientY - rect.top;
  const pane = chart.panes()[PANE_PRICE];
  if (y < 0 || y > pane.getHeight()) return null;
  const paneWidth = chart.timeScale().width();
  if (x < 0 || x > paneWidth) return null; // the price axis
  return boxes.hitTest(x, y, paneWidth);
}

function boxCursor(hit) {
  if (!hit) return '';
  return hit.part === 'body' ? 'grab' : 'ns-resize';
}

function listenForBoxEdits(el) {
  el.addEventListener(
    'pointerdown',
    (event) => {
      if (event.button !== 0) return;
      if (tradeLineHit(el, event)) return;
      const hit = boxHitAt(el, event);
      if (!hit) return;
      event.stopPropagation();
      event.preventDefault();
      el.setPointerCapture(event.pointerId);
      boxDrag.hit = hit;
      boxDrag.startY = event.clientY;
      boxDrag.startTop = hit.box.top;
      boxDrag.startBottom = hit.box.bottom;
      boxDrag.moved = false;
      // Freeze the price axis: the live boxes vote in autoscale, so without this
      // the scale would rescale under the cursor while the edge moves.
      const scale = candles.priceScale();
      boxDrag.autoScale = scale.options().autoScale;
      scale.applyOptions({ autoScale: false });
      el.style.cursor = hit.part === 'body' ? 'grabbing' : 'ns-resize';
    },
    true,
  );

  // The library listens for mouse/touch events, not pointer events, so those
  // have to be stopped as well while a box is under the press.
  for (const type of ['mousedown', 'touchstart']) {
    el.addEventListener(
      type,
      (event) => {
        if (boxDrag.hit) event.stopPropagation();
      },
      true,
    );
  }

  el.addEventListener(
    'pointermove',
    (event) => {
      if (!boxDrag.hit) {
        if (event.buttons === 0) el.style.cursor = boxCursor(boxHitAt(el, event));
        return;
      }
      event.stopPropagation();
      const rect = el.getBoundingClientRect();
      const price = candles.coordinateToPrice(event.clientY - rect.top);
      const startPrice = candles.coordinateToPrice(boxDrag.startY - rect.top);
      if (price === null || startPrice === null) return;
      const delta = Math.round(price - startPrice);
      if (Math.abs(event.clientY - boxDrag.startY) > 2) boxDrag.moved = true;

      let top = boxDrag.startTop;
      let bottom = boxDrag.startBottom;
      if (boxDrag.hit.part === 'top') top = Math.max(Math.round(top + delta), bottom + MIN_BOX_HEIGHT);
      else if (boxDrag.hit.part === 'bottom') bottom = Math.min(Math.round(bottom + delta), top - MIN_BOX_HEIGHT);
      else {
        top = Math.round(top + delta);
        bottom = Math.round(bottom + delta);
      }
      boxes.previewEdges(boxDrag.hit.box, top, bottom);
    },
    true,
  );

  const finish = (event, commit) => {
    if (!boxDrag.hit) return;
    event.stopPropagation();
    const { box } = boxDrag.hit;
    const changed = box.top !== boxDrag.startTop || box.bottom !== boxDrag.startBottom;
    const start = { top: boxDrag.startTop, bottom: boxDrag.startBottom };
    boxDrag.hit = null;
    el.style.cursor = '';
    candles.priceScale().applyOptions({ autoScale: boxDrag.autoScale });
    if (commit && changed) {
      saveBoxEdit(box, start);
    } else {
      box.top = start.top;
      box.bottom = start.bottom;
      boxes.endPreview();
    }
  };
  el.addEventListener('pointerup', (event) => finish(event, true), true);
  el.addEventListener('pointercancel', (event) => finish(event, false), true);
  document.addEventListener('keydown', (event) => {
    if (event.key === 'Escape' && boxDrag.hit) finish(event, false);
  });

  el.addEventListener(
    'dblclick',
    (event) => {
      const hit = boxHitAt(el, event);
      if (!hit) return;
      event.stopPropagation();
      event.preventDefault();
      if (hit.box.adjusted) resetBoxEdit(hit.box);
    },
    true,
  );
}

function clearTradePriceLines() {
  for (const key of ['entry', 'stop', 'target']) {
    if (tradePriceLines[key]) candles.removePriceLine(tradePriceLines[key]);
    tradePriceLines[key] = null;
  }
}

function tradeLevelAutoscaleInfo(original) {
  const info = original();
  if (!info || !tradeOrder) return info;
  const levels = [tradeOrder.stop_price, tradeOrder.target_price, tradeOrder.curve_price]
    .filter((value) => value !== null && value !== undefined)
    .map(Number).filter(Number.isFinite);
  const entry = Number(tradeOrder.avg_fill_price || tradeOrder.price);
  if (Number.isFinite(entry) && entry > 0) levels.push(entry);
  const fibonacci = window.CoreFibonacci?.model(tradeOrder);
  if (fibonacci) levels.push(fibonacci.extreme);
  const box = window.BoxExitChart?.model(tradeOrder);
  if (box) levels.push(box.top,box.bottom,box.price);
  if (!levels.length) return info;
  return {
    ...info,
    priceRange: {
      minValue: Math.min(info.priceRange.minValue, ...levels),
      maxValue: Math.max(info.priceRange.maxValue, ...levels),
    },
  };
}

function setTradeOrder(order) {
  if (order?.broker_octype === 'Cover') order = null;
  const hasOpenFill = order && Number(order.filled_quantity) > Number(order.exit_filled_quantity);
  const hasLimitPreview = order && Number(order.active) && order.price_type === 'LMT'
    && Number(order.price) > 0 && Number(order.atr) > 0;
  const next = order && (hasOpenFill || hasLimitPreview)
    ? order
    : null;
  const changed = !tradeOrder || !next || tradeOrder.id !== next.id;
  const scaleKey = next
    ? [next.id, next.filled_quantity, next.exit_filled_quantity, next.price, next.avg_fill_price, next.stop_price, next.target_price, next.curve_price, next.position_role, next.profit_lock_peak_points, JSON.stringify(next.box_exit)].join('|')
    : null;
  const scaleChanged = scaleKey !== tradeLevelScaleKey;
  if (changed) clearTradePriceLines();
  tradeOrder = next;
  boxExitDrawing?.setOrder(next);
  tradePnlHovered = pnlPrimitive?.setOrder(next) ?? false;
  if (candles && scaleChanged) {
    candles.applyOptions({ autoscaleInfoProvider: tradeLevelAutoscaleInfo });
    tradeLevelScaleKey = scaleKey;
  }
  if (!tradeOrder) {
    const range = document.getElementById('trade-chart-range');
    if (range) {
      range.textContent = order ? `${order.contract_code} · ${order.risk_status || '此單無可顯示的持倉或限價預覽'}` : '選取右側委託／部位，在圖表查看進場、停損與停利價位。';
      range.classList.remove('held', 'pending');
    }
    return;
  }
  const entry = Number(tradeOrder.avg_fill_price || tradeOrder.price);
  let stop = tradeOrder.stop_price === null ? null : Number(tradeOrder.stop_price);
  let target = tradeOrder.target_price === null ? null : Number(tradeOrder.target_price);
  if (Number(tradeOrder.filled_quantity) === 0 && tradeOrder.price_type !== 'LMT') return;
  if (stop === null && entry && Number(tradeOrder.atr) > 0) {
    const direction = tradeOrder.action === 'Buy' ? 1 : -1;
    stop = entry - direction * (tradeOrder.stop_atr_multiplier ?? 0.5) * Number(tradeOrder.atr);
    target = entry + direction * (tradeOrder.target_atr_multiplier ?? 2) * Number(tradeOrder.atr);
  }
  if (tradeOrder.take_profit_mode === 'box') target = null;
  const specs = {
    entry: {
      price: entry,
      color: '#f5c542',
      title: Number(tradeOrder.filled_quantity) > 0 ? '成交均價' : '未成交委託價',
      lineStyle: Number(tradeOrder.filled_quantity) > 0 ? 0 : 2,
    },
    stop: { price: stop, color: '#ef5350', title: '停損' },
    target: {
      price: Number(tradeOrder.curve_id) ? (tradeOrder.curve_price == null ? null : Number(tradeOrder.curve_price)) : target,
      color: '#26a69a', title: Number(tradeOrder.curve_id) ? '移動停利' : '停利',
    },
  };
  const filled = Number(tradeOrder.filled_quantity) > 0;
  const range = document.getElementById('trade-chart-range');
  if (range) {
    const basis = filled ? `持倉 ${tradeOrder.filled_quantity - Number(tradeOrder.exit_filled_quantity || 0)}/${tradeOrder.quantity} 口 · 成交均價` : '限價委託預覽 · 尚未成交';
    const curvePrice = tradeOrder.curve_price;
    const boxModel = window.BoxExitChart?.model(tradeOrder);
    const targetText = tradeOrder.take_profit_mode === 'box'
      ? `箱體回測 ${boxModel?.retest_percent ?? '—'}% · 界線 ${boxModel?.price ?? '待畫箱體'}`
      : Number(tradeOrder.curve_id)
      ? `${tradeOrder.curve_timeframe || ''} 曲線停利 ${curvePrice === null || curvePrice === undefined ? '—' : Number(curvePrice).toLocaleString('en-US')}（1m 收盤穿越）`
      : `停利 ${target === null ? '—' : Number(target).toLocaleString('en-US')}`;
    range.textContent = `${tradeOrder.contract_code} ${tradeOrder.action === 'Buy' ? '多單' : '空單'} · ${basis} ${entry.toLocaleString('en-US')} · 停損 ${stop === null ? '—' : Number(stop).toLocaleString('en-US')} · ${targetText}`;
    range.classList.toggle('held', filled);
    range.classList.toggle('pending', !filled);
  }
  for (const key of ['entry', 'stop', 'target']) {
    const spec = specs[key];
    if (spec.price === null || !Number.isFinite(spec.price)) {
      if (tradePriceLines[key]) candles.removePriceLine(tradePriceLines[key]);
      tradePriceLines[key] = null;
      continue;
    }
    if (!tradePriceLines[key]) {
      tradePriceLines[key] = candles.createPriceLine({
        price: spec.price, color: spec.color, lineWidth: 2, lineStyle: spec.lineStyle ?? 2,
        lineVisible: tradePnlHovered, axisLabelVisible: tradePnlHovered, title: '',
      });
    } else {
      tradePriceLines[key].applyOptions({ price: spec.price, title: '', lineStyle: spec.lineStyle ?? 2,
        lineVisible: tradePnlHovered, axisLabelVisible: tradePnlHovered });
    }
  }
}

function setTradeHoverVisibility(hovered) {
  if (hovered === tradePnlHovered) return;
  tradePnlHovered = hovered;
  for (const line of Object.values(tradePriceLines)) {
    line?.applyOptions({ lineVisible: hovered, axisLabelVisible: hovered });
  }
}

function tradeLineHit(el, event) {
  if (!tradeOrder?.risk_editable || draw.kind || boxDrag.hit) return null;
  const rect = el.getBoundingClientRect();
  const y = event.clientY - rect.top;
  if (y < 0 || y > chart.panes()[PANE_PRICE].getHeight()) return null;
  if (event.clientX - rect.left > chart.timeScale().width()) return null;
  const x = event.clientX - rect.left;
  if (x < chart.timeScale().width() * 0.65 || x > chart.timeScale().width() - 6) return null;
  for (const key of ['stop', 'target']) {
    if (key === 'target' && tradeOrder.curve_id) continue;
    const line = tradePriceLines[key];
    if (!line) continue;
    const coordinate = candles.priceToCoordinate(line.options().price);
    if (coordinate !== null && Math.abs(y - coordinate) <= 7) return key;
  }
  return null;
}

function listenForTradeLevelEdits(el) {
  el.addEventListener('pointerdown', (event) => {
    if (event.button !== 0 || !tradeOrder) return;
    const part = tradeLineHit(el, event);
    if (!part) return;
    event.stopPropagation();
    event.preventDefault();
    el.setPointerCapture(event.pointerId);
    tradeLevelDrag.part = part;
    setTradeHoverVisibility(pnlPrimitive?.setDragging(true) ?? false);
    tradeLevelDrag.startY = event.clientY;
    tradeLevelDrag.startPrice = candles.priceToCoordinate(tradePriceLines[part].options().price) === null
      ? null
      : tradePriceLines[part].options().price;
    tradeLevelDrag.levels = {
      stop: tradePriceLines.stop ? tradePriceLines.stop.options().price : null,
      target: tradePriceLines.target ? tradePriceLines.target.options().price : null,
    };
    tradeLevelDrag.moved = false;
    const scale = candles.priceScale();
    tradeLevelDrag.autoScale = scale.options().autoScale;
    scale.applyOptions({ autoScale: false });
    el.style.cursor = 'ns-resize';
  }, true);

  el.addEventListener('pointermove', (event) => {
    const rect = el.getBoundingClientRect();
    setTradeHoverVisibility(pnlPrimitive?.setPointer({ x: event.clientX - rect.left, y: event.clientY - rect.top }) ?? false);
    if (!tradeLevelDrag.part) {
      if (event.buttons === 0) el.style.cursor = tradeLineHit(el, event) ? 'ns-resize' : '';
      return;
    }
    event.stopPropagation();
    const price = candles.coordinateToPrice(event.clientY - rect.top);
    if (price === null) return;
    const tick = Number(tradeOrder.contract_tick) || 1;
    const part = tradeLevelDrag.part;
    const value = Math.max(tick, Math.round(price / tick) * tick);
    tradePriceLines[part].applyOptions({ price: value });
    tradeLevelDrag.levels[part] = value;
    if (Math.abs(event.clientY - tradeLevelDrag.startY) > 2) tradeLevelDrag.moved = true;
    window.TradingUI?.updateRiskDraft(tradeOrder.id, { [part + '_price']: value });
  }, true);

  const finish = (event) => {
    if (!tradeLevelDrag.part) return;
    event.stopPropagation();
    tradeLevelDrag.part = null;
    if (event.pointerType === 'touch') pnlPrimitive?.setPointer(null);
    setTradeHoverVisibility(pnlPrimitive?.setDragging(false) ?? false);
    el.style.cursor = '';
    if (el.hasPointerCapture(event.pointerId)) el.releasePointerCapture(event.pointerId);
    candles.priceScale().applyOptions({ autoScale: tradeLevelDrag.autoScale });
  };
  el.addEventListener('pointerup', finish, true);
  el.addEventListener('pointerleave', () => {
    setTradeHoverVisibility(pnlPrimitive?.setPointer(null) ?? false);
  });
  el.addEventListener('pointercancel', (event) => {
    if (tradeOrder && tradeLevelDrag.part) {
      window.TradingUI?.updateRiskDraft(tradeOrder.id, { [tradeLevelDrag.part + '_price']: tradeLevelDrag.startPrice });
    }
    finish(event);
  }, true);
}

async function selectChartCode(code) {
  const wasHidden = window.DashboardChartTabs?.tradingVisible() === false;
  window.DashboardChartTabs?.showTrading(false);
  if (code && displayedCode === code) {
    if (wasHidden) await refreshChart();
    return;
  }
  const previous=CODE;
  setDrawing(null); boxExitDrawing?.cancel();
  CODE=code; framed=false;
  try { await refreshChart(); } catch(error) { CODE=previous; throw error; }
}
let deferredTradeOrder;
let tradingViewport;
document.addEventListener('dashboard-chart-change', ({detail}) => {
  if (!detail.trading) return;
  if (tradingViewport) {
    const {range, code, frame} = tradingViewport;
    tradingViewport = null;
    requestAnimationFrame(() => {
      if (range && window.DashboardChartTabs?.tradingVisible()
          && code === displayedCode && frame === displayedTimeframe) chart.timeScale().setVisibleLogicalRange(range);
    });
  }
  if (deferredTradeOrder !== undefined) {
    setTradeOrder(deferredTradeOrder);
    deferredTradeOrder = undefined;
  }
  if (detail.refresh) void refresh();
});
window.SNRChart = {
  pauseChart() {
    chartRequest++;
    tradingViewport = chart && {range: chart.timeScale().getVisibleLogicalRange(), code: displayedCode, frame: displayedTimeframe};
  },
  setTradeOrder(order) {
    if (window.DashboardChartTabs?.tradingVisible() === false) deferredTradeOrder = order;
    else setTradeOrder(order);
  },
  showTrading: () => window.DashboardChartTabs?.showTrading(),
  refresh: () => refresh(), showContract:selectChartCode,
  async drawBox(order,done) {
    customBoxDrawing?.cancelDrawing();
    await selectChartCode(order.contract_code);
    if (displayedCode !== order.contract_code) throw new Error('月份合約圖表尚未就緒');
    if (tradeOrder?.id !== order.id || !tradeOrder.risk_editable) return;
    boxExitDrawing?.begin(order,done);
  },
};
document.getElementById('signal-chart').addEventListener('click',() => selectChartCode('').catch(error => window.TradingUI?.message(error.message,true)));

function boxKey(box) {
  const body = { box_type: box.box_type, created_time: box.created_time };
  if (CODE) body.code = CODE;
  return body;
}

async function saveBoxEdit(box, start) {
  const body = Object.assign(boxKey(box), { top: box.top, bottom: box.bottom });
  try {
    const response = await fetch('/api/boxes/override', {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    if (!response.ok) throw new Error(String(response.status));
  } catch (error) {
    box.top = start.top;
    box.bottom = start.bottom;
    alert('箱體調整儲存失敗：' + error.message);
  }
  boxes.endPreview();
  refresh();
}

async function resetBoxEdit(box) {
  const noun = box.box_type === 'support' ? '支撐箱' : '阻力箱';
  if (!confirm('將' + noun + ' #' + box.box_id + ' 還原為計算值？')) return;
  const query = new URLSearchParams(boxKey(box));
  const response = await fetch('/api/boxes/override?' + query.toString(), { method: 'DELETE' });
  if (!response.ok && response.status !== 404) {
    alert('還原失敗：' + response.status);
    return;
  }
  refresh();
}

document.getElementById('fit').addEventListener('click', () => {
  chart.timeScale().fitContent();
});
document.getElementById('recent').addEventListener('click', () => {
  frameInitialViewport(lastBars.length);
});

function canDraw(tool, frame) {
  return ['line', 'curve'].includes(tool) && ['1m', '5m', '15m', '1h'].includes(frame);
}

function updateTimeframeButtons(loading = false) {
  const group = document.getElementById('timeframes');
  group.setAttribute('aria-busy', String(loading));
  for (const button of group.querySelectorAll('[data-timeframe]')) {
    const selected = button.dataset.timeframe === timeframe;
    button.classList.toggle('active', selected);
    button.setAttribute('aria-pressed', String(selected));
    button.disabled = loading;
  }
  for (const tool of ['line', 'curve']) {
    const button = document.getElementById('draw-' + tool);
    button.disabled = loading || !canDraw(tool, timeframe);
    button.title = canDraw(tool, timeframe) ? ''
      : '切換至 1m、5m、15m 或 1h 畫直線或曲線';
  }
}

async function selectTimeframe(next) {
  hideCurveHover();
  if (!chart) return;
  if (next === timeframe || boxDrag.hit) return;
  const previous = timeframe;
  customBoxDrawing?.cancelDrawing();
  timeframe = next;
  updateWindowSettings();
  switchingTimeframe = true;
  setDrawing(null);
  updateTimeframeButtons(true);
  try {
    await refreshChart();
    const url = new URL(location.href);
    url.searchParams.set('timeframe', timeframe);
    history.replaceState(null, '', url);
  } catch (error) {
    timeframe = previous;
    updateWindowSettings();
    SNRStatus.setFreshness('週期切換失敗，請重試', 'bad');
    console.error(error);
  } finally {
    switchingTimeframe = false;
    updateTimeframeButtons();
  }
}

for (const button of document.querySelectorAll('[data-timeframe]')) {
  button.addEventListener('click', () => selectTimeframe(button.dataset.timeframe));
}

// ---------------------------------------------------------------- refresh loop
async function refreshChart() {
  if (!chart || draw.drag || globalThis.window?.DashboardChartTabs?.tradingVisible() === false) return 0;
  const request = ++chartRequest;
  const query = ['timeframe=' + timeframe];
  query.push('limit=' + loadedLimits.get(timeframe));
  if (hourlyBoxesEnabled) query.push('include_hourly_boxes=true');
  if (CODE) query.push('code=' + encodeURIComponent(CODE));
  if (DAYS) query.push('days=' + DAYS);
  const response = await fetch('/api/chart?' + query.join('&'));
  if (request !== chartRequest) return;
  if (!response.ok) throw new Error('chart ' + response.status);
  const payload = await response.json();
  if (request !== chartRequest || draw.drag) return;

  const switched = displayedTimeframe !== payload.timeframe;
  const codeSwitched = displayedCode !== payload.code;
  const previousFirst = lastBars[0]?.time;
  const previousRange = chart.timeScale().getVisibleLogicalRange();
  displayedTimeframe = payload.timeframe;
  displayedCode = payload.code;
  if (codeSwitched) customBoxDrawing?.changed();
  document.getElementById('chart-code').textContent = `圖表商品：${displayedCode}`;
  hasMoreBars = Boolean(payload.has_more);
  lastBars = payload.bars || [];
  if (draw.kind && draw.anchors.some(anchor => barIndex(anchor.time) < 0)) {
    setDrawing(null);
    const hint = document.getElementById('draw-hint');
    hint.hidden = false;
    hint.textContent = '歷史資料已變更，草稿錨點不在目前 K 棒內，請重新繪製。';
  } else if (draw.kind && draw.anchors.length) {
    renderPreview();
  }
  // A full setData keeps barSpacing and the visible window -- it is not a view
  // reset -- and when bars are appended the library either follows the newest
  // bar (if you are parked at the right edge) or compensates the scroll so the
  // bars under the cursor stay put, so there is no visible-range save/restore.
  applyingChart = true;
  try {
    candles.setData(lastBars);
    customBoxDrawing?.refresh();
    boxExitDrawing?.refresh();
    applySeries(payload.series || []);
    supertrend.setData(payload.supertrend);
    supertrendAi.setData(payload.supertrend_ai);
    supertrendAi.setVisible(supertrendAiEnabled && displayedTimeframe === '15m');
    document.getElementById('supertrend-ai-control').hidden = displayedTimeframe !== '15m';
    if (supertrendPriceLabel) {
      candles.removePriceLine(supertrendPriceLabel);
      supertrendPriceLabel = null;
    }
    const latestTrend = supertrend.latest();
    if (Number.isFinite(latestTrend?.value)) {
      supertrendPriceLabel = candles.createPriceLine({
        price: latestTrend.value, color: latestTrend.direction === 1 ? '#4caf50' : '#ff4054',
        lineVisible: false, axisLabelVisible: true, title: 'ST 1h',
      });
    }
    hideCurveHover();
    hoverCurves = (payload.trendlines || []).filter(line => ['line', 'curve'].includes(line.kind)).flatMap(line => {
      const entry = indicators.get('trendline_' + line.id);
      return entry ? [{...line, series: entry.series, data: entry.spec.data}] : [];
    });

    // After setData: resolving a box's time to a logical index needs the new time
    // points in place.  An unchanged box payload still has to be re-resolved,
    // because appending a bar shifts every index.
    // Mid-drag, the box being dragged belongs to the pointer; the next poll catches up.
    if (!boxDrag.hit && !boxes.setBoxes(payload.boxes || [])) boxes.refreshIndices();
    if (!hourlyBoxes.setBoxes(payload.hourly_boxes || [])) hourlyBoxes.refreshIndices();
    if (!gaps.setBoxes(payload.gaps || [])) gaps.refreshIndices();

    renderLegendRows();
    renderTrendlineList(payload.trendlines || []);
    customBoxDrawing?.reload().catch(error => console.error('notification boxes',error));
    if (!lastBars.length) {
      document.getElementById('legend-ohlc').textContent = '';
      framed = false;
    }
    if ((!framed || switched) && lastBars.length) {
      document.getElementById('legend-ohlc').textContent = '';
      candles.priceScale().applyOptions({ autoScale: true });
      frameInitialViewport(lastBars.length);
      framed = true;
    } else if (previousRange && previousFirst !== undefined) {
      const shifted = lastBars.findIndex(bar => bar.time === previousFirst);
      if (shifted > 0) chart.timeScale().setVisibleLogicalRange({
        from: previousRange.from + shifted, to: previousRange.to + shifted,
      });
    }
  } finally { applyingChart = false; }
  return lastBars.length;
}

async function refresh() {
  if (switchingTimeframe || loadingOlderBars || !chart) return;
  try {
    const stateUrl = '/api/state' + (CODE ? '?code=' + encodeURIComponent(CODE) : '');
    const [stateResponse] = await Promise.all([fetch(stateUrl), refreshChart()]);
    if (stateResponse.ok) {
      const state = await stateResponse.json();
      SNRStatus.renderAll(state);
    }
  } catch (error) {
    SNRStatus.setFreshness('連線失敗', 'bad');
    console.error(error);
  }
}

async function startDashboard() {
  try {
    const response = await fetch('/api/dashboard-config');
    if (!response.ok) throw new Error('Dashboard 設定載入失敗');
    const settings = await response.json();
    timeframe = TIMEFRAMES.includes(params.get('timeframe')) ? params.get('timeframe') : settings.default_timeframe;
    DAYS = DAYS || settings.history_days;
    timeframeWindows = settings.timeframes || Object.fromEntries(TIMEFRAMES.map(frame =>
      [frame, {load_bars: Math.max(300, settings.initial_bars), visible_bars: settings.initial_bars}]));
    updateWindowSettings();
    REFRESH_MS = settings.refresh_seconds * 1000;
    curveHoverPixels = settings.curve_hover_pixels;
    document.getElementById('recent').title = `顯示最近 ${INITIAL_BARS} 根 K 棒`;
    document.getElementById('chart-refresh-note').textContent = `圖表每 ${settings.refresh_seconds} 秒更新`;
    initChart();
    updateTimeframeButtons();
    await refresh();
    setInterval(refresh, REFRESH_MS);
  } catch (error) {
    SNRStatus.setFreshness('設定載入失敗', 'bad');
    document.getElementById('legend-ohlc').textContent = error.message;
    console.error(error);
  }
}
startDashboard();
