// Display-only Fibonacci references use the saved position peak, never chart OHLC.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const ctx = {window:{}};
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(path.join(__dirname,'../src/web/core_fibonacci.js'),'utf8'),ctx);
const {model,draw} = ctx.window.CoreFibonacci;
const core = {id:'core',position_role:'core',action:'Buy',avg_fill_price:20000,
  filled_quantity:1,exit_filled_quantity:0,profit_lock_peak_points:1000,contract_tick:1,
  profit_lock_giveback_ratio:.5};
for (const [action,direction] of [['Buy',1],['Sell',-1]]) {
  const data = model({...core,action,last_quote:20000});
  assert.equal(data.extreme,20000+direction*1000);
  assert.deepEqual(Array.from(data.levels,(v)=>Math.round(v.percent*10)/10),[0,23.6,38.2,50,61.8,78.6,100]);
  for (const row of data.levels) {
    assert.ok(Math.abs(row.price-(20000+direction*1000*(1-row.ratio)))<1e-8);
    assert.equal(row.retained,1000*(1-row.ratio));
  }
  assert.equal(data.levels[0].price,data.extreme);
  assert.equal(data.levels.at(-1).price,20000);
  for (const ratio of [.3,.7,.8,.618]) {
    const draft = model({...core,action,core_profit_lock_giveback_ratio:ratio});
    assert.equal(draft.selected.ratio,ratio);
    assert.equal(draft.selected.tickPrice,20000+direction*Math.round(1000*(1-ratio)));
    assert.equal(core.profit_lock_giveback_ratio,.5);
  }
}
for (const peak of [0,499,500,null,undefined,NaN,Infinity]) {
  assert.equal(model({...core,profit_lock_peak_points:peak}),null);
}
assert.ok(model({...core,profit_lock_peak_points:501}));
assert.ok(model({...core,profit_lock_peak_points:501,last_quote:19000})); // peak survives retracement
for (const patch of [{position_role:'swing'},{filled_quantity:0},{exit_filled_quantity:1},
  {avg_fill_price:null},{broker_octype:'Cover'}]) assert.equal(model({...core,...patch}),null);
const partial = model({...core,filled_quantity:3,exit_filled_quantity:2});
assert.equal(partial.peak,1000); // per contract, not multiplied by quantity
assert.equal(model({...core,profit_lock_peak_points:501,contract_tick:5,core_profit_lock_giveback_ratio:.618}).selected.tickPrice,20195);
assert.equal(model({...core,action:'Sell',profit_lock_peak_points:501,contract_tick:5,core_profit_lock_giveback_ratio:.618}).selected.tickPrice,19805);

const labels=[],segments=[];
const canvas = {save(){},restore(){},beginPath(){},rect(){},clip(){},setLineDash(){},
  moveTo(x,y){segments.push([x,y]);},lineTo(x,y){segments.push([x,y]);},stroke(){},fillRect(){},
  measureText(text){return {width:text.length*6};},fillText(text){labels.push(text);}};
const scope = {context:canvas,mediaSize:{width:1000,height:400}};
const series = {priceToCoordinate:(price)=>350-(price-20000)/4};
draw(scope,series,{...core,profit_lock_peak_points:500});
assert.equal(labels.length,0);
draw(scope,series,core);
assert.equal(labels.length,7);
assert.match(labels[0],/最大浮盈/);
assert.match(labels.at(-1),/進場/);
assert.ok(segments.every(([x,y])=>Number.isFinite(x+y)));
const chartSource = fs.readFileSync(path.join(__dirname,'../src/web/lwc_app.js'),'utf8');
const autoscale = chartSource.slice(chartSource.indexOf('function tradeLevelAutoscaleInfo('),chartSource.indexOf('function setTradeOrder('));
ctx.tradeOrder = {...core,target_price:20100,stop_price:19900};
vm.runInContext(autoscale,ctx);
const info = ctx.tradeLevelAutoscaleInfo(()=>({priceRange:{minValue:19990,maxValue:20010}}));
assert.equal(info.priceRange.maxValue,21000);
ctx.tradeOrder = {...core,position_role:'swing',target_price:20100,stop_price:19900};
assert.equal(ctx.tradeLevelAutoscaleInfo(()=>({priceRange:{minValue:19990,maxValue:20010}})).priceRange.maxValue,20100);
// Closing must tear down all order overlays and release their autoscale range.
vm.runInContext(fs.readFileSync(path.join(__dirname,'../src/web/pnl_primitive.js'),'utf8'),ctx);
const indicatorLine = {name:'existing-indicator'};
const priceLines = new Set([indicatorLine]);
let redraws = 0;
ctx.document = {getElementById:()=>({textContent:'',classList:{remove(){},toggle(){}}})};
ctx.tradePriceLines = {entry:null,stop:null,target:null};
ctx.tradeLevelScaleKey = null;
ctx.tradeOrder = null;
ctx.tradePnlHovered = false;
ctx.boxExitDrawing = null;
ctx.candles = {
  applyOptions(options){this.autoscale = options.autoscaleInfoProvider;},
  createPriceLine(options){const line={applyOptions(){}};priceLines.add(line);return line;},
  removePriceLine(line){assert.ok(priceLines.delete(line));},
};
ctx.pnlPrimitive = new ctx.window.PnlPrimitive();
ctx.pnlPrimitive.requestUpdate = ()=>redraws++;
vm.runInContext(chartSource.slice(chartSource.indexOf('function clearTradePriceLines('),chartSource.indexOf('function tradeLineHit(')),ctx);
const selected = {...core,quantity:1,stop_price:19000,target_price:22000,risk_editable:true};
ctx.setTradeOrder(selected);
assert.equal(priceLines.size,4);
assert.equal(ctx.pnlPrimitive.order,selected);
assert.equal(ctx.candles.autoscale(()=>({priceRange:{minValue:19990,maxValue:20010}})).priceRange.maxValue,22000);
const beforeClose = redraws;
ctx.setTradeOrder(null);
assert.equal(ctx.pnlPrimitive.order,null); // removes P/L fill and Fibonacci together
assert.equal(priceLines.size,1);
assert.ok(priceLines.has(indicatorLine));
assert.ok(redraws>beforeClose);
const originalRange = {priceRange:{minValue:19990,maxValue:20010}};
assert.equal(ctx.candles.autoscale(()=>originalRange),originalRange);
ctx.pnlPrimitive.draw({context:{},mediaSize:{width:1000,height:400}}); // no draw calls after closing
ctx.setTradeOrder(null); // polling while closed must remain empty
assert.equal(priceLines.size,1);
ctx.setTradeOrder(selected);
assert.equal(priceLines.size,4);
assert.equal(ctx.pnlPrimitive.order,selected);
console.log('Core Fibonacci: >500 threshold, long/short levels, saved tick peaks, slider draft, rounding, canvas and autoscale passed');
