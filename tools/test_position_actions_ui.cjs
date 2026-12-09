// Exercise real UI confirmation and request handling without a broker/browser.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync(require('node:path').join(__dirname,'../src/web/trading.js'),'utf8');
const action = source.slice(source.indexOf('  async function positionAction('),source.indexOf('  function selectOrder('));
const calls = [], confirmations = [], messages = [];
let confirm = true;
const ctx = {
  state:{ simulation:true,mock:false,orders:[],coreSupertrends:{MONTH:{value:19000,source_time:'2026-11-24 10:00'}},corePolicy:{} },
  positionBusy:new Set(),riskErrors:new Map(),riskDrafts:new Map(),renderOrders(){},number:String,
  confirmOperation: async(text)=>{confirmations.push(text);return confirm;},
  tradeFetch:async(url,options)=>{calls.push({url,...options});return {ok:true,json:async()=>({id:'core_new'})};},
  message:(...args)=>messages.push(args),refreshTrading:async()=>{},
};
vm.createContext(ctx);vm.runInContext(source.slice(source.indexOf('  function coreStopPrice('),source.indexOf('  function renderPreview('))+action,ctx);
(async()=>{
  for(const role of ['swing','core']){
    const order={id:role,position_role:role,position_revision:'quantity-version',contract_code:'MONTH',action:'Buy',manageable_quantity:2};
    await ctx.positionAction(order,false);
    const request=calls.at(-1);
    assert.equal(request.url,`/api/trading/positions/${role}/close`);
    assert.equal(request.method,'POST');
    assert.deepEqual(JSON.parse(request.body),{position_revision:'quantity-version',confirmed:true});
    assert.match(confirmations.at(-1),/MKT \/ IOC/);
    assert.match(confirmations.at(-1),/剩餘 2 口/);
    assert.equal(ctx.positionBusy.size,0);
  }
  confirm=false;
  const order={id:'cancel',position_role:'swing',contract_code:'MONTH',action:'Sell',manageable_quantity:1};
  const count=calls.length;
  await ctx.positionAction(order,false);assert.equal(calls.length,count);
  confirm=true;
  await Promise.all([ctx.positionAction(order,false),ctx.positionAction(order,false)]);
  assert.equal(calls.length,count+1); // busy claim is taken before confirmation
  ctx.riskErrors.set('convert','Input should be a valid boolean');
  ctx.riskDrafts.set('convert',{risk_revision:3,stop_price:39300});
  ctx.state.editingId='convert';
  await ctx.positionAction({...order,id:'convert',position_revision:'new-version'},true);
  assert.equal(calls.at(-1).method,'PUT');
  assert.equal(calls.at(-1).url,'/api/trading/positions/convert/core');
  assert.match(confirmations.at(-1),/取消畫線停利/);
  assert.match(confirmations.at(-1),/10 ATR/);
  assert.equal(ctx.state.selectedId,'core_new');
  assert.equal(ctx.state.editingId,null);
  assert.equal(ctx.riskErrors.has('convert'),false);
  assert.equal(ctx.riskDrafts.get('convert').risk_revision,3);
  assert.equal(ctx.positionBusy.size,0);
  ctx.state.atr=9999;
  ctx.state.coreEntryAtr=300;
  ctx.state.coreSupertrends.MONTH={value:41366.32,direction:1,source_time:'2026-12-02 04:00:00'};
  await ctx.positionAction({...order,id:'short-42092',position_revision:'short-version',
    avg_fill_price:42092,stop_price:42577,contract_tick:1},true);
  const conversion=JSON.parse(calls.at(-1).body);
  assert.equal(conversion.expected_stop_price,42577);
  assert.equal(conversion.expected_atr,300);
  assert.match(confirmations.at(-1),/39092/);
  assert.match(confirmations.at(-1),/方向不同仍可轉換/);
  console.log('Position actions: both roles, confirmation cancellation, double click and core conversion passed');
})().catch((error)=>{console.error(error);process.exitCode=1;});
