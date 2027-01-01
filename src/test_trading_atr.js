// Offline checks against the actual trading UI functions; no network/startup.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const elements = new Map();
let action = 'Buy';
function element(id) {
  if (!elements.has(id)) elements.set(id, {value: '', textContent: '', innerHTML: '',
    querySelector: () => ({dataset: {action}}), querySelectorAll: () => [],
    classList: {toggle() {}}, replaceChildren() {}});
  return elements.get(id);
}
const source = fs.readFileSync(__dirname + '/web/trading.js', 'utf8');
const start = source.indexOf("  $('trade-price-type').addEventListener");
assert.ok(start > 0);
const context = vm.createContext({console, document: {getElementById: element}, window: {}});
vm.runInContext(source.slice(0, start) + '\n globalThis.testUI = {state, riskValues, renderPreview, renderEntry, setMode, enableEntry() { entryEnabled = true; }}; })();', context);
const {state, riskValues, renderPreview} = context.testUI;
Object.assign(state, {atr: 120, contracts: [{code: 'TMF209912'}], connected: true,
  manualReady: true, stopAtrMultiplier: 1, targetAtrMultiplier: 3});
element('trade-contract').value = 'TMF209912';
element('trade-price-type').value = 'LMT';
element('trade-price').value = '20000';
for (const side of ['Buy', 'Sell']) {
  action = side;
  renderPreview();
  assert.match(element('trade-preview').innerHTML, side === 'Buy' ? /19,880/ : /20,120/);
  assert.match(element('trade-preview').innerHTML, side === 'Buy' ? /20,360/ : /19,640/);
  const order = {action: side, atr: 120, avg_fill_price: 20000,
    stop_atr_multiplier: .75, target_atr_multiplier: 2.5};
  let draft = riskValues(order);
  assert.equal(draft.stop_price, side === 'Buy' ? 19910 : 20090);
  assert.equal(draft.target_price, side === 'Buy' ? 20300 : 19700);
  draft = riskValues({...order, stop_price: 19999, target_price: 20400});
  assert.equal(draft.stop_price, 19999);
  assert.equal(draft.target_price, 20400);
  assert.equal(riskValues({...order, position_role: 'core'}).target_price, null);
  assert.equal(riskValues({...order, position_role: 'core', core_risk_version:2, target_price:21200}).target_price,21200);
}
state.atr = 0;
state.liveTickTrading = true;
renderPreview();
assert.match(element('trade-preview').textContent, /ATR 待初始化/);
assert.equal(element('trade-submit').disabled, false);
console.log('Trading ATR UI passed: configured previews, saved order defaults, core target and pending ATR.');

element('trade-position-role').value = 'core';
element('entry-position-role').value = 'core';
element('entry-quantity').value = '1';
element('entry-curve').value = '1';
state.curves = [{id: 1}];
context.testUI.enableEntry();
for (const side of ['Buy', 'Sell']) {
  action = side;
  state.coreSupertrends = {TMF209912: {value: side === 'Buy' ? 19000 : 21000,
    direction: side === 'Buy' ? -1 : 1, source_time: '2026-12-02 04:00:00'}};
  renderPreview();
  assert.equal(element('trade-submit').disabled, false);
  assert.doesNotMatch(element('trade-preview').textContent, /方向不符/);
  context.testUI.renderEntry();
  assert.equal(element('entry-arm').disabled, false);
}
state.manualReady = false;
renderPreview();
assert.equal(element('trade-submit').disabled, true);
state.connected = false;
context.testUI.renderEntry();
assert.equal(element('entry-arm').disabled, true);
console.log('Core UI accepts either SuperTrend direction and retains live trading gates.');

context.testUI.setMode({connected: false, session_present: true, broker_ready: false,
  reconciliation_error: 'App 委託交易日尚未確認，等待券商回報'});
assert.match(element('trade-connection').textContent, /帳戶連線已建立.*等待券商/);
assert.match(element('trade-gate-error').textContent, /交易日尚未確認/);
assert.equal(element('trade-submit').disabled, true);
context.testUI.setMode({connected: false, session_present: true, broker_ready: false,
  error: 'trade 背景快照已過期'});
assert.equal(element('trade-connection').textContent, 'trade 背景快照已過期');
context.testUI.setMode({connected: false, session_present: false});
assert.equal(element('trade-connection').textContent, '尚未連線');
console.log('Connection UI distinguishes broker reconciliation from absent or stale connections.');
