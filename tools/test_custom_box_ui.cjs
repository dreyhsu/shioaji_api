// Offline DOM/canvas/API interactions; never connects to a service or broker.
const assert=require('node:assert/strict');
const fs=require('node:fs');
const vm=require('node:vm');
class Element {
  constructor() {this.handlers={};this.children=[];this.hidden=false;this.value='';this.checked=false;
    this.dataset={};this.style={};this.classList={add(){},remove(){}};}
  addEventListener(kind,fn) {(this.handlers[kind] ||= []).push(fn);}
  async fire(kind,extra={}) {for(const fn of this.handlers[kind]||[]) await fn({button:0,
    preventDefault(){},stopImmediatePropagation(){},target:this,...extra});}
  appendChild(child) {this.children.push(child);}
  replaceChildren() {this.children=[];}
  getBoundingClientRect() {return {left:0,top:0};}
  closest() {return this.dataset.boxId ? this : null;}
}
(async()=>{
  const ids=['chart','draw-custom-box','custom-box-status','custom-box-editor','custom-box-label',
    'custom-box-top','custom-box-bottom','custom-box-enabled','custom-box-list','custom-box-cancel','custom-box-save',
    'custom-box-core-direction','custom-box-core-distance','custom-box-core-preview'];
  const elements=Object.fromEntries(ids.map(id=>[id,new Element()]));
  const doc=new Element();doc.getElementById=id=>elements[id];doc.createElement=()=>new Element();
  const saved=new Map(),calls=[],paint=[];let code='TMFR1',frame='15m',primitive,cancelled=0;
  let failResponse=false;
  const fetch=async(url,options={})=>{
    calls.push({url,method:options.method||'GET'});
    const key=url.split('/').pop().split('?')[0];
    if (!options.method) return {ok:true,json:async()=>[...saved.values()].filter(b=>b.code===code)};
    if (options.method==='DELETE') {saved.delete(key);return {ok:true,json:async()=>({deleted:key})};}
    const body=JSON.parse(options.body),old=saved.get(body.id);
    if(old && body.revision!==old.revision) {
      const same=Object.keys(body).every(k=>k==='revision'||JSON.stringify(body[k])===JSON.stringify(old[k]));
      if(!same) return {ok:false,status:409,json:async()=>({detail:'版本衝突'})};
      return {ok:true,json:async()=>old};
    }
    const result={...body,revision:(old?.revision||0)+1};saved.set(body.id,result);
    if(failResponse) {failResponse=false;throw new Error('lost response');}
    return {ok:true,json:async()=>result};
  };
  const canvas=new Proxy({}, {get:(target,key)=>target[key] ||= (...args)=>paint.push([key,...args])});
  const chart={timeScale:()=>({timeToIndex:t=>t,logicalToCoordinate:t=>t})};
  const series={attachPrimitive:p=>{primitive=p;p.attached({requestUpdate(){}});},priceToCoordinate:p=>50000-p};
  const context={window:{},document:doc,crypto:{randomUUID:()=> '11111111-1111-4111-8111-111111111111'},
    fetch,confirm:()=>true,console};
  vm.runInNewContext(fs.readFileSync(require('node:path').join(__dirname,'../src/web/custom_box_chart.js'),'utf8'),context);
  const api=context.window.CustomBoxChart.attach(chart,series,elements.chart,{
    code:()=>code,timeframe:()=>frame,busy:()=>false,cancelOthers:()=>cancelled++,
    anchor:(x,y)=>({time:x,price:50000-y})});
  const click=async(x,y)=>{await elements.chart.fire('pointerdown',{clientX:x,clientY:y});
    await elements.chart.fire('pointerup',{clientX:x,clientY:y});};
  await elements['draw-custom-box'].fire('click');assert(api.isDrawing());assert.equal(cancelled,1);
  await click(100,7850);await click(300,8800);
  assert(!api.isDrawing());assert.equal(saved.size,0);assert.equal(elements['custom-box-editor'].hidden,false);
  assert.equal(elements['custom-box-top'].value,42150);assert.equal(elements['custom-box-bottom'].value,41200);
  assert.equal(elements['custom-box-core-direction'].value,'off');
  assert.equal(elements['custom-box-core-distance'].value,30);
  assert.equal(elements['custom-box-core-distance'].disabled,true);
  elements['custom-box-core-direction'].value='short';await elements['custom-box-core-direction'].fire('input');
  elements['custom-box-core-distance'].value='45';await elements['custom-box-core-distance'].fire('input');
  assert.match(elements['custom-box-core-preview'].textContent,/空方底單追蹤高點 42150/);
  assert.match(elements['custom-box-core-preview'].textContent,/42105～42195/);
  assert.equal(saved.size,0);
  elements['custom-box-label'].value='<safe>';await elements['custom-box-label'].fire('input');
  failResponse=true;await elements['custom-box-editor'].fire('submit');
  assert.equal(saved.size,1);assert.equal(elements['custom-box-editor'].hidden,false);
  await elements['custom-box-editor'].fire('submit'); // retry same ID after unknown response
  assert.equal(saved.size,1);assert.equal(elements['custom-box-editor'].hidden,true);
  assert.deepEqual([...saved.values()][0].core_tracking,{direction:'short',distance_points:45});
  for(const next of ['1m','5m','15m','1h']) {
    frame=next;await api.reload();paint.length=0;
    primitive.paneViews()[0].renderer().draw({useMediaCoordinateSpace:fn=>fn({context:canvas,mediaSize:{width:1200,height:900}})});
    assert(paint.some(p=>p[0]==='strokeRect'),'box visible in '+next);
    assert(paint.some(p=>p[0]==='fillText'&&p[1].includes('<safe>')));
    assert.equal(paint.filter(p=>p[0]==='fillRect').length,1,'tracking adds no shading over candles');
    assert.equal(paint.filter(p=>p[0]==='lineTo').length,2,'only the original box boundaries extend across the chart');
    assert(!paint.some(p=>p[0]==='fillText'&&p[1].includes('底單追蹤')),'tracking details stay in the editor/list');
  }
  const button=action=>elements['custom-box-list'].children[0].children.find(b=>b.dataset.action===action);
  await elements['custom-box-list'].fire('click',{target:button('edit')});
  elements['custom-box-top'].value='42200';await elements['custom-box-top'].fire('input');
  assert.match(elements['custom-box-core-preview'].textContent,/42155～42245/);
  elements['custom-box-core-direction'].value='long';await elements['custom-box-core-direction'].fire('input');
  assert.match(elements['custom-box-core-preview'].textContent,/多方底單追蹤低點 41200/);
  assert.equal([...saved.values()][0].core_tracking.direction,'short');
  assert.equal([...saved.values()][0].top,42150);
  await api.reload();assert.equal(elements['custom-box-top'].value,'42200','refresh retains draft');
  assert.equal(elements['custom-box-core-direction'].value,'long','refresh retains tracking draft');
  await elements['custom-box-editor'].fire('submit');assert.equal([...saved.values()][0].top,42200);
  assert.equal([...saved.values()][0].core_tracking.direction,'long');
  await elements['custom-box-list'].fire('click',{target:button('edit')});
  elements['custom-box-core-distance'].value='-1';await elements['custom-box-core-distance'].fire('input');
  const beforeInvalid=calls.length;await elements['custom-box-editor'].fire('submit');
  assert.equal(calls.length,beforeInvalid,'invalid draft does not send');
  await elements['custom-box-cancel'].fire('click');
  await elements['custom-box-list'].fire('click',{target:button('toggle')});
  assert.equal([...saved.values()][0].enabled,false);
  await elements['custom-box-list'].fire('click',{target:button('toggle')});
  assert.equal([...saved.values()][0].enabled,true);
  await elements['draw-custom-box'].fire('click');await doc.fire('keydown',{key:'Escape'});
  assert(!api.isDrawing());assert.equal(saved.size,1);
  code='TMFL6';api.changed();await api.reload();assert.equal(elements['custom-box-list'].children.length,0);
  code='TMFR1';api.changed();await api.reload();
  await elements['custom-box-list'].fire('click',{target:button('delete')});assert.equal(saved.size,0);
  assert(!calls.some(c=>c.url.includes('/trading/')));
  console.log('Custom notification boxes: drawing, explicit save, unknown-response retry, 4 frames, draft refresh, edit, pause, delete, Escape and product isolation passed');
})().catch(error=>{console.error(error);process.exitCode=1;});
