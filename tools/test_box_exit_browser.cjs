// Real chart/DOM interaction with intercepted APIs; no service or broker is contacted.
const assert=require('node:assert/strict');
const fs=require('node:fs');
const path=require('node:path');
const {chromium}=require('playwright');
const root=path.join(__dirname,'../src/web');
const bars=Array.from({length:100},(_,i)=>({time:1796604300+i*900,open:40600+(i%5)*30,
  high:40820+(i%5)*30,low:40300+(i%5)*30,close:40620+(i%5)*30}));
let order={id:'wave',code:'TMFR1',contract_code:'TMFL6',action:'Sell',quantity:1,filled_quantity:1,
  simulation:true,price_type:'MKT',order_type:'IOC',broker_octype:'New',created_at:'2026-12-04 22:00:09',
  exit_filled_quantity:0,manageable_quantity:1,avg_fill_price:40618,stop_price:41114,target_price:39626,
  active:1,auto_exit:1,breakeven_enabled:1,profit_lock_enabled:1,risk_revision:1,contract_tick:1,
  entry_status:'Filled',position_role:'swing',atr:330,curve_id:null,take_profit_mode:'standard',
  box_exit_default_percent:33,breakeven_trigger_points:300,breakeven_offset_points:30};
const saved=[];
(async()=>{
  const browser=await chromium.launch({headless:true,...(process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH
    ? {executablePath:process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH} : {})});
  try {
    const page=await browser.newPage({viewport:{width:1440,height:1100}});
    const errors=[];page.on('pageerror',error=>errors.push(error.message));
    await page.route('**/*',async route=>{
      const url=new URL(route.request().url());
      if(url.hostname!=='localhost') return route.abort();
      const p=url.pathname;
      if(p.startsWith('/static/')) {
        const filename=path.basename(p);
        const mime=filename.endsWith('.css')?'text/css':'text/javascript';
        return route.fulfill({contentType:mime,body:fs.readFileSync(path.join(root,filename),'utf8')});
      }
      if(p==='/') return route.fulfill({contentType:'text/html',body:fs.readFileSync(path.join(root,'lwc.html'),'utf8').replaceAll('{{default_entry_quantity}}','2')});
      let result={};
      if(p==='/api/dashboard-config') result={default_timeframe:'15m',history_days:30,initial_bars:100,
        refresh_seconds:60,curve_hover_pixels:8,timeframes:Object.fromEntries(['1m','5m','15m','1h'].map(t=>[t,{visible_bars:100,load_bars:300}]))};
      else if(p==='/api/chart') result={code:url.searchParams.get('code')||'TMFR1',timeframe:'15m',
        bars,series:[],boxes:[],gaps:[],trendlines:[],supertrend:{data:[]},supertrend_ai:null};
      else if(p==='/api/state') result={code:'TMFR1',last_price:40300,hourly_atr:330,hourly_bars:100,
        in_session:true,sides:{support:null,resistance:null}};
      else if(p==='/api/trading/status') result={simulation:true,connected:true,broker_ready:true,
        orders:[order],
        auto_exit_enabled:true,auto_entry_enabled:false,manual_order_ready:true,market_quotes:{TMFL6:{price:40300}},
        entry_contracts:[{code:'TMFL6',symbol:'TMF202612',name:'微台',delivery_month:'202612',tick:1}],curve_entry:{state:'idle'}};
      else if(p==='/api/trading/contracts') result=[{code:'TMFL6',name:'微台',delivery_month:'202612',tick:1}];
      else if(p==='/api/trading/orders') result=[order];
      else if(p==='/api/trendlines') result=[];
      else if(p==='/api/trading/orders/wave/risk-settings') {
        const body=route.request().postDataJSON();saved.push(body);
        assert.equal(body.take_profit_mode,'box');
        order={...order,...body,risk_revision:order.risk_revision+1,box_exit_price:40571};result=order;
      }
      return route.fulfill({contentType:'application/json',body:JSON.stringify(result)});
    });
    await page.goto('http://localhost:18769/');
    try { await page.locator('[data-edit-risk="wave"]').click({timeout:10000}); }
    catch(error) { throw new Error(`${error.message}\nPage errors: ${errors.join('; ')}\n${await page.locator('body').innerText()}`); }
    await page.locator('#risk-mode').selectOption('box');
    await page.locator('#chart-code').filter({hasText:'TMFL6'}).waitFor();
    assert.equal(saved.length,0);
    assert.equal(await page.locator('#risk-save').isDisabled(),true);
    await page.locator('#risk-box-draw').click();
    await page.locator('#chart').click({position:{x:160,y:150}});
    await page.locator('#chart').click({position:{x:360,y:270}});
    await page.locator('#risk-box-top').fill('40800');
    await page.locator('#risk-box-bottom').fill('40458');
    await page.locator('#risk-box-percent').fill('33');
    assert.match(await page.locator('#risk-box-preview').textContent(),/40,571/);
    assert.equal(await page.locator('#risk-breakeven').isChecked(),false);
    assert.equal(await page.locator('#risk-profit-lock').isChecked(),false);
    await page.locator('#risk-close').click();
    assert.equal(saved.length,0);
    await page.locator('[data-edit-risk="wave"]').click();
    assert.equal(await page.locator('#risk-box-percent').inputValue(),'33');
    await page.locator('#risk-save').click();
    try { await page.waitForFunction(()=>document.querySelector('#trade-message').textContent.includes('已儲存'),{},{timeout:10000}); }
    catch(error) { throw new Error(`${error.message}\nSaved requests: ${saved.length}\n${await page.locator('#risk-editor').innerText()}\n${await page.locator('#trade-message').innerText()}\nErrors: ${errors.join('; ')}`); }
    assert.equal(saved.length,1);
    assert.equal(saved[0].box_exit.contract_code,'TMFL6');
    assert.equal(saved[0].stop_price,41114);
    assert.equal(saved[0].breakeven_enabled,false);assert.equal(saved[0].profit_lock_enabled,false);
    fs.mkdirSync(path.join(__dirname,'../data/qa-box-exit'),{recursive:true});
    await page.screenshot({path:path.join(__dirname,'../data/qa-box-exit/desktop.png'),fullPage:true});
    await page.setViewportSize({width:390,height:844});
    await page.screenshot({path:path.join(__dirname,'../data/qa-box-exit/mobile.png'),fullPage:true});
    assert.equal(errors.length,0,errors.join('\n'));
    console.log('Browser box exit: actual monthly chart, two-corner drawing, retained draft, explicit save and no page errors passed');
  } finally {await browser.close();}
})().catch(error=>{console.error(error);process.exitCode=1;});
