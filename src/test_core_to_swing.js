// Exercise the actual UI handlers offline; broker transport stays stubbed.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const elements = new Map();
const confirmations = [];
const requests = [];
let accept = true;
let fail = false;
let failureDetail = '風控已更新';
function element(id) {
  if (!elements.has(id)) elements.set(id, {
    value: '', textContent: '', innerHTML: '', open: false,
    classList: {toggle() {}}, querySelectorAll: () => [],
    addEventListener(name, listener) { this[name] = listener; },
    showModal() {
      confirmations.push(element('trade-confirm-summary').textContent);
      this.returnValue = accept ? 'confirm' : 'cancel';
      this.close();
    },
  });
  return elements.get(id);
}
const context = vm.createContext({console, document: {getElementById: element,
  createElement: () => ({textContent: '', get innerHTML() { return this.textContent.replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;'); }})}, window: {},
  transport: async (url, options) => {
    requests.push({url, ...options, payload: JSON.parse(options.body)});
    return {ok: !fail, json: async () => fail ? {detail: failureDetail} : {id: 'core-a'}};
  }});
const source = fs.readFileSync(__dirname + '/web/trading.js', 'utf8');
const start = source.indexOf("  $('trade-price-type').addEventListener");
assert.ok(start > 0);
vm.runInContext(source.slice(0, start) + `
  tradeFetch = (...args) => globalThis.transport(...args);
  refreshTrading = async () => { if (globalThis.failRefresh) throw new Error('read failed'); };
  globalThis.testUI = {state, renderOrders, positionAction, riskDrafts, riskSaving, positionBusy, positionErrors, acceptOrders};
})();`, context);
const ui = context.testUI;
const row = {id: 'core-a', position_role: 'core', active: 1, strategy_managed: true,
  action: 'Buy', contract_code: 'TMF209912', quantity: 1, filled_quantity: 1, exit_filled_quantity: 0,
  manageable_quantity: 1, avg_fill_price: 20000, stop_price: 19760, target_price: 21200,
  profit_lock_peak_points: 800, entry_status: 'Filled', risk_revision: 7, position_revision: 'position-1',
  swing_conversion_preview: {atr: 120, stop_price: 19940, target_price: 20240, pending_atr: false}};

async function run() {
  ui.state.orders = [row];
  ui.renderOrders();
  assert.match(element('managed-orders').innerHTML, /data-swing-position="core-a"/);
  assert.match(element('managed-orders').innerHTML, /轉為波段單/);
  assert.equal(requests.length, 0); // Rendering and refresh never convert.
  accept = false;
  await ui.positionAction(row, 'swing');
  assert.equal(requests.length, 0);
  accept = true;
  await ui.positionAction(row, 'swing');
  assert.equal(requests.length, 1);
  assert.equal(requests[0].url, '/api/trading/positions/core-a/swing');
  assert.equal(requests[0].method, 'PUT');
  assert.deepEqual(requests[0].payload, {position_revision: 'position-1', confirmed: true, risk_revision: 7, expected_atr: 120});
  assert.match(confirmations.at(-1), /保留成本/);
  assert.match(confirmations.at(-1), /停損 0.5 ATR、停利 2 ATR/);
  assert.match(confirmations.at(-1), /19,760 → 19,940/);
  assert.match(confirmations.at(-1), /21,200 → 20,240/);
  assert.match(confirmations.at(-1), /停用底單 SuperTrend/);
  assert.match(element('trade-message').textContent, /已轉為波段單/);
  assert.equal(ui.state.editingId, null);
  assert.equal(ui.positionBusy.size, 0);
  ui.riskSaving.add(row.id);
  await ui.positionAction(row, 'swing');
  assert.equal(requests.length, 1);
  ui.riskSaving.clear();

  ui.riskDrafts.set(row.id, {risk_revision: 6, stop_price: 19900});
  await ui.positionAction({...row, take_profit_mode: 'box', box_exit: {retest_percent: 33}}, 'swing');
  assert.match(confirmations.at(-1), /保留已儲存箱體、33%/);
  assert.equal(ui.riskDrafts.get(row.id).risk_revision, 6); // Unsaved draft stays stale.
  fail = true;
  await ui.positionAction(row, 'swing');
  assert.match(element('trade-message').textContent, /轉為波段單未完成：風控已更新/);
  assert.match(element('managed-orders').innerHTML, /role="alert".*風控已更新/);
  assert.match(element('managed-orders').innerHTML, /取得最新預覽/);
  assert.equal(ui.positionBusy.size, 0);
  ui.state.reconciliationError = '券商進場批次待核對';
  for (const [detail, hint] of [
    ['券商委託／部位核對尚未完成', /目前核對原因：券商進場批次待核對.*等待券商核對完成/],
    [{code: 'risk_conflict', message: '底單預覽的 ATR、SuperTrend 或保護價已更新，請重新核對'}, /取得最新預覽.*ATR/],
    ['月份合約有效 tick 或即時來源健康尚未就緒', /有效即時行情恢復/],
    ['此部位已有平倉流程，不能切換底單', /既有平倉結果/],
    ['指令 abc 回應中斷，結果待確認', /結果未確認前不要重複操作/],
    ['其他原因 <broker>', /&lt;broker&gt;/],
  ]) {
    failureDetail = detail;
    const before = requests.length;
    await ui.positionAction(row, 'swing');
    assert.equal(requests.length, before + 1); // Refresh never retries a mutation.
    assert.match(element('managed-orders').innerHTML, hint);
    const retained = ui.positionErrors.get(row.id);
    ui.acceptOrders([{...row}]); // A timer refresh preserves this order's reason.
    ui.renderOrders();
    assert.equal(ui.positionErrors.get(row.id), retained);
    assert.match(element('managed-orders').innerHTML, hint);
    ui.state.orders = [{...row, id: 'other-order'}];
    ui.renderOrders();
    assert.doesNotMatch(element('managed-orders').innerHTML, /position-error/);
    ui.state.orders = [row];
  }
  // Both conversion directions report the backend reason beside the order.
  failureDetail = '券商委託／部位核對尚未完成';
  const wave = {...row, position_role: 'swing'};
  ui.state.orders = [wave];
  await ui.positionAction(wave, 'core');
  assert.match(element('managed-orders').innerHTML, /設為底單未完成.*等待券商核對完成/);
  ui.acceptOrders([{...row, position_role: 'core'}]);
  assert.equal(ui.positionErrors.has(row.id), false); // A confirmed later snapshot resolves an uncertain conversion.
  fail = false;
  context.failRefresh = true;
  await ui.positionAction(wave, 'core');
  assert.equal(ui.positionErrors.has(row.id), false);
  assert.doesNotMatch(element('managed-orders').innerHTML, /position-error/);
  assert.match(element('trade-message').textContent, /操作已成功.*畫面狀態更新失敗/);
  context.failRefresh = false;
  for (const patch of [{close_attempt: {state: 'Submitted'}}, {triggered_at: 'now'},
      {entry_status: 'PartFilled'}, {active: 0}, {manageable_quantity: 0}]) {
    ui.state.orders = [{...row, ...patch}];
    ui.renderOrders();
    assert.doesNotMatch(element('managed-orders').innerHTML, /data-swing-position/);
  }
  ui.state.orders = [{...row, position_role: 'swing'}];
  ui.renderOrders();
  assert.match(element('managed-orders').innerHTML, /data-core-position/);
  console.log('Core to swing UI passed: explicit confirmation, payload, drafts, box, gates and failures.');
}
run().catch(error => { console.error(error); process.exitCode = 1; });
