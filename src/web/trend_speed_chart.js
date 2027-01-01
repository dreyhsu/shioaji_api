'use strict';

(() => {
  const $ = id => document.getElementById(id);
  const ids = ['trading-chart-tab', 'trend-speed-tab'];
  const tabs = ids.map($);
  const panels = tabs.map(tab => $(tab.getAttribute('aria-controls')));
  const node = $('trend-speed-chart');
  const status = $('trend-speed-status');
  const legend = $('trend-speed-legend');
  const tint = $('trend-speed-tint');
  const night = $('trend-speed-night');
  const timezone = {timeZone: 'Asia/Taipei'};
  const date = new Intl.DateTimeFormat('en-US', {...timezone, month: '2-digit', day: '2-digit'});
  const clock = new Intl.DateTimeFormat('en-GB', {...timezone, hour: '2-digit', minute: '2-digit'});
  const integer = new Intl.NumberFormat('en-US', {maximumFractionDigits: 0});
  const decimal = new Intl.NumberFormat('en-US', {minimumFractionDigits: 2, maximumFractionDigits: 2});
  const dateTime = time => date.format(time * 1000) + ' ' + clock.format(time * 1000);
  const stamp = time => view.timeframe === '1d' ? date.format(time * 1000) : dateTime(time);
  const signed = value => Number.isFinite(value) ? (value > 0 ? '+' : '') + decimal.format(value) : '—';
  const recent = $('trend-speed-recent');
  const nightLabel = night.parentElement;
  const names = {'15m': '15 分鐘', '1h': '1 小時', '4h': '4 小時', '1d': '日線'};
  // Every timeframe keeps its own bars, ETag and viewport.
  const views = [...$('trend-speed-frames').children].map(button => ({
    button, timeframe: button.dataset.trendTimeframe, name: names[button.dataset.trendTimeframe],
    visibleBars: Number(button.dataset.visibleBars) || 120,
    bars: [], barsByTime: new Map(), nightGroups: [], expanded: false,
  }));

  let active = 0;
  let view = views[0];
  let canvas, candles, trend, histogram, scale, applying = false;
  let timer, prefetching = false;
  const isActive = () => active === 1 && !document.hidden;

  function setStatus(text, error = false) {
    if (status.textContent !== text) status.textContent = text;
    status.toggleAttribute('data-error', error);
  }

  function renderStatus() {
    const {bars, page} = view;
    if (!page) return;
    const missing = bars.reduce((sum, bar) => sum + (bar.missing ?? 0), 0);
    const count = bars.reduce((sum, bar) => sum + (bar.close != null ? 1 : 0), 0);
    const text = count ? count + ' 根 ' + view.name + ' K 棒 · 最近收定 ' + dateTime(page.last_closed_at) : '尚無完整收定的 ' + view.name + ' K 棒';
    setStatus(text + (missing ? ' · 資料缺口 ' + missing + ' 分鐘' : ''));
  }

  function renderBar(bar) {
    const real = bar?.close != null;
    $('trend-speed-time').textContent = bar && view.timeframe === '1d' ? date.format(bar.time * 1000) + ' 夜盤＋日盤' : bar
      ? dateTime(bar.time) + '–' + dateTime(bar.end) + (bar.night ? ' 夜盤' : ' 日盤') : '—';
    for (const key of ['open', 'high', 'low', 'close', 'volume', 'trend']) {
      $('trend-speed-' + key).textContent = real
        ? (key === 'trend' ? decimal : integer).format(bar[key]) : '—';
    }
    const output = $('trend-speed-value');
    output.textContent = signed(bar?.speed);
    output.className = !Number.isFinite(bar?.speed) ? '' : bar.speed >= 0 ? 'positive' : 'negative';
  }

  function updateCandles() {
    candles.setData(view.bars.map(({time, open, high, low, close, speed_color}) => {
      if (close == null) return {time};
      const bar = {time, open, high, low, close};
      return tint.checked ? {...bar, color: speed_color, wickColor: speed_color, borderColor: speed_color} : bar;
    }));
  }

  function shadeSessions(series) {
    let requestUpdate;
    const renderer = {draw(target) {
      if (!night.checked || nightLabel.hidden || !isActive()) return;
      target.useBitmapCoordinateSpace(({context, horizontalPixelRatio, bitmapSize}) => {
        const spacing = scale.options().barSpacing / 2;
        context.fillStyle = '#eaf0fa';
        for (const [first, last] of view.nightGroups) {
          const left = scale.logicalToCoordinate(first), right = scale.logicalToCoordinate(last);
          if (left == null || right == null) continue;
          const x1 = Math.max(0, Math.round((left - spacing) * horizontalPixelRatio));
          const x2 = Math.min(bitmapSize.width, Math.round((right + spacing) * horizontalPixelRatio));
          if (x1 < x2) context.fillRect(x1, 0, x2 - x1, bitmapSize.height);
        }
      });
    }};
    const paneView = {zOrder: () => 'bottom', renderer: () => renderer};
    series.attachPrimitive({attached(params) { requestUpdate = params.requestUpdate; }, paneViews: () => [paneView]});
    return () => requestUpdate?.();
  }

  function initChart() {
    const LWC = window.LightweightCharts;
    canvas = LWC.createChart(node, {
      autoSize: true,
      layout: {background: {color: '#fff'}, textColor: '#45544e', fontFamily: 'system-ui, sans-serif',
        fontSize: 12, attributionLogo: false,
        panes: {enableResize: true, separatorColor: '#d9e0dc', separatorHoverColor: '#dae9e2'}},
      grid: {vertLines: {color: '#edf1ee'}, horzLines: {color: '#e5ebe7'}},
      crosshair: {mode: LWC.CrosshairMode.Normal, vertLine: {color: '#647a71', labelBackgroundColor: '#235347'},
        horzLine: {color: '#647a71', labelBackgroundColor: '#235347'}},
      rightPriceScale: {borderColor: '#d9e0dc', minimumWidth: 62},
      localization: {timeFormatter: stamp, priceFormatter: value => integer.format(value)},
      timeScale: {borderColor: '#d9e0dc', timeVisible: true, secondsVisible: false, minBarSpacing: .1,
        tickMarkFormatter: (time, type) => (type <= 2 ? date : clock).format(time * 1000)},
    });
    candles = canvas.addSeries(LWC.CandlestickSeries, {upColor: '#148c6f', downColor: '#db4658',
      wickUpColor: '#148c6f', wickDownColor: '#db4658', borderVisible: false,
      priceFormat: {type: 'price', precision: 0, minMove: 1}});
    trend = canvas.addSeries(LWC.LineSeries, {lineWidth: 3, priceLineVisible: false, lastValueVisible: false,
      crosshairMarkerRadius: 3, priceFormat: {type: 'price', precision: 2, minMove: .01}});
    histogram = canvas.addSeries(LWC.HistogramSeries, {base: 0, priceLineVisible: false, lastValueVisible: false}, 1);
    histogram.createPriceLine({price: 0, color: '#8b9b93', lineWidth: 1, lineStyle: 0, axisLabelVisible: false});
    const [pricePane, speedPane] = canvas.panes();
    pricePane.setStretchFactor(3);
    speedPane.setStretchFactor(1.18);
    pricePane.priceScale('right').applyOptions({scaleMargins: {top: .12, bottom: .09}});
    speedPane.priceScale('right').applyOptions({scaleMargins: {top: .20, bottom: .10}});
    scale = canvas.timeScale();
    const repaint = [shadeSessions(candles), shadeSessions(histogram)];
    tint.addEventListener('change', () => { if (isActive()) updateCandles(); });
    night.addEventListener('change', () => { if (isActive()) repaint.forEach(draw => draw()); });

    function positionLegend() {
      const height = pricePane.getHeight();
      if (isActive() && height) {
        legend.style.top = height + 6 + 'px';
        legend.hidden = false;
      }
    }
    const observer = new ResizeObserver(positionLegend);
    observer.observe(node);
    requestAnimationFrame(() => {
      const pricePaneNode = pricePane.getHTMLElement();
      if (pricePaneNode) observer.observe(pricePaneNode);
      positionLegend();
    });
    node.addEventListener('pointerup', positionLegend);
    canvas.subscribeCrosshairMove(({time}) => {
      if (isActive()) renderBar(view.barsByTime.get(time) ?? view.bars.findLast(bar => bar.close != null));
    });
    scale.subscribeVisibleLogicalRangeChange(range => {
      if (range && range.from < -4 && !applying && view.page?.has_more && isActive()) void load(true);
    });
  }

  function frameRecent(limit = view.bars.length) {
    const {bars, page} = view;
    if (!bars.length) return;
    const start = bars.findIndex(bar => bar.time >= page.recent_from);
    scale.setVisibleLogicalRange({from: Math.max(0, start, bars.length - limit) - 3, to: bars.length + .5});
  }

  function store(target, data, older) {
    target.bars = older ? [...data.bars, ...target.bars] : data.bars;
    target.page = data;
    target.barsByTime = new Map(target.bars.map(bar => [bar.time, bar]));
    target.nightGroups = [];
    target.bars.forEach((bar, i) => {
      if (!bar.night) return;
      const group = target.nightGroups.at(-1);
      if (group && group[1] === i - 1 && target.bars[i - 1].end === bar.time) group[1] = i;
      else target.nightGroups.push([i, i]);
    });
  }

  // Draw the selected timeframe from memory, then put `range` (if any) back.
  function paint(range) {
    if (!canvas) initChart();
    const {bars, page} = view;
    applying = true;
    try {
      updateCandles();
      trend.setData(bars.map(bar => bar.trend == null ? {time: bar.time}
        : {time: bar.time, value: bar.trend, color: bar.trend_color}));
      histogram.setData(bars.map(bar => bar.speed == null ? {time: bar.time}
        : {time: bar.time, value: bar.speed, color: bar.speed_color}));
      if (range) scale.setVisibleLogicalRange(range);
      else frameRecent(view.visibleBars);
    } finally {
      applying = false;
    }
    $('trend-speed-title').textContent = (page?.code.startsWith('TMF') ? '微型臺指期 ' : '') + view.name + '圖';
    if (page) $('trend-speed-code').textContent = page.code;
    recent.textContent = page ? '最近 ' + page.recent_days + ' 天' : '最近';
    renderBar(bars.findLast(bar => bar.close != null));
    renderStatus();
  }

  function render(data, older) {
    const range = canvas && view.bars.length ? scale.getVisibleLogicalRange() : null;
    const index = Math.max(0, Math.min(view.bars.length - 1, Math.floor(range?.from ?? 0)));
    const anchor = view.bars[index]?.time;
    store(view, data, older);
    const start = view.bars.findIndex(bar => anchor != null && bar.time >= anchor);
    paint(range && start >= 0 ? {from: range.from + start - index, to: range.to + start - index} : null);
  }

  async function load(older = false, target = view) {
    if (!isActive() || target.request || (older && !target.bars.length)) return;
    const first = target.bars[0]?.time;
    const query = older ? '?before=' + first : target.expanded && target.bars.length ? '?since=' + first : '';
    const controller = new AbortController();
    target.request = controller;
    const stale = () => target.request !== controller || !isActive();
    let reload = false;
    try {
      const headers = !older && target.etag && query === target.lastQuery ? {'If-None-Match': target.etag} : {};
      const response = await fetch('/api/chart/' + target.timeframe + '-trend-speed' + query,
        {headers, signal: controller.signal, cache: 'no-store'});
      if (stale()) return;
      if (response.status === 304) { if (target === view) renderStatus(); return; }
      if (!response.ok) throw new Error('Trend Speed chart ' + response.status);
      const data = await response.json();
      if (stale()) return;
      if (older && data.version !== target.page.version) {
        reload = true;
        return;
      }
      if (older && data.bars.some(bar => bar.time >= first)) throw new Error('Trend Speed history cursor');
      if (older) target.expanded = true;
      const sameWindow = !older && data.version === target.page?.version && data.bars[0]?.time === first;
      if (target !== view) store(target, data, older);
      else if (!sameWindow) render(data, older);
      else renderStatus();
      if (!older) {
        target.etag = response.headers.get('ETag');
        target.lastQuery = query;
      }
    } catch (error) {
      if (!stale() && target === view) {
        setStatus(target.bars.length ? '更新失敗 · 保留上次收定資料' : view.name + '圖表載入失敗 · 將自動重試', true);
      }
    } finally {
      if (target.request === controller) {
        target.request = null;
        if (reload) void load(false, target);
      }
    }
  }

  // Fetch the other timeframes one at a time, so switching draws from memory.
  async function prefetch() {
    if (prefetching) return;
    prefetching = true;
    try {
      for (const target of views) {
        if (!target.page) await load(false, target);
      }
    } finally {
      prefetching = false;
    }
  }

  function switchTimeframe(next) {
    if (next === view) return;
    if (canvas && view.bars.length) view.viewport = scale.getVisibleLogicalRange();
    // An unfinished history page would move a chart that is no longer shown.
    if (view.page) {
      view.request?.abort();
      view.request = null;
    }
    view = next;
    for (const item of views) item.button.setAttribute('aria-pressed', String(item === view));
    nightLabel.hidden = view.timeframe === '1d';
    if (canvas) paint(view.viewport);
    else $('trend-speed-title').textContent = view.name + '圖';
    if (!view.page) setStatus(view.name + '圖表載入中');
    void load();
  }

  function stop() {
    clearInterval(timer);
    timer = null;
    for (const item of views) {
      item.request?.abort();
      item.request = null;
    }
  }

  function resume() {
    if (!isActive() || timer) return;
    if (canvas && view.viewport) {
      applying = true;
      scale.setVisibleLogicalRange(view.viewport);
      applying = false;
    }
    void load().then(prefetch);
    timer = setInterval(() => load(), 60000);
  }

  function switchTab(index, refresh = true) {
    if (index === active) return;
    if (active === 1 && view.bars.length) view.viewport = scale?.getVisibleLogicalRange();
    else if (active === 0) window.SNRChart?.pauseChart?.();
    stop();
    active = index;
    tabs.forEach((tab, i) => {
      tab.setAttribute('aria-selected', String(i === active));
      tab.tabIndex = i === active ? 0 : -1;
      panels[i].hidden = i !== active;
    });
    document.dispatchEvent(new CustomEvent('dashboard-chart-change', {detail: {trading: index === 0, refresh}}));
    resume();
  }

  tabs.forEach((tab, index) => {
    tab.addEventListener('click', () => switchTab(index));
    tab.addEventListener('keydown', event => {
      const destinations = {ArrowLeft: 1 - index, ArrowRight: 1 - index, Home: 0, End: 1};
      if (!(event.key in destinations)) return;
      event.preventDefault();
      const next = destinations[event.key];
      switchTab(next);
      tabs[next].focus();
    });
  });
  for (const item of views) item.button.addEventListener('click', () => switchTimeframe(item));
  recent.addEventListener('click', () => { if (scale) frameRecent(); });
  document.addEventListener('visibilitychange', () => {
    if (document.hidden) {
      if (active === 1 && view.bars.length) view.viewport = scale?.getVisibleLogicalRange();
      stop();
    } else {
      resume();
    }
  });
  window.DashboardChartTabs = {
    tradingVisible: () => active === 0,
    showTrading: (refresh = true) => switchTab(0, refresh),
    refreshTrend: () => load(),
  };
})();
