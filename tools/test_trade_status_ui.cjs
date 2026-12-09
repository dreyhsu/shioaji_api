const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync(`${__dirname}/../src/web/trading.js`, 'utf8');
const elements = new Map();
const get = id => {
  if (!elements.has(id)) elements.set(id, {value:'', textContent:'', querySelector:()=>null});
  return elements.get(id);
};
const ctx = {state:{}, $:get, selectedContract:()=>({code:'TMFL6'}),
  renderEntry(){}, number:String, busy:false};
vm.createContext(ctx);
vm.runInContext(source.slice(source.indexOf('  function setMode('), source.indexOf('  async function loadContracts(')), ctx);
const info = {connected:true, market_quotes:{TMFL6:{fresh:true,price:39125,at:'15:18:24'}},
  manual_order_ready:{TMFL6:false}, reconciliation_error:'先前指令結果未確認'};
ctx.setMode(info);
assert.match(get('trade-connection').textContent, /39125/);
assert.equal(get('trade-gate-error').textContent, info.reconciliation_error);
assert.equal(get('trade-gate-error').hidden, false);
assert.equal(get('trade-submit').disabled, true);
ctx.setMode({...info, reconciliation_error:null, manual_order_ready:{TMFL6:true}});
assert.equal(get('trade-gate-error').textContent, '');
assert.equal(get('trade-gate-error').hidden, true);
assert.equal(get('trade-submit').disabled, false);
console.log('Trade status: quote retained, gate error separate, submit gate preserved, stale error cleared');
