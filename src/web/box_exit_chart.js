'use strict';
(function () {
  function model(order) {
    const b = order?.box_exit;
    if (order?.take_profit_mode !== 'box' || !b || b.contract_code !== order.contract_code) return null;
    const top = Number(b.top), bottom = Number(b.bottom), percent = Number(b.retest_percent);
    if (!(top > bottom && bottom > 0) || b.retest_percent == null || !Number.isFinite(percent) || percent < 0 || percent > 100
        || !(Number(b.end_time) > Number(b.start_time))) return null;
    const tick = Number(order.contract_tick) || 1;
    const raw = order.action === 'Sell' ? bottom + (top-bottom)*percent/100 : top - (top-bottom)*percent/100;
    const price = (order.action === 'Sell' ? Math.ceil(raw/tick-1e-9) : Math.floor(raw/tick+1e-9))*tick;
    return { ...b, top, bottom, retest_percent:percent, price };
  }

  function attach(chart, series, element, context) {
    let order = null, drawing = null, update = () => {};
    const primitive = {
      attached(p) { update = p.requestUpdate; }, detached() { update = () => {}; },
      updateAllViews() {},
      paneViews() { return [{ zOrder: () => 'top', renderer: () => ({ draw(target) {
        const box = model(order);
        if (!box || context.code() !== box.contract_code) return;
        const scale = chart.timeScale();
        const left = scale.timeToIndex(Number(box.start_time), true);
        const right = scale.timeToIndex(Number(box.end_time), true);
        if (left == null || right == null) return;
        const x1 = scale.logicalToCoordinate(left), x2 = scale.logicalToCoordinate(right);
        const y1 = series.priceToCoordinate(box.top), y2 = series.priceToCoordinate(box.bottom);
        const yp = series.priceToCoordinate(box.price);
        if ([x1,x2,y1,y2,yp].some(v => v == null)) return;
        target.useMediaCoordinateSpace(({ context:c, mediaSize:s }) => {
          c.save(); c.beginPath(); c.rect(0,0,s.width,s.height); c.clip();
          c.fillStyle = 'rgba(66,165,245,.10)'; c.fillRect(x1,y1,x2-x1,y2-y1);
          c.strokeStyle = '#42a5f5'; c.lineWidth = 1; c.setLineDash([5,3]);
          c.strokeRect(x1,y1,x2-x1,y2-y1);
          const edge = order.action === 'Sell' ? y2 : y1;
          c.fillStyle = 'rgba(255,183,77,.13)'; c.fillRect(x1,Math.min(edge,yp),s.width-x1,Math.abs(yp-edge));
          c.strokeStyle = '#ffb74d'; c.beginPath(); c.moveTo(x1,yp); c.lineTo(s.width,yp); c.stroke();
          c.setLineDash([]); c.fillStyle = '#ffb74d'; c.font = '12px sans-serif'; c.textAlign = 'right';
          c.fillText(`回測 ${box.retest_percent}% · ${box.price}`,s.width-8,Math.max(14,Math.min(s.height-5,yp-5)));
          c.restore();
        });
      } }) }]; },
    };
    series.attachPrimitive(primitive);
    function cancel() {
      drawing = null; element.style.cursor = ''; context.hint('');
    }
    function click(event) {
      if (!drawing || event.button !== 0) return;
      event.preventDefault(); event.stopImmediatePropagation();
      const r = element.getBoundingClientRect();
      const point = context.anchor(event.clientX-r.left,event.clientY-r.top);
      if (!point) return;
      if (!drawing.first) {
        drawing.first = point;
        context.hint('箱體停利：點擊另一個對角；Esc 取消。完成後仍須按「儲存」。');
        return;
      }
      const first = drawing.first;
      if (first.time === point.time || first.price === point.price) return;
      const done = drawing.done;
      const box = { contract_code:context.code(), timeframe:context.timeframe(),
        start_time:Math.min(first.time,point.time), end_time:Math.max(first.time,point.time),
        top:Math.max(first.price,point.price), bottom:Math.min(first.price,point.price) };
      cancel(); done(box);
    }
    element.addEventListener('pointerdown', event => {
      if (drawing) { event.preventDefault(); event.stopImmediatePropagation(); }
    },true);
    element.addEventListener('pointerup',click,true);
    document.addEventListener('keydown',event => {
      if (drawing && event.key === 'Escape' && window.DashboardChartTabs?.tradingVisible() !== false) {
        event.preventDefault(); cancel();
      }
    });
    return {
      setOrder(next) { if (drawing && next?.id !== order?.id) cancel(); order=next; update(); },
      begin(next,done) { cancel(); order=next; drawing={done}; element.style.cursor='crosshair';
        context.hint('箱體停利：點擊箱體第一個角，再點另一個對角；使用實際月份合約。'); },
      cancel, refresh() { update(); },
    };
  }
  window.BoxExitChart = { model, attach };
})();
