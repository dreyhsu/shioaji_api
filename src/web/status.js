'use strict';
// Render /api/state header pills and optional side cards separately from charts.

(function () {
  // Data is minute-granular, so anything beyond a couple of minutes means the
  // monitor has stopped rather than simply not having ticked yet.
  const STALE_WARN_MIN = 3;
  const STALE_BAD_MIN = 10;

  const STATE_LABEL = { fresh: '未觸發', holds: '已支撐', broken: '已突破' };

  const $ = (id) => document.getElementById(id);
  const num = (value, digits = 0) =>
    value === null || value === undefined || Number.isNaN(value)
      ? '—'
      : Number(value).toLocaleString('en-US', { minimumFractionDigits: digits, maximumFractionDigits: digits });
  const clock = (text) => (text ? String(text).slice(5, 16) : '—');

  function setPill(el, text, cls) {
    el.textContent = text;
    el.className = 'pill' + (cls ? ' ' + cls : '');
  }

  function renderStatus(state) {
    $('code').textContent = state.code;
    $('price').textContent = num(state.last_price);
    $('atr').textContent = num(state.hourly_atr, 1);
    $('bars').textContent = num(state.hourly_bars);
    $('updated').textContent = clock(state.last_minute_start);

    setPill($('session'), state.in_session ? '盤中時段' : '非交易時段', state.in_session ? 'ok' : '');

    const stale = state.stale_minutes;
    if (state.market_health) {
      const monitor = state.market_health.monitor || {};
      const bars = monitor.bars || {};
      const ready = state.market_health.bars_ready;
      setPill($('freshness'), ready
        ? (bars.active_session ? '行情已更新' : '休市 · 最近行情已更新')
        : monitor.stream_ready
          ? `歷史 K 棒待修復${bars.blocking_missing_count ? ' ' + num(bars.blocking_missing_count) + ' 分鐘' : ''} · 送單狀態見交易區`
          : `行情未就緒 · ${monitor.state || '無監督紀錄'}`, ready ? 'ok' : monitor.stream_ready ? 'warn' : 'bad');
    } else if (stale >= STALE_BAD_MIN) {
      setPill($('freshness'), `資料落後 ${num(stale, 0)} 分`, 'bad');
    } else if (stale >= STALE_WARN_MIN) {
      setPill($('freshness'), `資料落後 ${num(stale, 0)} 分`, 'warn');
    } else {
      setPill($('freshness'), '資料即時', 'ok');
    }

    if (state.book_source) {
      const five = state.book_source.levels >= 5;
      $('book').textContent = `${five ? '五檔' : '一檔'} · ${num(state.orderbook_rows)} 筆`;
    } else {
      $('book').textContent = state.orderbook_rows ? `${num(state.orderbook_rows)} 筆` : '尚未記錄';
    }
  }

  function renderSide(kind, side, price) {
    const card = $(`side-${kind}`);
    if (!card) return; // Trading layout can omit the optional box summary cards.
    const body = card.querySelector('.side-body');
    card.classList.remove('inside');

    if (!side) {
      body.innerHTML = '<div class="empty">目前無有效箱體（可能已突破）</div>';
      return;
    }
    if (side.inside) card.classList.add('inside');

    // Inside the box a percentage is the useful number; outside it stops meaning
    // anything (a box 190 points tall puts price 1000 points away at "598%"), so
    // show the gap in points instead. The marker is clamped either way.
    const pct = side.zone_pct === null ? null : side.zone_pct;
    const clamped = pct === null ? 0 : Math.max(0, Math.min(1, pct));
    let position;
    if (pct === null) {
      position = '—';
    } else if (side.inside) {
      position = `${(pct * 100).toFixed(0)}%`;
    } else if (price > side.top) {
      position = `高於上緣 ${num(price - side.top)} 點`;
    } else {
      position = `低於下緣 ${num(side.bottom - price)} 點`;
    }

    body.innerHTML = `
      <div class="side-range">${num(side.bottom)} ~ ${num(side.top)}</div>
      <div class="side-sub">
        #${side.box_id} · ${STATE_LABEL[side.state] || side.state} ·
        高 ${num(side.height)} ·
        ${side.inside ? '<b>價格在箱內</b>' : '價格在箱外'}
      </div>
      <div class="zone">
        <div class="zone-track"><div class="zone-marker" style="left:${(clamped * 100).toFixed(1)}%"></div></div>
        <div class="zone-labels">
          <span>下緣 0%</span>
          <span>${position}</span>
          <span>上緣 100%</span>
        </div>
      </div>`;
  }

  window.SNRStatus = {
    renderAll(state) {
      if (state.ready === false) {
        state = { ...state, last_price: null, hourly_atr: null, hourly_bars: 0,
          last_minute_start: null, in_session: false, sides: { support: null, resistance: null } };
      }
      renderStatus(state);
      renderSide('support', state.sides.support, state.last_price);
      renderSide('resistance', state.sides.resistance, state.last_price);
      if (state.ready === false) setPill($('freshness'), state.message || '尚無資料', 'warn');
    },
    setFreshness(text, cls) {
      setPill($('freshness'), text, cls);
    },
    num,
    clock,
  };
})();
