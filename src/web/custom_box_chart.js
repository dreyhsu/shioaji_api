'use strict';
(function () {
  // Observation drawings deliberately have no dependency on TradingUI/risk drafts.
  function attach(chart, series, element, context) {
    const $ = id => document.getElementById(id);
    let saved = [], draft = null, drawing = null, update = () => {}, saving = false;
    let generation = 0, loading = 0;
    const hint = text => { $('custom-box-status').textContent = text; };
    function cancelDrawing() {
      drawing = null; element.style.cursor = '';
      $('draw-custom-box').classList.remove('active');
    }
    function editor() {
      $('custom-box-editor').hidden = !draft;
      if (!draft) return;
      $('custom-box-label').value = draft.label;
      $('custom-box-top').value = draft.top;
      $('custom-box-bottom').value = draft.bottom;
      $('custom-box-enabled').checked = Boolean(draft.enabled);
    }
    function renderList() {
      const list = $('custom-box-list'); list.replaceChildren();
      for (const box of saved) {
        const row = document.createElement('div'); row.className = 'custom-box-row';
        const text = document.createElement('span');
        text.textContent = `${box.label} · ${box.bottom}～${box.top} · ${box.enabled ? '通知啟用' : '通知停用'} · 來源 ${box.timeframe}`;
        row.appendChild(text);
        for (const [action, title] of [['edit','編輯'],['toggle',box.enabled ? '停用' : '啟用'],['delete','刪除']]) {
          const button = document.createElement('button'); button.type = 'button';
          button.textContent = title; button.dataset.boxId = box.id; button.dataset.action = action;
          button.disabled = saving; row.appendChild(button);
        }
        list.appendChild(row);
      }
    }
    async function request(url, options) {
      const response = await fetch(url, options);
      if (!response.ok) {
        let text = String(response.status);
        try { const body = await response.json(); if (typeof body.detail === 'string') text = body.detail; } catch (_) {}
        throw new Error(text);
      }
      return response.json();
    }
    async function reload() {
      const code = context.code(), token = ++loading;
      if (!code) return;
      const rows = await request('/api/custom-boxes?code=' + encodeURIComponent(code));
      if (token !== loading || code !== context.code()) return;
      saved = Array.isArray(rows) ? rows : [];
      // Another tab can edit the saved version; retain this editor's revision
      // so a later save reports a conflict instead of overwriting that change.
      renderList(); update();
    }
    async function persist(box) {
      const { id, code, label, top, bottom, start_time, end_time, timeframe, enabled, revision } = box;
      return request('/api/custom-boxes/' + id, {method:'PUT', headers:{'Content-Type':'application/json'},
        body:JSON.stringify({id,code,label,top,bottom,start_time,end_time,timeframe,enabled:Boolean(enabled),revision})});
    }
    function begin() {
      if (saving || !context.code() || context.busy()) return;
      context.cancelOthers(); cancelDrawing();
      draft = null; editor(); update();
      drawing = {code:context.code(), timeframe:context.timeframe(), first:null};
      element.style.cursor = 'crosshair'; $('draw-custom-box').classList.add('active');
      hint('通知箱體：點第一個角，再點另一個對角；完成後按「儲存並啟用通知」。Esc 取消。');
    }
    function point(event) {
      const r = element.getBoundingClientRect();
      return context.anchor(event.clientX-r.left,event.clientY-r.top);
    }
    function click(event) {
      if (!drawing || event.button !== 0) return;
      event.preventDefault(); event.stopImmediatePropagation();
      if (context.code() !== drawing.code || context.timeframe() !== drawing.timeframe) { cancelDrawing(); return; }
      const p = point(event); if (!p) return;
      if (!drawing.first) { drawing.first=p; hint('點另一個對角，框出上下緣與時間範圍。'); return; }
      const first = drawing.first;
      if (first.time === p.time || first.price === p.price) return;
      draft = {id:crypto.randomUUID(), code:drawing.code, label:'通知箱體',
        timeframe:drawing.timeframe, top:Math.max(first.price,p.price), bottom:Math.min(first.price,p.price),
        start_time:Math.min(first.time,p.time), end_time:Math.max(first.time,p.time), enabled:true,revision:0};
      generation++; cancelDrawing(); editor(); update();
      hint('草稿未啟用。可校正上下緣，儲存後以 5 分 K 監控箱頂與箱底急返。');
    }
    element.addEventListener('pointerdown', event => {
      if (drawing) { event.preventDefault(); event.stopImmediatePropagation(); }
    }, true);
    element.addEventListener('pointerup', click, true);
    document.addEventListener('keydown', event => {
      if (drawing && event.key === 'Escape') { cancelDrawing(); hint('已取消畫箱，未儲存。'); }
    });
    $('draw-custom-box').addEventListener('click', begin);
    $('custom-box-cancel').addEventListener('click', () => {
      if (saving) return;
      generation++; draft=null; cancelDrawing(); editor(); update(); hint('已取消編輯，未儲存。');
    });
    for (const [id, key] of [['custom-box-label','label'],['custom-box-top','top'],['custom-box-bottom','bottom'],['custom-box-enabled','enabled']]) {
      $(id).addEventListener('input', () => {
        if (!draft || saving) return;
        draft[key] = key === 'label' ? $(id).value : key === 'enabled' ? $(id).checked : Number($(id).value);
        update();
      });
    }
    $('custom-box-editor').addEventListener('submit', async event => {
      event.preventDefault(); if (!draft || saving) return;
      if (!(Number.isFinite(draft.top) && Number.isFinite(draft.bottom) && draft.top>draft.bottom && draft.bottom>0)) {
        hint('箱頂須高於箱底，且價格須大於零。'); return;
      }
      const token=generation, code=draft.code;
      saving=true; $('custom-box-save').disabled=true; renderList();
      try {
        await persist(draft);
        if (token === generation && code === context.code()) {
          draft=null; editor(); hint('已儲存。已啟用的箱體將在後續完整 5 分 K 收定時判斷，不補發歷史事件。');
          await reload();
        }
      } catch (error) { hint('儲存失敗：' + error.message + '；草稿保留。'); }
      finally { saving=false; $('custom-box-save').disabled=false; renderList(); update(); }
    });
    $('custom-box-list').addEventListener('click', async event => {
      const button=event.target.closest('button[data-box-id]'); if (!button || saving) return;
      const box=saved.find(b => b.id === button.dataset.boxId); if (!box) return;
      const action=button.dataset.action;
      if (action === 'edit') {
        context.cancelOthers(); cancelDrawing(); generation++; draft={...box}; editor(); update();
        hint('編輯中，儲存後生效；舊通知箱體仍按已保存的邊界運作。'); return;
      }
      if (action === 'delete' && !confirm(`刪除通知箱體「${box.label}」並停止此箱通知？`)) return;
      saving=true; renderList();
      try {
        if (action === 'delete') await request(`/api/custom-boxes/${box.id}?revision=${box.revision}`,{method:'DELETE'});
        else await persist({...box,enabled:!box.enabled});
        if (draft?.id === box.id) { generation++; draft=null; editor(); }
        await reload(); hint(action === 'delete' ? '通知箱體已刪除。' : '通知啟用狀態已儲存。');
      } catch(error) { hint('操作失敗：' + error.message); }
      finally { saving=false; renderList(); update(); }
    });

    const primitive = {
      attached(params) { update=params.requestUpdate; }, detached() { update=()=>{}; }, updateAllViews() {},
      paneViews() { return [{zOrder:()=> 'top',renderer:()=>({draw(target) {
        const rows=saved.filter(b=>b.id!==draft?.id).concat(draft ? [draft] : []);
        target.useMediaCoordinateSpace(({context:c,mediaSize:s}) => {
          c.save(); c.beginPath(); c.rect(0,0,s.width,s.height); c.clip();
          for (const b of rows) {
            if (b.code !== context.code()) continue;
            const left=chart.timeScale().timeToIndex(Number(b.start_time),true);
            const right=chart.timeScale().timeToIndex(Number(b.end_time),true);
            if (left == null || right == null) continue;
            const x=chart.timeScale().logicalToCoordinate(left), xr=chart.timeScale().logicalToCoordinate(right);
            const y=series.priceToCoordinate(Number(b.top)), yb=series.priceToCoordinate(Number(b.bottom));
            if ([x,xr,y,yb].some(v=>v==null || !Number.isFinite(v))) continue;
            const isDraft=b===draft, color=isDraft ? '#ffd166' : b.enabled ? '#b388ff' : '#90a4ae';
            c.fillStyle=isDraft ? 'rgba(255,209,102,.08)' : 'rgba(179,136,255,.08)';
            c.fillRect(x,y,Math.max(1,xr-x),yb-y); c.strokeStyle=color; c.lineWidth=1;
            c.setLineDash(isDraft ? [3,3] : [7,4]); c.strokeRect(x,y,Math.max(1,xr-x),yb-y);
            c.beginPath(); c.moveTo(x,y); c.lineTo(s.width,y); c.moveTo(x,yb); c.lineTo(s.width,yb); c.stroke();
            c.setLineDash([]); c.font='12px sans-serif'; c.fillStyle=color;
            c.fillText(`${b.label}${isDraft ? ' · 草稿' : b.enabled ? ' · 通知' : ' · 停用'}`,Math.max(4,x+4),Math.max(14,y-5));
          }
          c.restore();
        });
      }})}]; },
    };
    series.attachPrimitive(primitive);
    return {cancelDrawing, isDrawing:()=>Boolean(drawing), refresh() { update(); },
      changed() {
        generation++; cancelDrawing(); draft=null; saved=[]; editor(); renderList(); update();
      }, reload};
  }
  window.CustomBoxChart={attach};
})();
