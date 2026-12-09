const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const keys = {}, handlers = {};
const context = {window:{},document:{addEventListener:(name,fn)=>keys[name]=fn}};
vm.createContext(context);
vm.runInContext(fs.readFileSync(path.join(__dirname,'../src/web/box_exit_chart.js'),'utf8'),context);
const {model,attach}=context.window.BoxExitChart;
const short={id:'s',action:'Sell',contract_code:'TMFL6',contract_tick:1,take_profit_mode:'box',
  box_exit:{contract_code:'TMFL6',top:40800,bottom:40458,retest_percent:33,start_time:10,end_time:20}};
assert.equal(model(short).price,40571);
assert.equal(model({...short,action:'Buy'}).price,40687);
for (const patch of [{take_profit_mode:'standard'},{contract_code:'TMFR1'},
    {box_exit:{...short.box_exit,top:40458}}, {box_exit:{...short.box_exit,retest_percent:101}},
    {box_exit:{...short.box_exit,retest_percent:null}}]) assert.equal(model({...short,...patch}),null);
const labels=[],hints=[];
const canvas={save(){},restore(){},beginPath(){},rect(){},clip(){},fillRect(){},strokeRect(){},
  setLineDash(){},moveTo(){},lineTo(){},stroke(){},fillText(text){labels.push(text);}};
let primitive,code='TMFL6';
const chart={timeScale:()=>({timeToIndex:t=>t,logicalToCoordinate:t=>t*10})};
const series={attachPrimitive:p=>{primitive=p;p.attached({requestUpdate(){}});},priceToCoordinate:p=>41000-p};
const element={style:{},addEventListener:(name,fn)=>handlers[name]=fn,
  getBoundingClientRect:()=>({left:0,top:0})};
const api=attach(chart,series,element,{code:()=>code,timeframe:()=> '15m',
  anchor:(x,y)=>({time:x,price:y}),hint:text=>hints.push(text)});
api.setOrder(short);
const draw=()=>primitive.paneViews()[0].renderer().draw({useMediaCoordinateSpace:fn=>fn({context:canvas,mediaSize:{width:736,height:600}})});
draw();assert.match(labels.at(-1),/33%.*40571/);
const count=labels.length;code='TMFR1';draw();assert.equal(labels.length,count);
code='TMFL6';
const selections=[];
const event=(x,y)=>({button:0,clientX:x,clientY:y,preventDefault(){},stopImmediatePropagation(){}});
api.begin(short,b=>selections.push(b));
handlers.pointerup(event(10,40800));assert.equal(selections.length,0);
handlers.pointerup(event(20,40458));assert.equal(selections.length,1);
assert.equal(selections[0].top,40800);assert.equal(selections[0].bottom,40458);
assert.equal(selections[0].contract_code,'TMFL6');
api.begin(short,b=>selections.push(b));keys.keydown({key:'Escape',preventDefault(){}});
handlers.pointerup(event(30,41000));assert.equal(selections.length,1);
api.begin(short,b=>selections.push(b));api.setOrder(null);
handlers.pointerup(event(40,41200));assert.equal(selections.length,1);
console.log('Box exit chart: monthly identity, mirrored boundaries, rendering, two-corner drawing, Escape and hidden editor passed');
