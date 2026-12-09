// Exercise the real risk editor: switching orders must not mix saved points.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const source = fs.readFileSync(path.join(__dirname, '../src/web/trading.js'), 'utf8');
const editor = source.slice(source.indexOf('  function riskValues('), source.indexOf('  async function cancelEntry('));
const elements = new Map();
function get(id) {
  if (!elements.has(id)) elements.set(id, { value: '', options: [], classList: { toggle() {} },
    querySelectorAll: () => [], replaceChildren(...options) { this.options = options; },
    add(option) { this.options.push(option); } });
  return elements.get(id);
}
const order = (id, trigger, offset) => ({ id, curve_id: null, stop_price: 19000,
  target_price: 21000, breakeven_enabled: true, breakeven_trigger_points: trigger,
  breakeven_offset_points: offset, risk_revision: 1, contract_tick: 1 });
const calls = [];
const chartOrders = [];
const ctx = { state: { selectedId: 'a', editingId: 'a', curves: [], orders: [order('a', 100, 5), order('b', 150, 10)] },
  riskDrafts: new Map(), riskSaving: new Set(), riskErrors: new Map(), riskNotice: '', curveOptionsKey: null,
  $: get, document: { activeElement: null }, window: { SNRChart: { setTradeOrder(order) { chartOrders.push(order); } } },
  canManageCurve: () => true, orderStatus: () => 'Filled',
  Option: class { constructor(text, value) { this.text = text; this.value = value; } },
  number: String, message() {}, confirmOperation: async () => true, refreshOrders: async () => {},
  escapeHtml: String,
  renderOrders: () => ctx.renderRiskEditor(),
  tradeFetch: async (url, options) => {
    const payload = JSON.parse(options.body);
    calls.push({ url, payload });
    const saved = ctx.state.orders.find((item) => url.includes(`/orders/${item.id}/`));
    return { ok: true, status: 200, json: async () => ({ ...saved, ...payload,
      ...(saved.position_role === 'core' ? {profit_lock_giveback_ratio:payload.core_profit_lock_giveback_ratio} : {}),
      risk_revision: saved.risk_revision + 1 }) };
  },
};
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(path.join(__dirname,'../src/web/core_fibonacci.js'),'utf8'),ctx);
vm.runInContext(fs.readFileSync(path.join(__dirname,'../src/web/box_exit_chart.js'),'utf8'),ctx);
vm.runInContext(source.slice(source.indexOf('  function curveLabel('), source.indexOf('  async function loadCurves(')) + editor, ctx);
(async () => {
  ctx.renderRiskEditor();
  assert.equal(get('risk-breakeven-trigger').value, 100);
  assert.equal(get('risk-breakeven-offset').value, 5);
  assert.equal(get('risk-profit-lock').checked, false);
  assert.match(get('risk-profit-lock-label').textContent, /300/);
  ctx.state.orders[0].profit_lock_trigger_points = 600;
  Object.assign(ctx.state.orders[0], { profit_lock_trigger_retained_points: 400,
    profit_lock_tier_from_points: 600, profit_lock_tier_to_points: 800,
    profit_lock_giveback_ratio: 1 / 3 });
  ctx.renderRiskEditor();
  assert.match(get('risk-profit-lock-label').textContent, /600/);
  assert.match(get('risk-profit-lock-state').textContent, /600.*400/);
  ctx.updateRiskDraft('a', { breakeven_trigger_points: '60', breakeven_offset_points: '8', profit_lock_enabled: true });
  assert.equal(get('risk-profit-lock').checked, true);
  assert.match(get('risk-profit-lock-state').textContent, /600.*800.*33.333/);
  ctx.state.orders[0].profit_lock_config_error = 'invalid_config';
  ctx.renderRiskEditor();
  assert.match(get('risk-profit-lock-state').textContent, /沿用上一份有效設定/);
  ctx.state.orders[0].profit_lock_config_error = null;
  ctx.openRiskEditor('b');
  ctx.renderRiskEditor();
  assert.equal(get('risk-breakeven-trigger').value, 150);
  assert.equal(get('risk-breakeven-offset').value, 10);
  assert.equal(get('risk-profit-lock').checked, false);
  ctx.updateRiskDraft('b', { breakeven_offset_points: '12' });
  ctx.openRiskEditor('a');
  ctx.renderRiskEditor();
  assert.equal(get('risk-breakeven-trigger').value, '60');
  await ctx.saveRisk({ preventDefault() {} });
  assert.equal(calls.length, 1);
  assert.equal(calls[0].url, '/api/trading/orders/a/risk-settings');
  assert.equal(calls[0].payload.breakeven_trigger_points, 60);
  assert.equal(calls[0].payload.breakeven_offset_points, 8);
  assert.equal(calls[0].payload.profit_lock_enabled, true);
  assert.equal(calls[0].payload.profit_lock_trigger_points, undefined); // config is read-only in this editor
  assert.equal(ctx.state.orders[1].profit_lock_enabled, undefined);
  assert(!ctx.riskDrafts.has('a'));
  assert.equal(ctx.riskDrafts.get('b').breakeven_offset_points, '12');
  assert.equal(ctx.state.orders[1].breakeven_offset_points, 10);
  ctx.state.curves = ['1m', '5m', '1h', '15m'].map((timeframe, index) => ({
    id: index + 1, kind: 'curve', timeframe, curve_price: 20500,
  }));
  for (const curve of ctx.state.curves) {
    ctx.changeRiskMode('a', curve.id);
    const preview = ctx.effectiveRiskOrder(ctx.state.orders[0]);
    assert.equal(preview.curve_timeframe, curve.timeframe);
    assert.equal(preview.curve_price, 20500);
    assert.equal(preview.target_price, null);
    assert.equal(get('risk-mode').value, String(curve.id));
  }
  assert.deepEqual(get('risk-mode').options.map((option) => option.text),
    ['固定 target／stop', '箱體回測停利（逐單啟用）', '[1m] 曲線 #1', '[5m] 曲線 #2', '[1h] 曲線 #3', '[15m] 曲線 #4']);
  await ctx.saveRisk({ preventDefault() {} });
  assert.equal(calls[1].payload.curve_id, 4);
  assert.equal(calls[1].payload.target_price, null);
  assert.equal(ctx.state.orders[1].curve_id, null);
  // A legacy external adoption with ATR=0 still receives a 1h-ATR stop
  // when selecting a profit curve. Merely displaying defaults never saves them.
  ctx.state.atr = 120;
  const adopted = { ...order('external', 200, 10), order_origin: 'external_position',
    action: 'Buy', avg_fill_price: 20000, atr: 0, stop_price: null, target_price: null, auto_exit: 0 };
  ctx.state.orders.push(adopted);
  ctx.openRiskEditor(adopted.id);
  ctx.renderRiskEditor();
  assert.equal(get('risk-stop').value, 19940);
  assert.equal(get('risk-target').value, 20240);
  assert.equal(get('risk-breakeven').checked, true);
  assert.equal(get('risk-profit-lock').checked, true);
  assert.equal(adopted.auto_exit, 0); // preselected defaults do not activate inventory
  ctx.changeRiskMode(adopted.id, 4);
  assert.equal(ctx.riskDrafts.get(adopted.id).stop_price, 19940);
  assert.equal(ctx.riskDrafts.get(adopted.id).breakeven_enabled, true);
  assert.equal(ctx.riskDrafts.get(adopted.id).profit_lock_enabled, true);
  assert.equal(calls.length, 2);
  assert.equal(adopted.stop_price, null);
  ctx.riskDrafts.delete(adopted.id);
  adopted.stop_price = 19900;
  adopted.curve_id = 4;
  ctx.renderRiskEditor();
  assert.equal(get('risk-stop').value, 19900); // saved custom protection survives refresh
  ctx.changeRiskMode(adopted.id, null);
  assert.equal(ctx.riskDrafts.get(adopted.id).stop_price, 19940);
  assert.equal(ctx.riskDrafts.get(adopted.id).target_price, 20240);
  const short = { ...adopted, action: 'Sell', stop_price: null, target_price: null };
  assert.equal(ctx.riskValues(short).stop_price, 20060);
  // Changing away from a curve must retain a triggered profit-lock stop.
  ctx.riskDrafts.delete(adopted.id);
  Object.assign(adopted, { auto_exit: 1, profit_lock_enabled: true, profit_lock_peak_points: 800,
    profit_lock_triggered_at: '2026-11-17 09:05:00', profit_lock_price: 20400,
    stop_price: 20400, breakeven_enabled: false, curve_id: 4 });
  ctx.renderRiskEditor();
  assert.equal(get('risk-profit-lock').checked, true);
  assert.match(get('risk-profit-lock-state').textContent, /800.*20400/);
  ctx.changeRiskMode(adopted.id, null);
  assert.equal(ctx.riskDrafts.get(adopted.id).stop_price, 20400);
  // A new protected snapshot invalidates a stale draft without losing the draft.
  adopted.risk_revision += 1;
  ctx.renderRiskEditor();
  assert.equal(get('risk-save').disabled, true);
  assert.equal(ctx.riskDrafts.get(adopted.id).profit_lock_enabled, true);
  const core = { ...order('core-atr',300,30), position_role:'core',core_risk_version:2,
    atr:120,avg_fill_price:20000,target_price:21200,breakeven_enabled:false,profit_lock_enabled:true };
  ctx.state.orders.push(core);
  ctx.openRiskEditor(core.id);
  ctx.renderRiskEditor();
  assert.equal(get('risk-target').value,21200);
  assert.notEqual(get('risk-target').disabled,true);
  ctx.updateRiskDraft(core.id,{stop_price:19900});
  await ctx.saveRisk({preventDefault(){}});
  assert.equal(calls.at(-1).payload.target_price,21200);
  assert.equal(calls.at(-1).payload.stop_price,19900);
  assert.equal(calls.at(-1).payload.core_supertrend_enabled,false);
  assert.equal(calls.at(-1).payload.core_profit_lock_giveback_ratio,.5);
  for (const flag of [0,1]) {
    ctx.updateRiskDraft(core.id,{core_supertrend_enabled:flag});
    await ctx.saveRisk({preventDefault(){}});
    assert.equal(calls.at(-1).payload.core_supertrend_enabled,Boolean(flag));
  }
  assert.match(ctx.riskErrorMessage([{loc:['body','core_supertrend_enabled'],msg:'Input should be a valid boolean'}]), /SuperTrend 追蹤開關/);
  for (const percent of [30,70,80]) {
    ctx.updateRiskDraft(core.id,{core_profit_lock_giveback_ratio:percent/100});
    assert.equal(get('risk-core-giveback').value,percent);
    assert.equal(get('risk-core-giveback-number').value,percent);
    assert.equal(get('risk-core-giveback-value').textContent,`${percent}%`);
    assert.match(get('risk-core-giveback-preview').textContent,/最高浮盈/);
    await ctx.saveRisk({preventDefault(){}});
    assert.equal(calls.at(-1).payload.core_profit_lock_giveback_ratio,percent/100);
    assert.equal(ctx.state.orders[1].core_profit_lock_giveback_ratio,undefined);
  }
  ctx.updateRiskDraft(core.id,{target_price:21500});
  await ctx.saveRisk({preventDefault(){}});
  assert.equal(calls.at(-1).payload.target_price,21500);
  const pendingCore = {...core,id:'core-pending',atr:0,stop_price:null,target_price:null};
  ctx.state.orders.push(pendingCore);
  ctx.openRiskEditor(pendingCore.id);
  ctx.renderRiskEditor();
  assert.equal(get('risk-stop').value,'');
  assert.equal(get('risk-stop').required,false);
  ctx.updateRiskDraft(pendingCore.id,{core_profit_lock_giveback_ratio:.7});
  await ctx.saveRisk({preventDefault(){}});
  assert.equal(calls.at(-1).payload.stop_price,null);
  assert.equal(calls.at(-1).payload.target_price,null);
  assert.equal(calls.at(-1).payload.core_profit_lock_giveback_ratio,.7);
  ctx.openRiskEditor(core.id);
  const activeCore = ctx.state.orders.find((item)=>item.id===core.id);
  Object.assign(activeCore,{action:'Buy',filled_quantity:1,exit_filled_quantity:0,profit_lock_peak_points:500});
  ctx.renderRiskEditor();
  activeCore.profit_lock_peak_points = 1000;
  ctx.renderRiskEditor();
  const savedCalls = calls.length;
  ctx.changeCoreGiveback('70');
  assert.equal(get('risk-core-giveback').value,70);
  assert.equal(get('risk-core-giveback-number').value,70);
  assert.match(get('risk-core-giveback-preview').textContent,/20300/);
  assert.equal(calls.length,savedCalls);
  for (const invalid of ['', '-1', '101', 'NaN', '61.8']) {
    ctx.changeCoreGiveback(invalid);
    assert.equal(get('risk-save').disabled,true);
    await ctx.saveRisk({preventDefault(){}});
    assert.equal(calls.length,savedCalls);
  }
  for (const percent of [0,100,80]) {
    ctx.changeCoreGiveback(String(percent));
    assert.equal(get('risk-core-giveback').value,percent);
    assert.equal(get('risk-core-giveback-number').value,percent);
  }
  assert.equal(ctx.effectiveRiskOrder(activeCore).risk_editable,true);
  assert.equal(chartOrders.at(-1).id,core.id);
  ctx.closeRiskEditor();
  assert.equal(get('risk-editor').hidden,true);
  assert.equal(ctx.state.selectedId,core.id); // selected row survives; chart overlays do not
  assert.equal(chartOrders.at(-1),null);
  assert.equal(ctx.riskDrafts.get(core.id).core_profit_lock_giveback_ratio,.8);
  assert.equal(ctx.effectiveRiskOrder(activeCore).risk_editable,false);
  assert.equal(ctx.effectiveRiskOrder(activeCore).core_profit_lock_giveback_ratio,activeCore.profit_lock_giveback_ratio);
  ctx.renderRiskEditor(); // polling must not reopen the form
  assert.equal(get('risk-editor').hidden,true);
  assert.equal(chartOrders.at(-1),null);
  await ctx.saveRisk({preventDefault(){}});
  assert.equal(calls.length,savedCalls);
  ctx.openRiskEditor(core.id);
  assert.equal(get('risk-editor').hidden,false);
  assert.equal(get('risk-core-giveback-number').value,80);
  assert.equal(chartOrders.at(-1).id,core.id);
  assert.equal(chartOrders.at(-1).core_profit_lock_giveback_ratio,.8);
  assert.equal(calls.length,savedCalls);
  ctx.openRiskEditor('b');
  ctx.renderRiskEditor();
  assert.equal(get('risk-core-giveback-number').disabled,true);
  const boxCalls=calls.length;
  const wave=ctx.state.orders.find(item=>item.id==='b');
  Object.assign(wave,{action:'Sell',contract_code:'TMFL6',box_exit_default_percent:33});
  ctx.changeRiskMode('b','box');
  assert.equal(calls.length,boxCalls);
  assert.equal(ctx.riskDrafts.get('b').box_exit.retest_percent,33);
  assert.equal(get('risk-save').disabled,true);
  ctx.updateRiskDraft('b',{box_exit:{...ctx.riskDrafts.get('b').box_exit,
    top:40800,bottom:40458,start_time:10,end_time:20}});
  assert.match(get('risk-box-preview').textContent,/40571/);
  assert.equal(get('risk-breakeven').disabled,true);
  assert.equal(get('risk-profit-lock').disabled,true);
  ctx.closeRiskEditor();
  assert.equal(chartOrders.at(-1),null);
  assert.equal(calls.length,boxCalls);
  ctx.openRiskEditor('b');
  await ctx.saveRisk({preventDefault(){}});
  assert.equal(calls.at(-1).payload.take_profit_mode,'box');
  assert.equal(calls.at(-1).payload.profit_lock_enabled,false);
  assert.equal(calls.at(-1).payload.breakeven_enabled,false);
  assert.equal(calls.at(-1).payload.target_price,null);
  assert.equal(calls.at(-1).payload.stop_price,19000);
  assert.equal(calls.at(-1).payload.box_exit.retest_percent,33);
  // SQLite-backed box_previous_exit stores flags as 0/1. Switching back to
  // Target/Stop must send strict JSON booleans without changing either choice.
  for (const side of ['Sell','Buy']) {
    for (const flag of [0,1]) {
      const savedBox=ctx.state.orders.find(item=>item.id==='b');
      Object.assign(savedBox,{action:side,take_profit_mode:'box',
        box_previous_exit:{target_price:21000,breakeven_enabled:flag,profit_lock_enabled:1-flag}});
      ctx.riskDrafts.delete('b');
      ctx.openRiskEditor('b');
      ctx.changeRiskMode('b',null);
      assert.equal(ctx.riskDrafts.get('b').breakeven_enabled,Boolean(flag));
      assert.equal(ctx.riskDrafts.get('b').profit_lock_enabled,Boolean(1-flag));
      // Also tolerate an already-open draft containing numeric flags.
      ctx.updateRiskDraft('b',{breakeven_enabled:flag,profit_lock_enabled:1-flag});
      await ctx.saveRisk({preventDefault(){}});
      assert.equal(calls.at(-1).payload.take_profit_mode,'standard');
      assert.equal(calls.at(-1).payload.breakeven_enabled,Boolean(flag));
      assert.equal(calls.at(-1).payload.profit_lock_enabled,Boolean(1-flag));
      assert.equal(typeof calls.at(-1).payload.breakeven_enabled,'boolean');
      assert.equal(typeof calls.at(-1).payload.profit_lock_enabled,'boolean');
    }
  }
  assert.ok(!source.includes('<table>'));
  console.log('Risk editor: order isolation, numeric/slider sync, invalid input, close/reopen and no implicit saves passed');
})().catch((error) => { console.error(error); process.exitCode = 1; });
