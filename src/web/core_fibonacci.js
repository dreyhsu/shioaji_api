'use strict';

// Display only: the same saved per-position tick peak used by core protection.
// Retracement is measured from the favorable extreme toward the entry price.
(function () {
  const ratios = [0, .236, .382, .5, .618, .786, 1];
  const finite = (value) => value !== null && value !== undefined && Number.isFinite(Number(value));
  const format = (value) => Number(value).toLocaleString('en-US', { maximumFractionDigits: 2 });
  function model(order) {
    if (order?.position_role !== 'core' || order.broker_octype === 'Cover' || order.take_profit_mode === 'box') return null;
    const entry = Number(order.avg_fill_price);
    const peak = Number(order.profit_lock_peak_points);
    if (!(entry > 0 && peak > 500) || !Number.isFinite(entry + peak)
        || !(Number(order.filled_quantity) > Number(order.exit_filled_quantity || 0))) return null;
    const direction = order.action === 'Buy' ? 1 : order.action === 'Sell' ? -1 : 0;
    if (!direction) return null;
    const extreme = entry + direction * peak;
    if (!(extreme > 0)) return null;
    const level = (ratio) => ({ ratio, percent: ratio * 100, retained: peak * (1 - ratio),
      price: entry + direction * peak * (1 - ratio) });
    const ratio = Number(order.core_profit_lock_giveback_ratio ?? order.profit_lock_giveback_ratio ?? .5);
    const selected = Number.isFinite(ratio) && ratio >= 0 && ratio <= 1 ? level(ratio) : null;
    if (selected) {
      const tick = Number(order.contract_tick) || 1;
      // Match protective price rounding: retain more profit at the contract tick.
      const units = selected.price / tick;
      selected.tickPrice = (direction > 0 ? Math.ceil(units - 1e-9) : Math.floor(units + 1e-9)) * tick;
    }
    return { entry, peak, extreme, direction, levels: ratios.map(level), selected };
  }

  function draw({ context: ctx, mediaSize: size }, series, order) {
    const data = model(order);
    if (!data || size.width < 280 || size.height < 80) return;
    const left = 10, right = Math.round(size.width * .62);
    const levels = data.levels.map((level) => ({ ...level, y: series.priceToCoordinate(level.price) }))
      .filter((level) => finite(level.y));
    if (!levels.length) return;
    ctx.save();
    ctx.beginPath(); ctx.rect(0, 0, size.width, size.height); ctx.clip();
    ctx.font = '11px -apple-system, "Helvetica Neue", sans-serif';
    ctx.textBaseline = 'middle';
    // Fibonacci labels stay on the left, separate from draggable Target/Stop.
    const gap = 19;
    const sorted = [...levels].sort((a, b) => a.y - b.y);
    for (let i = 0; i < sorted.length; i++) {
      const item = sorted[i];
      item.labelY = Math.max(12, item.y, i ? sorted[i-1].labelY + gap : 12);
    }
    const overflow = Math.max(0, sorted.at(-1).labelY - size.height + 12);
    if (data.selected) {
      const y = series.priceToCoordinate(data.selected.tickPrice);
      if (finite(y)) {
        ctx.strokeStyle = '#78b7ff'; ctx.lineWidth = 2; ctx.setLineDash([7,4]);
        ctx.beginPath(); ctx.moveTo(left, y); ctx.lineTo(right, y); ctx.stroke();
      }
    }
    for (const item of sorted) {
      const y = Math.max(12, item.labelY - overflow);
      const endpoint = item.ratio === 0 || item.ratio === 1;
      const text = `Fib ${format(item.percent)}% · ${format(item.price)}${item.ratio === 0 ? ' 最大浮盈' : item.ratio === 1 ? ' 進場' : ''}`;
      const width = Math.min(right - left - 10, ctx.measureText(text).width + 12);
      ctx.strokeStyle = endpoint ? 'rgba(206,180,103,.8)' : 'rgba(148,168,204,.6)';
      ctx.lineWidth = 1; ctx.setLineDash(endpoint ? [6,3] : [3,5]);
      ctx.beginPath(); ctx.moveTo(left + width + 8, item.y); ctx.lineTo(right, item.y); ctx.stroke();
      ctx.setLineDash([]);
      if (Math.abs(y - item.y) > 3) {
        ctx.beginPath(); ctx.moveTo(left + width, y); ctx.lineTo(left + width + 8, item.y); ctx.stroke();
      }
      ctx.fillStyle = 'rgba(20,26,36,.92)'; ctx.fillRect(left, y - 8, width, 16);
      ctx.fillStyle = endpoint ? '#e7cb85' : '#c8d6eb';
      ctx.fillText(text, left + 5, y, Math.max(1,width - 10));
    }
    ctx.restore();
  }
  window.CoreFibonacci = { model, draw };
})();
