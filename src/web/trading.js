'use strict';

(function () {
  const $ = (id) => document.getElementById(id);
  const number = (value, digits = 0) => value === null || value === undefined || !Number.isFinite(Number(value))
    ? '—'
    : Number(value).toLocaleString('en-US', { maximumFractionDigits: digits, minimumFractionDigits: digits });
  const state = { simulation: true, connected: false, price: null, atr: null, contracts: [], orders: [], selectedId: null, editingId: null, curves: [], curveChoices: {} };
  const riskDrafts = new Map();
  const riskSaving = new Set();
  const riskErrors = new Map();
  const cancellingOrders = new Set();
  const cancelErrors = new Map();
  const positionBusy = new Set();
  const positionErrors = new Map();
  let curvesListKey = null;
  let curveOptionsKey = null;
  let riskNotice = '';
  let lastMarginAt = 0;
  let lastStateAt = 0;
  let busy = false;
  let entryBusy = false;
  let entrySnapshot = null;
  let entryEnabled = false;
  let refreshing = false;
  let lastTradeStatusAt = 0;
  let pendingCommandResolution = null;
  let adoptingExternal = false;

  function renderExternalPositions(info) {
    const list = $('external-positions');
    if (!list) return;
    const candidates = (info.broker_positions || []).filter((position) =>
      !state.orders.some((order) => Number(order.active) && order.contract_code === position.contract_code
        && order.action === position.action && Number(order.filled_quantity) > Number(order.exit_filled_quantity)));
    list.replaceChildren();
    for (const position of candidates) {
      const button = document.createElement('button');
      button.type = 'button';
      button.textContent = `接管券商部位：${position.contract_code} ${position.action === 'Buy' ? '多單' : '空單'} ${position.quantity} 口`;
      button.disabled = adoptingExternal || !info.session_present || info.scheduled_open === false;
      button.addEventListener('click', () => adoptExternalPosition(position));
      list.append(button);
    }
  }

  async function adoptExternalPosition(position) {
    if (adoptingExternal) return;
    if (!await confirmOperation(`接管 ${position.contract_code} ${position.action === 'Buy' ? '多單' : '空單'} ${position.quantity} 口？\n系統會核對券商未平倉明細並建立新的管理單，不新增進場委託。\n接管後請編輯出場並儲存停損／停利，儲存後才啟用自動保護。`)) return;
    adoptingExternal = true;
    try {
      const response = await tradeFetch('/api/trading/external-positions/adopt', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ ...position, simulation: state.simulation, confirmed: true }),
      });
      const result = await response.json();
      if (!response.ok) throw new Error(result.detail || '部位接管失敗');
      state.selectedId = result.order_ids[0];
      message('部位已接管。請編輯出場並儲存停損／停利，儲存後啟用自動保護。');
    } catch (error) {
      message(error.message, true);
    } finally {
      adoptingExternal = false;
      await refreshTrading();
    }
  }

  async function resolvePendingCommand(pending) {
    const status = await fetchRead('/api/trading/commands/' + encodeURIComponent(pending.id));
    if (status.status === 404) return false;
    if (!status.ok) return null;
    const command = await status.json();
    if (!['succeeded', 'failed'].includes(command.state)) return null;
    return new Response(JSON.stringify(command.result || {}), {
      status: command.http_status || (command.state === 'succeeded' ? 200 : 422),
      headers: { 'Content-Type': 'application/json' },
    });
  }

  function clearPendingCommand(identity) {
    const key = 'shioaji-trade-pending';
    const current = JSON.parse(sessionStorage.getItem(key) || 'null');
    if (current?.id === identity) sessionStorage.removeItem(key);
  }

  async function tradeFetch(url, options) {
    const key = 'shioaji-trade-pending';
    const fingerprint = JSON.stringify([url, options.method, options.body || '']);
    let pending = JSON.parse(sessionStorage.getItem(key) || 'null');
    if (pending) {
      const resolved = await resolvePendingCommand(pending).catch(() => null);
      if (resolved) {
        clearPendingCommand(pending.id);
        if (pending.fingerprint === fingerprint) return resolved;
        throw new Error(`上一個指令 ${pending.id} 已確認完成；請核對畫面後再進行其他操作。`);
      }
      if (resolved !== false || pending.fingerprint !== fingerprint) {
        throw new Error(`指令 ${pending.id} 結果待確認，系統只查詢原指令，不重新送出。`);
      }
      // Only an explicit retry with the same input and a confirmed missing
      // ledger record may submit again, always retaining this original ID.
    }
    pending ||= { id: crypto.randomUUID(), fingerprint };
    sessionStorage.setItem(key, JSON.stringify(pending));
    let response;
    if (typeof window === 'object') window.TradeLatency?.commandStarted(pending.id);
    try {
      response = await fetch(url, { ...options,
        headers: { ...(options.headers || {}), 'Idempotency-Key': pending.id } });
    } catch (error) {
      const resolved = await resolvePendingCommand(pending).catch(() => null);
      if (resolved) { clearPendingCommand(pending.id); return resolved; }
      throw new Error(`指令 ${pending.id} 回應中斷，結果待確認；系統會查詢原指令。`);
    } finally {
      if (typeof window === 'object') window.TradeLatency?.commandCompleted(pending.id);
    }
    if ([502, 503, 504].includes(response.status)) {
      const resolved = await resolvePendingCommand(pending).catch(() => null);
      if (resolved) { clearPendingCommand(pending.id); return resolved; }
      throw new Error(`指令 ${pending.id} 回應較慢，結果待確認；系統會查詢原指令。`);
    }
    if (response.ok || [400, 404, 409, 422].includes(response.status)) clearPendingCommand(pending.id);
    return response;
  }

  async function refreshPendingCommand() {
    if (pendingCommandResolution) return;
    const key = 'shioaji-trade-pending';
    const pending = JSON.parse(sessionStorage.getItem(key) || 'null');
    if (!pending) return;
    pendingCommandResolution = pending.id;
    try {
      const resolved = await resolvePendingCommand(pending);
      if (!resolved) return;
      const current = JSON.parse(sessionStorage.getItem(key) || 'null');
      if (current?.id !== pending.id) return;
      sessionStorage.removeItem(key);
      const result = await resolved.json();
      const text = resolved.ok ? '原交易指令已確認成功。' :
        `原交易指令未成功：${result.detail?.message || result.detail || '請核對狀態'}`;
      if (pending.fingerprint.includes('/api/trading/curve-entry')) $('entry-message').textContent = text;
      else message(text, !resolved.ok);
    } catch (error) {
      // Retain the original ID through outages; regular refresh will query again.
    } finally {
      pendingCommandResolution = null;
    }
  }

  async function fetchRead(url) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 10000);
    try {
      return await fetch(url, { signal: controller.signal });
    } finally {
      clearTimeout(timer);
    }
  }

  async function confirmOperation(text) {
    const dialog = $('trade-confirm');
    if (dialog.open) return false;
    $('trade-confirm-summary').textContent = text;
    dialog.returnValue = '';
    return new Promise((resolve) => {
      dialog.addEventListener('close', () => resolve(dialog.returnValue === 'confirm'), { once: true });
      dialog.showModal();
    });
  }

  function message(text, bad = false) {
    $('trade-message').textContent = text || '';
    $('trade-message').classList.toggle('bad', Boolean(bad));
  }

  function selectedContract() {
    return state.contracts.find((item) => item.code === $('trade-contract').value) || null;
  }

  function setContracts(contracts) {
    const select = $('trade-contract');
    const previous = select.value;
    if (JSON.stringify(state.contracts) === JSON.stringify(contracts)) return false;
    state.contracts = contracts;
    select.replaceChildren(...contracts.map((item) => {
      const option = document.createElement('option');
      option.value = item.code;
      option.textContent = `${item.delivery_month} · ${item.name} (${item.code})`;
      return option;
    }));
    select.disabled = contracts.length === 0;
    select.value = contracts.some((item) => item.code === previous) ? previous : (contracts[0]?.code || '');
    if (select.value !== previous) {
      state.price = null;
      $('trade-price').value = '';
    }
    return select.value !== previous;
  }

  function setMode(info) {
    state.mock = Boolean(info.mock);
    state.simulation = Boolean(info.simulation);
    state.coreSupertrends = info.core_supertrends || {};
    state.coreEntryAtr = info.core_entry_atr;
    state.corePolicy = info.core_position || {};
    state.stopAtrMultiplier = info.stop_atr_multiplier ?? 0.5;
    state.targetAtrMultiplier = info.target_atr_multiplier ?? 2;
    const fixedTarget = $('trade-curve').querySelector('option[value=""]');
    if (fixedTarget) fixedTarget.textContent = `固定 ${state.targetAtrMultiplier} ATR`;
    state.connected = Boolean(info.connected);
    state.reconciliationError = info.reconciliation_error || info.position_error || '';
    if (Array.isArray(info.entry_contracts)) setContracts(info.entry_contracts);
    const selected = selectedContract();
    const selectedQuote = selected && info.market_quotes ? info.market_quotes[selected.code] : null;
    const contractReady = !info.contract_bars_ready || (selected && info.contract_bars_ready[selected.code]);
    state.liveTickTrading = Boolean(info.manual_order_ready);
    state.historyPending = info.bars_ready === false || !contractReady;
    state.entryReady = info.curve_entry_ready
      ? Boolean(selected && info.curve_entry_ready[selected.code])
      : info.bars_ready !== false && info.broker_ready !== false && Boolean(contractReady);
    state.manualReady = info.manual_order_ready
      ? Boolean(selected && info.manual_order_ready[selected.code]) : state.entryReady;
    lastTradeStatusAt = Date.now();
    entryEnabled = Boolean(info.auto_entry_enabled);
    entrySnapshot = info.curve_entry || null;
    renderEntry();
    const badge = $('trade-mode');
    badge.textContent = info.mode || (state.simulation ? '模擬環境' : '正式環境');
    badge.className = 'trade-badge ' + (state.simulation ? 'simulation' : 'production');
    const connection = $('trade-connection');
    const quoteReady = info.market_quotes ? Boolean(selectedQuote?.fresh) : Boolean(info.quote_connected);
    const displayPrice = info.market_quotes ? selectedQuote?.price : info.last_quote;
    const displayTime = info.market_quotes ? selectedQuote?.at : info.last_quote_at;
    const accountState = info.connected ? '' : (info.error || (info.session_present && info.broker_ready === false
      ? '帳戶連線已建立，等待券商委託／部位核對' : '尚未連線'));
    const quoteState = quoteReady ? `行情連線 · ${number(displayPrice)} · ${displayTime || ''}`
      : displayTime ? `行情快照過舊 · ${number(displayPrice)} · 最後資料 ${displayTime}`
        : '等待 monitor 行情資料';
    connection.textContent = accountState ? `${quoteState} · ${accountState}` : quoteState;
    connection.className = 'trade-connection ' + (quoteReady && info.connected ? 'ok' : 'bad');
    const protection = info.protection;
    $('auto-exit-state').textContent = !info.auto_exit_enabled
      ? '自動出場：停用（僅監控提醒）'
      : protection
        ? `固定出場：${protection.fixed_exit ? '監控中' : '受影響'} · 保本：${protection.breakeven ? '監控中' : '受影響'} · 曲線出場：${protection.curve_exit ? '監控中' : '暫停'} · 券商端保護：待核對`
        : (quoteReady ? '自動市價出場：啟用' : '自動出場已啟用；等待行情 tick');
    const gateError = $('trade-gate-error');
    const warnings = [];
    if (info.recovery?.pending) {
      const recovery = info.reconnect_enabled ? '等待交易連線恢復' : '自動重連已停用';
      warnings.push(`本機停損與自動出場暫停，${recovery}。請在券商端核對部位與委託。`);
    }
    if (info.health_write_error) warnings.push('交易健康檔寫入失敗，請留意快照時間。');
    if (info.audit_error) warnings.push('交易稽核日誌寫入失敗。');
    warnings.push(info.reconciliation_error || (selected && info.manual_order_errors?.[selected.code]));
    gateError.textContent = warnings.filter(Boolean).join(' ');
    gateError.hidden = !gateError.textContent;
    if (info.pending_external_risk) $('auto-exit-state').textContent += ` · ${info.pending_external_risk} 筆接管部位待設定出場（未啟用保護）`;
    if (info.pending_default_atr) $('auto-exit-state').textContent += ` · ${info.pending_default_atr} 筆等待 1h ATR 計算固定停損／停利`;
    if (info.atr_config_error) $('auto-exit-state').textContent += ' · ATR 倍數設定無效，沿用上一份有效值；尚無有效值時使用 0.5／2';
    const appOrders = info.broker_external_orders || [];
    if (appOrders.length) $('auto-exit-state').textContent += ` · App 委託已自動納管：${appOrders.map((item) => `${item.code} ${item.action === 'Buy' ? '買' : '賣'} ${Math.max(0, item.quantity - item.filled_quantity - item.cancel_quantity)} 口（${item.status}）`).join('、')}`;
    state.price = displayPrice == null ? null : Number(displayPrice);
    if (state.price && !$('trade-price').value) $('trade-price').value = Math.round(state.price);
    $('trade-submit').disabled = !state.connected || !state.manualReady || !selectedContract() || busy;
  }

  async function loadContracts() {
    const response = await fetchRead('/api/trading/contracts');
    if (!response.ok) throw new Error((await response.json()).detail || '合約載入失敗');
    const changed = setContracts(await response.json());
    $('trade-submit').disabled = !state.connected || !state.manualReady || !selectedContract() || busy;
    if (changed && selectedContract()) subscribeSelectedContract();
  }

  function curveLabel(curve) {
    return `[${curve.timeframe || '1h'}] ${curve.label || `${curve.kind === 'line' ? '直線' : '曲線'} #${curve.id}`}`;
  }

  function exitCurves() {
    return state.curves.filter((curve) => ['line', 'curve'].includes(curve.kind) && ['1m', '5m', '15m', '1h'].includes(curve.timeframe || '1h'));
  }

  async function loadCurves() {
    const response = await fetchRead('/api/trendlines');
    if (!response.ok) return;
    const lines = (await response.json()).filter((line) => ['line', 'curve'].includes(line.kind)
      && ['1m', '5m', '15m', '1h'].includes(line.timeframe || '1h'));
    state.curves = lines;
    const listKey = lines.map((line) => `${line.id}:${line.kind}:${line.timeframe}:${line.label}`).join('|');
    if (listKey !== curvesListKey) {
      const select = $('trade-curve');
      const previous = select.value;
      select.replaceChildren(new Option(`固定 ${state.targetAtrMultiplier ?? 2} ATR`, ''));
      for (const line of exitCurves()) {
        select.add(new Option(curveLabel(line), String(line.id)));
      }
      if (exitCurves().some((line) => String(line.id) === previous)) select.value = previous;
      const entrySelect = $('entry-curve');
      const entryPrevious = entrySelect.value;
      entrySelect.replaceChildren(new Option('選擇手動保存的 1m／5m／15m／1h 直線或曲線', ''));
      for (const line of lines) entrySelect.add(new Option(curveLabel(line), String(line.id)));
      if (lines.some((line) => String(line.id) === entryPrevious)) entrySelect.value = entryPrevious;
      curvesListKey = listKey;
    }
    renderPreview();
    renderEntry();
    renderOrders();
  }

  async function loadAccountMargin() {
    $('margin-status').textContent = '查詢中…';
    $('margin-status').classList.remove('bad', 'ok');
    try {
      const response = await fetchRead('/api/trading/margin');
      if (!response.ok) throw new Error((await response.json()).detail || '查詢失敗');
      const result = await response.json();
      $('margin-risk').textContent = result.risk_indicator === null ? '—' : number(result.risk_indicator, 1);
      $('margin-maintenance').textContent = result.maintenance_margin === null ? '—' : number(result.maintenance_margin);
      $('margin-initial').textContent = result.initial_margin === null ? '—' : number(result.initial_margin);
      $('margin-available').textContent = result.available_margin === null ? '—' : number(result.available_margin);
      $('margin-status').textContent = `${result.status || '已更新'} · ${result.fetched_at || ''}`;
      $('margin-status').classList.add('ok');
    } catch (error) {
      $('margin-status').textContent = '查詢失敗：' + error.message;
      $('margin-status').classList.add('bad');
    }
    lastMarginAt = Date.now();
  }

  function currentAction() {
    return $('manual-direction').querySelector('button.active')?.dataset.action || 'Buy';
  }

  function entryAction() {
    return $('entry-direction').querySelector('button.active')?.dataset.action || 'Buy';
  }

  function coreStopPrice(st, action, tick) {
    if (!st || !Number.isFinite(Number(st.value))) return null;
    tick = Number(tick) || 1;
    const units = Number(st.value) / tick;
    return (action === 'Buy' ? Math.ceil(units - 1e-9) : Math.floor(units + 1e-9)) * tick;
  }

  function coreEntryAtr() {
    return Number(state.coreEntryAtr ?? state.atr) || 0;
  }

  function coreRiskPreview(entry, atr, st, action, tick, savedStop = null) {
    const direction = action === 'Buy' ? 1 : -1;
    let stop = savedStop == null ? null : Number(savedStop);
    let target = null;
    if (Number(entry) > 0 && Number(atr) > 0) {
      const fixed = coreStopPrice({value:Number(entry)-direction*2*Number(atr)},action,tick);
      stop = stop == null ? fixed : direction > 0 ? Math.max(stop,fixed) : Math.min(stop,fixed);
      target = Math.round((Number(entry)+direction*10*Number(atr))/(Number(tick)||1))*(Number(tick)||1);
      if (st && !st.error && Number(st.direction) === direction) {
        const trailing = coreStopPrice({value:Number(st.value)-direction*Number(atr)},action,tick);
        if (trailing > 0) stop = direction > 0 ? Math.max(stop,trailing) : Math.min(stop,trailing);
      }
    }
    return {stop,target};
  }

  function renderPreview() {
    const core = $('trade-position-role')?.value === 'core';
    $('trade-curve').disabled = core;
    if (core) {
      const contract = selectedContract();
      const st = state.coreSupertrends?.[contract?.code];
      const atr = coreEntryAtr();
      const entry = $('trade-price-type').value === 'LMT' ? Number($('trade-price').value) : Number(state.price);
      const valid = atr > 0;
      const pending = state.liveTickTrading && !valid;
      const levels = coreRiskPreview(entry,atr,st,currentAction(),contract?.tick);
      const policy = state.corePolicy || {};
      const ratio = policy.profit_lock_tiers?.[0]?.giveback_ratio ?? 0.5;
      $('trade-preview').textContent = valid
        ? `底單預估：停損 ${number(levels.stop)}（2 ATR 或更嚴格的同向 SuperTrend ±1 ATR），固定停利 ${number(levels.target)}（10 ATR）。成交時鎖定 1h ATR；最高浮盈達 ${number(policy.profit_lock_trigger_points ?? 1000)} 點後回吐 ${number(ratio*100)}% 出場。方向不同也可建立。`
        : pending ? '底單可送單；1h ATR 待初始化，目前無 ATR 固定停損／停利；回撤保護仍使用有效 tick。'
        : '底單尚不可建立：1h ATR 未就緒';
      $('trade-submit').disabled = (!valid && !pending) || !state.connected || !state.manualReady || busy;
      return;
    }
    const priceType = $('trade-price-type').value;
    const entry = priceType === 'LMT' ? Number($('trade-price').value) : Number(state.price);
    const atr = Number(state.atr);
    const action = currentAction();
    const preview = $('trade-preview');
    const contract = selectedContract();
    if (priceType !== 'LMT') $('trade-price').disabled = true;
    else $('trade-price').disabled = false;
    if (!contract || !entry || !Number.isFinite(entry)) {
      preview.textContent = '需要有效商品、價格與 1 小時 ATR 才能計算出場價';
      $('trade-submit').disabled = true;
      return;
    }
    if (!(atr > 0) || !Number.isFinite(atr)) {
      preview.textContent = '1h ATR 待初始化，目前無 ATR 固定停損／停利；保本及回撤保護使用有效 tick，資料可用後補入固定價。';
      $('trade-submit').disabled = !state.liveTickTrading || !state.connected || !state.manualReady || busy;
      return;
    }
    const direction = action === 'Buy' ? 1 : -1;
    const stop = entry - direction * (state.stopAtrMultiplier ?? 0.5) * atr;
    const target = entry + direction * (state.targetAtrMultiplier ?? 2) * atr;
    const curve = $('trade-curve').value;
    preview.innerHTML = `基準 ${priceType === 'LMT' ? '委託價' : '最新成交價'} ${number(entry)} · ATR(1h) ${number(atr, 1)}<br>`
      + `停損 <b>${number(stop)}</b> · `
      + (curve ? `移動停利：${escapeHtml($('trade-curve').selectedOptions[0]?.textContent || '已選曲線')}` : `停利 <b>${number(target)}</b>`);
    if (state.manualReady && state.historyPending) preview.innerHTML += '<br>歷史 K 棒回補中，不阻擋送單；曲線進場仍須相鄰完整收定 1 分 K 訊號。';
    $('trade-submit').disabled = !state.connected || !state.manualReady || !contract || busy;
  }

  function escapeHtml(text) {
    const span = document.createElement('span');
    span.textContent = text;
    return span.innerHTML;
  }

  function orderStatus(order) {
    if (order.close_attempt) {
      const attempt = order.close_attempt;
      if (attempt.state === 'settled' && Number(order.manageable_quantity)===0 && Number(attempt.filled_quantity)>0) return '已平倉 · 券商確認';
      if (attempt.state === 'unknown' || attempt.state === 'submitting') return '平倉結果待核對 · 不自動重送';
      if (attempt.state === 'waiting_cancel') return '先取消進場餘量，再平剩餘部位';
      if (!['settled','cancelled'].includes(attempt.state)) return `平倉處理中 · 已成交 ${attempt.filled_quantity || 0}/${attempt.quantity} 口`;
      if (attempt.state === 'settled' && Number(order.manageable_quantity)>0) return `本次已平 ${attempt.filled_quantity || 0} 口 · 剩餘 ${order.manageable_quantity} 口可再平`;
    }
    if (order.order_origin === 'external_order' && order.broker_octype === 'Cover') {
      const filled = Number(order.broker_order_filled_quantity || 0);
      return order.entry_status === 'Filled' ? `App 平倉已成交 ${filled} 口 · 部位自動同步`
        : order.entry_status === 'Cancelled' ? `App 平倉已取消 · 已成交 ${filled} 口`
        : `App 平倉委託已納管 · 已成交 ${filled} 口 · ${order.entry_status}`;
    }
    if (order.active && order.order_origin === 'external_position' && !order.auto_exit) return '券商 App 部位已接管 · 待設定出場';
    if (!order.active && order.trigger_reason === 'external_close') return '券商 App／外部平倉 · 已自動結案';
    if (order.broker_octype === 'Cover' && !Number(order.filled_quantity)
      && ['Cancelled', 'Failed', 'Rejected'].includes(order.entry_status)) return '平倉委託已結束 · 未成交';
    if (order.broker_octype === 'Cover') return order.reconciled_order_id
      ? '平倉成交 · 已歸入原部位' : '反向平倉委託 · 等待部位核對';
    if (cancellingOrders.has(order.id)) return `取消處理中 · 券商狀態：${order.entry_status}`;
    if (order.error) return order.error;
    if (order.entry_status === 'unknown' || order.entry_status === 'submitting') return '進場結果待核對，禁止自動重送';
    if (order.active && Number(order.filled_quantity) > Number(order.exit_filled_quantity) && order.protection) {
      if (order.protection.status_unverified) return '交易快照失效 · 停損與自動出場狀態待核對';
      if (!order.protection.broker_ready) return '券商委託／部位待核對 · 自動送單暫停';
      if (!order.protection.tick_fresh) return '此合約 tick 過期 · 本機自動保護受影響';
      if (order.protection.closed_1m_ready === false && order.protection.exit_signal_mode !== 'tick') return '已收定 1 分 K 未就緒 · 自動出場／保本受限';
      if (order.curve_id && !order.protection.curve_exit) return '曲線停利暫停 · 固定停損依設定監控';
    }
    if (order.entry_status === 'CancelRequested') return '取消送出中';
    if (order.exit_status === 'waiting_entry_cancel' || order.exit_status === 'cancelling_entry') return '取消進場餘量中';
    if (order.exit_status === 'submitting') return '出場委託送出中';
    if (order.exit_status === 'unknown') return '出場狀態不明，請核對券商端';
    if (order.trigger_reason && !order.exit_trade_id) return '已觸發 · 自動出場停用';
    if (order.exit_trade_id && Number(order.exit_filled_quantity) > 0 && !order.active) return '已平倉';
    if (Number(order.filled_quantity) > Number(order.exit_filled_quantity)) {
      if (order.entry_status === 'Filled') return Number(order.external_exit_quantity) > 0
        ? `外部已平 ${order.external_exit_quantity} 口 · 剩餘 ${Number(order.filled_quantity) - Number(order.exit_filled_quantity)} 口監控中` : '持倉監控中';
      if (order.entry_status === 'Cancelled') return `部分成交 ${order.filled_quantity} 口 · 餘量已取消`;
      return `部分成交 ${order.filled_quantity}/${order.quantity} 口`;
    }
    if (['Cancelled', 'Failed', 'Rejected'].includes(order.entry_status)) return order.entry_status === 'Cancelled' ? '已取消' : order.entry_status;
    return `未成交 · ${order.entry_status || '委託中'}`;
  }

  function canCancelEntry(order) {
    if ((order.core_position_id && !Number(order.manageable_quantity)) ||
        order.close_attempt && !['settled','cancelled'].includes(order.close_attempt.state)) return false;
    return Boolean(Number(order.active))
      && !['Filled', 'Cancelled', 'Failed', 'Rejected'].includes(order.entry_status)
      && !order.triggered_at && !order.exit_trade_id && !order.exit_status;
  }

  function canManageCurve(order) {
    return Boolean(Number(order.active))
      && order.broker_octype !== 'Cover'
      && Number(order.manageable_quantity ?? (Number(order.filled_quantity) - Number(order.exit_filled_quantity))) > 0
      && !order.triggered_at && !order.exit_trade_id && !order.exit_status
      && (!order.close_attempt || ['settled','cancelled'].includes(order.close_attempt.state));
  }

  function riskValues(order) {
    // Older adopted rows have no saved ATR. Fill only missing draft fields
    // from the chart's 1h ATR; saved stop/target prices always take precedence.
    const atr = Number(order.atr) > 0 ? Number(order.atr)
      : order.order_origin === 'external_position' ? Number(state.atr) : 0;
    const entry = Number(order.avg_fill_price);
    const tick = Number(order.contract_tick) || 1;
    const direction = order.action === 'Buy' ? 1 : -1;
    const pendingAdoption = order.order_origin === 'external_position' && !order.auto_exit;
    const defaults = atr > 0 && entry > 0 ? {
      stop: Math.round((entry - direction * (order.stop_atr_multiplier ?? 0.5) * atr) / tick) * tick,
      target: Math.round((entry + direction * (order.target_atr_multiplier ?? 2) * atr) / tick) * tick,
    } : {};
    return { curve_id: order.curve_id || null, stop_price: order.position_role === 'core' ? order.stop_price ?? null : order.stop_price ?? order.default_stop_price ?? defaults.stop ?? null,
      target_price: order.position_role === 'core' ? (order.core_target_manual || order.core_risk_version === 2 ? order.target_price : null) : order.target_price ?? order.default_target_price ?? defaults.target ?? null, breakeven_enabled: pendingAdoption || Boolean(order.breakeven_enabled),
      ...(order.position_role === 'core' ? {
        core_profit_lock_giveback_ratio: order.profit_lock_giveback_ratio ?? .5,
        core_profit_lock_trigger_points: order.profit_lock_trigger_points ?? 1000,
        core_supertrend_enabled: order.core_supertrend_enabled !== false,
      } : {}),
      breakeven_trigger_points: order.breakeven_trigger_points,
      breakeven_offset_points: order.breakeven_offset_points,
      profit_lock_enabled: pendingAdoption || Boolean(order.profit_lock_enabled),
      ...(order.take_profit_mode === 'box' ? { take_profit_mode:'box',box_exit:{...order.box_exit} } : {}),
      risk_revision: Number(order.risk_revision) };
  }

  function updateRiskDraft(id, patch) {
    const order = state.orders.find((item) => item.id === id);
    if (!order || !canManageCurve(order) || riskSaving.has(id)) return;
    const draft = riskDrafts.get(id) || riskValues(order);
    if (order.position_role === 'core' && Object.hasOwn(patch, 'stop_price') && !Object.hasOwn(patch, 'core_supertrend_enabled')) {
      patch = { ...patch, core_supertrend_enabled: false };
    }
    Object.assign(draft, patch);
    riskDrafts.set(id, draft);
    riskErrors.delete(id);
    riskNotice = '';
    if (state.selectedId === id) renderRiskEditor();
  }

  function curvePrice(id, order) {
    if (!id) return null;
    const curve = state.curves.find((item) => Number(item.id) === Number(id));
    if (curve) return curve.curve_price ?? null;
    return Number(order.curve_id) === Number(id) ? order.curve_price : null;
  }

  function effectiveRiskOrder(order) {
    if (!order) return null;
    const editing = state.editingId === order.id;
    const values = editing && riskDrafts.get(order.id) || riskValues(order);
    const stop = Number(values.stop_price);
    const target = Number(values.target_price);
    return { ...order, ...values, risk_status: orderStatus(order), risk_editable: editing && canManageCurve(order) && !riskSaving.has(order.id),
      filled_quantity: Number(order.exit_filled_quantity || 0) + Number(order.manageable_quantity ?? Math.max(0,Number(order.filled_quantity || 0)-Number(order.exit_filled_quantity || 0))),
      curve_timeframe: state.curves.find((curve) => Number(curve.id) === Number(values.curve_id))?.timeframe || order.curve_timeframe,
      curve_kind: state.curves.find((curve) => Number(curve.id) === Number(values.curve_id))?.kind || order.curve_kind,
      stop_price: values.stop_price !== '' && Number.isFinite(stop) && stop > 0 ? stop : order.stop_price,
      target_price: values.curve_id || values.take_profit_mode === 'box' ? null : values.target_price !== '' && Number.isFinite(target) && target > 0 ? target : order.target_price,
      curve_price: curvePrice(values.curve_id, order) };
  }

  function closeRiskEditor() {
    const id = state.editingId;
    if (!id || riskSaving.has(id)) return;
    state.editingId = null;
    renderRiskEditor();
    message(riskDrafts.has(id) ? '已退出編輯。未儲存草稿已保留，重新按「編輯出場」可繼續；目前仍使用已儲存設定。' : '已退出編輯出場。');
  }

  function openRiskEditor(id) {
    const order = state.orders.find((item) => item.id === id);
    if (!order || !canManageCurve(order)) return;
    window.SNRChart?.showTrading?.();
    state.selectedId = id;
    state.editingId = id;
    riskNotice = '';
    renderOrders();
    $('risk-editor').scrollIntoView?.({ block: 'nearest', behavior: 'smooth' });
    if (order.take_profit_mode==='box') window.SNRChart?.showContract?.(order.contract_code)?.catch(error=>message(error.message,true));
  }

  function changeCoreGiveback(raw) {
    const percent = raw === '' ? NaN : Number(raw);
    updateRiskDraft(state.selectedId, { core_profit_lock_giveback_ratio: Number.isFinite(percent) ? percent / 100 : null });
  }

  function validCoreGiveback(value) {
    const percent = Number(value) * 100;
    return value !== null && value !== '' && Number.isFinite(percent) && percent >= 0 && percent <= 100
      && Math.abs(percent - Math.round(percent)) < 1e-7;
  }

  function renderRiskEditor() {
    const order = state.orders.find((item) => item.id === state.selectedId);
    const editor = $('risk-editor');
    const editable = Boolean(order && state.editingId === order.id && canManageCurve(order));
    editor.hidden = !editable;
    if (editable) {
      const values = riskDrafts.get(order.id) || riskValues(order);
      const boxMode = values.take_profit_mode === 'box';
      const mode = $('risk-mode');
      const optionsKey = exitCurves().map((item) => `${item.id}:${item.kind}:${item.timeframe}:${item.label}`).join('|') + '|' + values.curve_id + '|' + order.position_role;
      if (curveOptionsKey !== optionsKey) {
        mode.replaceChildren(new Option('固定 target／stop', ''));
        mode.add(new Option('箱體回測停利（逐單啟用）','box'));
        if (order.position_role !== 'core') for (const curve of exitCurves()) mode.add(new Option(curveLabel(curve), String(curve.id)));
        if (values.curve_id && !exitCurves().some((item) => Number(item.id) === Number(values.curve_id))) {
          mode.add(new Option(`線條 #${values.curve_id}（暫不可用）`, String(values.curve_id)));
        }
        curveOptionsKey = optionsKey;
      }
      mode.value = boxMode ? 'box' : values.curve_id ? String(values.curve_id) : '';
      const target = values.curve_id ? curvePrice(values.curve_id, order) : values.target_price;
      const tick = Number(order.contract_tick) || 1;
      for (const [key, value] of [['stop', values.stop_price], ['target', target]]) {
        const input = $('risk-' + key);
        input.step = tick;
        if (document.activeElement !== input) input.value = value ?? '';
      }
      $('risk-target').readOnly = Boolean(values.curve_id) || boxMode;
      $('risk-stop').required = order.position_role !== 'core' || order.stop_price != null;
      $('risk-target').required = !boxMode && !values.curve_id && order.position_role !== 'core';
      $('risk-target').placeholder = values.curve_id && target == null ? '線條暫不可用' : '';
      $('risk-breakeven').checked = values.breakeven_enabled;
      $('risk-profit-lock').checked = values.profit_lock_enabled;
      const profitLockTrigger = order.profit_lock_trigger_points ?? 300;
      const giveback = order.profit_lock_giveback_ratio;
      const tier = giveback == null ? '區間資料尚未取得'
        : `目前區間 ${number(order.profit_lock_tier_from_points ?? 0)} 點${order.profit_lock_tier_to_points == null ? '以上' : `至未滿 ${number(order.profit_lock_tier_to_points)} 點`}，容許回吐 ${number(giveback * 100, 2)}%`;
      $('risk-profit-lock-label').textContent = `獲利回撤保本：達 ${number(profitLockTrigger)} 點後，依最高浮盈區間保護`;
      $('risk-profit-lock-state').textContent = order.profit_lock_enabled
        ? (order.profit_lock_triggered_at
          ? `已啟動：每口最高浮盈 ${number(order.profit_lock_peak_points, 2)} 點，保護價 ${number(order.profit_lock_price, 2)}；${tier}。保護價只收緊；tick 碰價觸發平倉，成交可能有延遲與滑價。`
          : `等待每口浮盈達 ${number(profitLockTrigger)} 點；目前最高 ${number(order.profit_lock_peak_points || 0, 2)} 點。${tier}。追蹤 tick，多單最高價／空單最低價。`)
        : `逐單啟用並儲存後追蹤 tick；多單最高價／空單最低價，達 ${number(profitLockTrigger)} 點保留 ${number(order.profit_lock_trigger_retained_points, 2)} 點，之後依最高浮盈區間調整。${tier}。回撤碰價觸發平倉。`;
      if (order.profit_lock_config_error) $('risk-profit-lock-state').textContent += ' 設定讀取／驗證失敗，沿用上一份有效設定；尚無有效設定時使用內建預設。';
      for (const [id, value] of [['trigger', values.breakeven_trigger_points], ['offset', values.breakeven_offset_points]]) {
        const input = $('risk-breakeven-' + id);
        if (document.activeElement !== input) input.value = value ?? '';
      }
      $('risk-breakeven-label').textContent = `浮盈超過 ${values.breakeven_trigger_points ?? '—'} 點啟動，保留 ${values.breakeven_offset_points ?? '—'} 點`;
      const stale = Number(values.risk_revision) !== Number(order.risk_revision);
      let status = riskErrors.get(order.id) || riskNotice || (riskDrafts.has(order.id) ? '尚未儲存：系統仍沿用原出場設定。' : '已儲存；拖曳邊界或輸入價格後按儲存。');
      if (order.order_origin === 'external_position' && !order.auto_exit) status = riskErrors.get(order.id) || '尚未啟用保護：請設定停損／停利並儲存。';
      if (stale) status = '出場設定或成交狀態已更新（可能已自動保本）。草稿已保留，請按還原重新核對。';
      else if (order.breakeven_enabled && order.breakeven_triggered_at) status += ` 保本已觸發，保護價 ${number(order.breakeven_price, 2)}；調低保留點數不會放寬既有 stop。`;
      if (values.curve_id) status += ' 線條 target 僅供顯示，依 1m 收盤穿越出場。';
      $('risk-state').textContent = status;
      $('risk-state').classList.toggle('bad', stale || riskErrors.has(order.id));
      for (const input of editor.querySelectorAll('input, select, button')) input.disabled = riskSaving.has(order.id);
      $('risk-core-settings').hidden = order.position_role !== 'core' || boxMode;
      $('risk-core-giveback-number').disabled = order.position_role !== 'core' || riskSaving.has(order.id);
      if (order.position_role === 'core') {
        for (const id of ['risk-breakeven','risk-breakeven-trigger','risk-breakeven-offset','risk-profit-lock']) $(id).disabled = true;
        const percent = Number(values.core_profit_lock_giveback_ratio) * 100;
        const validPercent = validCoreGiveback(values.core_profit_lock_giveback_ratio);
        const trigger = Number(values.core_profit_lock_trigger_points);
        if (validPercent && document.activeElement !== $('risk-core-giveback')) $('risk-core-giveback').value = percent;
        if (document.activeElement !== $('risk-core-giveback-number')) $('risk-core-giveback-number').value = values.core_profit_lock_giveback_ratio == null ? '' : Math.round(percent * 1e8) / 1e8;
        $('risk-core-giveback-value').textContent = validPercent ? `${number(percent, 2)}%` : '—';
        $('risk-core-giveback').setAttribute?.('aria-valuetext', `允許回吐 ${number(percent, 2)}%`);
        if (document.activeElement !== $('risk-core-trigger')) $('risk-core-trigger').value = values.core_profit_lock_trigger_points;
        $('risk-core-supertrend').checked = values.core_supertrend_enabled;
        const peak = Math.max(trigger, Number(order.profit_lock_peak_points) || 0);
        $('risk-core-giveback-preview').textContent = `最高浮盈 ${number(peak, 2)} 點時，允許回吐 ${number(peak * percent / 100, 2)} 點，保留 ${number(peak * (1 - percent / 100), 2)} 點。儲存後按新比例重算；放寬已生效 Stop 會要求確認。`;
        const fib = window.CoreFibonacci?.model({ ...order, ...values });
        if (fib && validPercent) $('risk-core-giveback-preview').textContent += ` 回撤參考價 ${number(fib.selected?.tickPrice,2)}（依合約跳動對齊）。`;
        if (!validPercent) $('risk-core-giveback-preview').textContent = '請輸入 0–100 的整數百分比。';
        $('risk-profit-lock-label').textContent = `底單專用：達 ${number(trigger)} 點後，允許回吐最高浮盈 ${number(percent, 2)}%`;
        $('risk-state').textContent += order.core_risk_version === 2
          ? ` 底單鎖定 ATR ${number(order.atr,2)}，初始為 2 ATR 停損／10 ATR 停利；可逐單修改。${order.core_atr_error || ''}`
          : ' 底單 Target／Stop 可逐單修改。';
        $('risk-state').textContent += values.core_supertrend_enabled ? ' 同向 SuperTrend 追蹤已開啟。' : ' SuperTrend 追蹤已關閉，使用手動 Stop 與回撤保護。';
      }
      $('risk-box-settings').hidden = !boxMode;
      if (boxMode) {
        for (const id of ['risk-breakeven','risk-profit-lock','risk-breakeven-trigger','risk-breakeven-offset']) $(id).disabled=true;
        for (const [key,id] of [['top','risk-box-top'],['bottom','risk-box-bottom'],['retest_percent','risk-box-percent']]) {
          if (document.activeElement !== $(id)) $(id).value=values.box_exit?.[key] ?? '';
        }
        const box=window.BoxExitChart?.model({...order,...values});
        $('risk-box-preview').textContent=box
          ? `${order.contract_code} · ${order.action==='Sell'?'跌破箱底後反彈':'突破箱頂後回落'}至 ${number(box.price)} 出場；箱高 ${number(box.top-box.bottom)} 點，回測 ${number(box.retest_percent)}%。${order.box_breakout_at?'已確認突破。':'儲存後等待有效 tick 突破。'}原 Stop ${number(values.stop_price)} 仍有效。`
          : '先在月份圖點兩個對角畫箱體，再設定可回測箱高百分比；按儲存才生效。';
        $('risk-profit-lock-state').textContent='箱體模式取代固定保本與百分比回撤保本，原 Stop 保留且仍可能先觸發。';
        $('risk-state').textContent += ' 箱體草稿只作顯示；儲存後才變更此單風控。';
        $('risk-target').value='';
      }
      $('risk-save').disabled = riskSaving.has(order.id) || !riskDrafts.has(order.id) || stale
        || !boxMode && order.position_role === 'core' && !validCoreGiveback(values.core_profit_lock_giveback_ratio)
        || boxMode && !window.BoxExitChart?.model({...order,...values});
    }
    window.SNRChart?.setTradeOrder(editable ? effectiveRiskOrder(order) : null);
  }

  function changeRiskMode(id, curveId) {
    const order = state.orders.find((item) => item.id === id);
    if (!order) return;
    const draft = riskDrafts.get(id) || riskValues(order);
    if (curveId === 'box') {
      updateRiskDraft(id,{take_profit_mode:'box',curve_id:null,target_price:null,
        breakeven_enabled:false,profit_lock_enabled:false,
        box_exit:draft.box_exit || {contract_code:order.contract_code,top:null,bottom:null,
          start_time:0,end_time:0,timeframe:'15m',retest_percent:order.box_exit_default_percent ?? 33}});
      window.SNRChart?.showContract?.(order.contract_code)?.catch(error=>message(error.message,true));
      return;
    }
    if (draft.take_profit_mode === 'box') {
      const previous=order.box_previous_exit || order;
      const defaults=riskValues({...order,take_profit_mode:'standard',target_price:null});
      updateRiskDraft(id,{take_profit_mode:'standard',box_exit:null,curve_id:curveId,
        target_price:curveId ? null : previous.target_price ?? defaults.target_price ?? order.default_target_price,
        breakeven_enabled:order.position_role==='core' ? false : Boolean(previous.breakeven_enabled ?? true),
        profit_lock_enabled:Boolean(previous.profit_lock_enabled ?? true)});
      return;
    }
    const cancelling = !curveId && Boolean(draft.curve_id);
    const patch = { curve_id: curveId };
    if (cancelling) {
      const direction = order.action === 'Buy' ? 1 : -1;
      const defaults = riskValues({ ...order, curve_id: null, stop_price: null, target_price: null });
      patch.stop_price = defaults.stop_price ?? draft.stop_price;
      patch.target_price = defaults.target_price ?? draft.target_price;
      if ((order.breakeven_enabled && order.breakeven_triggered_at) || (order.profit_lock_enabled && order.profit_lock_triggered_at)) {
        patch.stop_price = direction > 0 ? Math.max(patch.stop_price, Number(order.stop_price)) : Math.min(patch.stop_price, Number(order.stop_price));
      }
    }
    updateRiskDraft(id, patch);
    if (cancelling && ((order.breakeven_enabled && order.breakeven_triggered_at) || (order.profit_lock_enabled && order.profit_lock_triggered_at))) {
      riskNotice = `已帶入停損 ${order.stop_atr_multiplier ?? 0.5} ATR／停利 ${order.target_atr_multiplier ?? 2} ATR 預設值，stop 保留已觸發的保本保護；儲存後才生效。`;
      renderRiskEditor();
    }
  }

  function riskErrorMessage(detail) {
    if (!Array.isArray(detail)) return detail?.message || detail;
    const labels = {breakeven_enabled:'固定保本開關', profit_lock_enabled:'回撤保本開關',
      core_supertrend_enabled:'SuperTrend 追蹤開關', confirmed:'確認狀態'};
    return detail.map(item => {
      const field = item.loc?.at(-1);
      return `${labels[field] || field || '出場設定'}：${item.msg}`;
    }).join('；');
  }

  async function saveRisk(event) {
    event.preventDefault();
    const id = state.selectedId;
    const draft = riskDrafts.get(id);
    if (!draft || state.editingId !== id || riskSaving.has(id)) return;
    if (draft.take_profit_mode !== 'box' && Object.hasOwn(draft, 'core_profit_lock_giveback_ratio') && !validCoreGiveback(draft.core_profit_lock_giveback_ratio)) {
      riskErrors.set(id, '請輸入 0–100 的整數百分比。');
      renderRiskEditor();
      return;
    }
    const payload = { ...draft, stop_price: draft.stop_price == null || draft.stop_price === '' ? null : Number(draft.stop_price),
      breakeven_enabled: Boolean(draft.breakeven_enabled),
      profit_lock_enabled: Boolean(draft.profit_lock_enabled),
      breakeven_trigger_points: Number(draft.breakeven_trigger_points),
      breakeven_offset_points: Number(draft.breakeven_offset_points),
      target_price: draft.curve_id || draft.target_price == null || draft.target_price === '' ? null : Number(draft.target_price) };
    if (draft.core_supertrend_enabled != null) {
      payload.core_supertrend_enabled = Boolean(draft.core_supertrend_enabled);
    }
    if (draft.take_profit_mode === 'box') {
      const order=state.orders.find(item => item.id===id);
      const box=window.BoxExitChart?.model({...order,...draft});
      if (!box) { riskErrors.set(id,'請先完成有效箱體及 0–100% 回測比例。'); renderRiskEditor(); return; }
      payload.box_exit={...draft.box_exit,top:Number(draft.box_exit.top),bottom:Number(draft.box_exit.bottom),retest_percent:Number(draft.box_exit.retest_percent)};
      payload.target_price=null; payload.curve_id=null;
      payload.breakeven_enabled=false; payload.profit_lock_enabled=false;
    }
    if (Object.hasOwn(draft, 'core_profit_lock_giveback_ratio')) {
      payload.core_profit_lock_giveback_ratio = Number(draft.core_profit_lock_giveback_ratio);
      payload.core_profit_lock_trigger_points = Number(draft.core_profit_lock_trigger_points);
    }
    riskSaving.add(id);
    renderRiskEditor();
    try {
      let result;
      for (let attempt = 0; attempt < 2; attempt++) {
        const response = await tradeFetch(`/api/trading/orders/${encodeURIComponent(id)}/risk-settings`, {
          method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload),
        });
        result = await response.json();
        if (response.status === 409 && result.detail?.code === 'confirmation_required' && !payload.confirmed) {
          if (!await confirmOperation(result.detail.message)) return;
          payload.confirmed = true;
          continue;
        }
        if (!response.ok) throw new Error(riskErrorMessage(result.detail) || '儲存出場設定失敗');
        riskDrafts.delete(id);
        riskErrors.delete(id);
        state.orders = state.orders.map((item) => item.id === id ? result : item);
        message('出場設定已儲存，系統將使用新設定監控這筆單。');
        break;
      }
    } catch (error) {
      riskErrors.set(id, error.message);
      message(error.message, true);
    } finally {
      riskSaving.delete(id);
      await refreshOrders();
      renderRiskEditor();
    }
  }

  async function cancelEntry(order) {
    const id = order.id;
    if (cancellingOrders.has(id) || !canCancelEntry(order)) return;
    const filled = Number(order.filled_quantity || 0);
    const remaining = Math.max(0, Number(order.quantity) - filled);
    const action = order.action === 'Buy' ? '買進' : '賣出';
    const text = `確定取消 ${order.contract_code} ${action}委託？\n已成交 ${filled} 口；將取消尚未成交的 ${remaining} 口。取消確認前仍可能成交；已成交部位會保留。`;
    if (!await confirmOperation(text)) return;
    if (cancellingOrders.has(id)) return;
    cancellingOrders.add(id);
    cancelErrors.delete(id);
    renderOrders();
    message('正在向券商取消未成交委託…');
    try {
      const response = await tradeFetch(`/api/trading/orders/${encodeURIComponent(order.id)}/cancel`, { method: 'POST' });
      const result = await response.json();
      if (!response.ok) throw new Error(result.detail || '取消委託失敗');
      state.orders = state.orders.map((item) => item.id === result.id ? result : item);
      renderOrders();
      let current = result;
      message('取消要求已送出，正在等待券商確認…');
      for (let attempt = 0; attempt < 10 && !['Cancelled', 'Filled', 'Failed', 'Rejected'].includes(current.entry_status); attempt++) {
        await new Promise((resolve) => setTimeout(resolve, 1000));
        const statusResponse = await fetchRead('/api/trading/orders');
        if (!statusResponse.ok) throw new Error('取消後委託狀態查詢失敗，請核對券商端');
        acceptOrders(await statusResponse.json());
        current = state.orders.find((item) => item.id === id);
        if (!current) throw new Error('找不到取消後的委託狀態，請核對券商端');
        renderOrders();
      }
      if (current.entry_status === 'Cancelled') {
        message(Number(current.filled_quantity)
          ? `未成交餘量已取消；保留 ${current.filled_quantity} 口成交部位。` : '券商已確認取消委託。');
      } else if (current.entry_status === 'Filled') {
        throw new Error(`取消未及完成，委託已全部成交 ${current.filled_quantity} 口；請確認持倉。`);
      } else {
        throw new Error(`取消尚未確認，券商狀態：${current.entry_status}。請核對券商端；系統會繼續更新委託狀態。`);
      }
    } catch (error) {
      cancelErrors.set(id, error.message);
      message(error.message, true);
    } finally {
      cancellingOrders.delete(id);
      await Promise.all([
        refreshOrders().catch((error) => cancelErrors.set(id, '委託更新失敗：' + error.message)),
        loadAccountMargin(),
      ]);
      renderOrders();
    }
  }

  function renderOrders() {
    const list = $('managed-orders');
    if (!state.orders.length) {
      list.innerHTML = '<div class="empty">尚無委託</div>';
      renderRiskEditor();
      return;
    }
    const visibleOrders=state.orders.filter((order) => !((order.core_position_id || Number(order.core_reserved_quantity)>0) && !Number(order.manageable_quantity)));
    const active = visibleOrders.filter((order) => Number(order.active));
    if (!state.selectedId || !visibleOrders.some((order) => order.id === state.selectedId)) {
      state.selectedId = (active[0] || visibleOrders[0])?.id;
      state.editingId = null;
    }
    list.innerHTML = visibleOrders.map((order) => {
      const selected = order.id === state.selectedId;
      const side = order.broker_octype === 'Cover'
        ? (order.action === 'Buy' ? '買進平倉' : '賣出平倉') : (order.action === 'Buy' ? '多單' : '空單');
      const filled = Number((order.broker_octype === 'Cover' ? order.broker_order_filled_quantity : order.filled_quantity) || 0);
      const entry = filled > 0 ? order.avg_fill_price : order.price;
      const quantityLabel = Number(order.core_reserved_quantity)>0
        ? `波段剩餘 ${order.manageable_quantity} 口 · 券商批次另承接底單 ${order.core_reserved_quantity} 口`
        : Number(order.exit_filled_quantity) > 0
        ? `剩餘 ${Math.max(0, filled - Number(order.exit_filled_quantity))} 口 · 已平 ${order.exit_filled_quantity}／原成交 ${filled} 口`
        : `${filled}/${order.quantity} 口`;
      const entryLabel = filled > 0 ? '成交均價' : '委託價';
      const actions = [];
      const closePending = order.close_attempt && !['settled','cancelled'].includes(order.close_attempt.state);
      if (Number(order.active) && Number(order.manageable_quantity)>0 && order.broker_octype !== 'Cover') {
        actions.push(`<button type="button" class="cancel-entry" data-close-position="${escapeHtml(order.id)}" ${positionBusy.has(order.id) || closePending || order.exit_trade_id || order.exit_status ? 'disabled' : ''}>${closePending ? '等待平倉確認…' : '平倉'}</button>`);
        if (!order.triggered_at && !order.exit_trade_id && !order.exit_status && !closePending && ['Filled','Cancelled','Failed','Rejected'].includes(order.entry_status)) {
          const core = order.position_role === 'core';
          actions.push(`<button type="button" data-${core ? 'swing' : 'core'}-position="${escapeHtml(order.id)}" ${positionBusy.has(order.id) || riskSaving.has(order.id) || core && !order.swing_conversion_preview ? 'disabled' : ''}>${core ? '轉為波段單' : '設為底單'}</button>`);
        }
      }
      if (canManageCurve(order)) {
        actions.push(`<button type="button" data-edit-risk="${escapeHtml(order.id)}">編輯出場</button>`);
      }
      if (canCancelEntry(order)) actions.push(`<button type="button" class="cancel-entry" data-cancel-order="${escapeHtml(order.id)}" ${cancellingOrders.has(order.id) ? 'disabled' : ''}>${cancellingOrders.has(order.id) ? '等待取消確認…' : filled ? '取消未成交餘量' : '取消委託'}</button>`);
      if (cancelErrors.has(order.id)) actions.push(`<span class="cancel-error" role="alert">${escapeHtml(cancelErrors.get(order.id))}</span>`);
      const actionMarkup = actions.length ? `<div class="managed-order-actions">${actions.join('')}</div>` : '';
      const coreSummary = `${order.target_price == null ? order.core_risk_version === 2 && !order.core_target_manual ? '固定停利待初始化' : '無固定停利' : `固定停利 ${number(order.target_price)}`} · 允許回吐 ${number((order.profit_lock_giveback_ratio ?? .5) * 100, 2)}% · ${order.core_supertrend_enabled === false ? 'SuperTrend 追蹤已關閉' : '同向 1h SuperTrend 追蹤'}`;
      const boxSummary = `箱體回測 ${number(order.box_exit?.retest_percent)}% · 出場界線 ${number(order.box_exit_price)} · ${order.box_breakout_at ? '突破後監控回測' : '等待突破'}`;
      return `<div class="managed-order ${selected ? 'selected' : ''}" data-order-id="${escapeHtml(order.id)}" tabindex="0">
        <div class="managed-order-main"><b>${order.broker_octype === 'Cover' ? '平倉委託' : order.position_role === 'core' ? '底單' : '波段單'} · ${escapeHtml(order.contract_code)} · ${side} ${quantityLabel}</b><br>
          <span class="managed-order-sub">${order.order_origin === 'external_order' ? 'App 委託已納管 · ' : order.order_origin === 'external_position' ? 'App 部位已納管 · ' : ''}${entryLabel} ${number(entry)} · ${order.broker_octype === 'Cover' ? '券商確認為平倉委託' : `停損 ${number(order.stop_price)} · ${order.take_profit_mode === 'box' ? boxSummary : order.position_role === 'core' ? coreSummary : order.curve_id ? `${order.curve_timeframe || ''} ${order.curve_kind === 'line' ? '直線' : '曲線'}；tick 碰線停利` : `固定停利 ${number(order.target_price)}`}`}</span>
          ${order.strategy_managed ? `<br><span class="managed-order-sub">策略成本 ${number(order.strategy_entry_price)} · 券商承接 ${escapeHtml((order.broker_backing_lots || []).map((lot) => `${lot.quantity}口 @ ${number(lot.broker_entry_price)}`).join('、') || '待成交核對')} · 可平 ${order.manageable_quantity} 口</span>` : ''}
        </div><span class="order-status ${order.active ? 'active' : ''}">${escapeHtml(orderStatus(order))}</span>${actionMarkup}
        ${positionErrors.has(order.id) ? `<div class="position-error" role="alert">${escapeHtml(positionErrors.get(order.id).text)}</div>` : ''}</div>`;
    }).join('');
    list.querySelectorAll('[data-order-id]').forEach((item) => {
      item.addEventListener('click', () => selectOrder(item.dataset.orderId));
      item.addEventListener('keydown', (event) => {
        if (event.target === item && (event.key === 'Enter' || event.key === ' ')) {
          event.preventDefault();
          selectOrder(item.dataset.orderId);
        }
      });
    });
    list.querySelectorAll('[data-cancel-order]').forEach((button) => {
      button.addEventListener('click', (event) => {
        event.stopPropagation();
        const order = state.orders.find((item) => item.id === button.dataset.cancelOrder);
        if (order) cancelEntry(order);
      });
    });
    for (const [selector, action, key] of [['[data-close-position]','close','closePosition'],['[data-core-position]','core','corePosition'],['[data-swing-position]','swing','swingPosition']]) {
      list.querySelectorAll(selector).forEach((button) => button.addEventListener('click',(event) => {
        event.stopPropagation();
        const id = button.dataset[key];
        const order = state.orders.find((item) => item.id === id);
        if (order) void positionAction(order,action);
      }));
    }
    list.querySelectorAll('[data-edit-risk]').forEach((button) => {
      button.addEventListener('click', (event) => {
        event.stopPropagation();
        openRiskEditor(button.dataset.editRisk);
      });
    });
    renderRiskEditor();
  }

  function positionFailure(order, action, reason) {
    const label = action === 'core' ? '設為底單' : action === 'swing' ? '轉為波段單' : '逐單平倉';
    let hint;
    if (/結果待|回應中斷|逾時|timeout|Failed to fetch|NetworkError|AbortError/i.test(reason)) {
      hint = '請先確認原指令結果與此單最新狀態；結果未確認前不要重複操作。';
    } else if (/預覽|ATR|SuperTrend|風控已更新|保護價已更新|版本|部位口數或歸屬已變更/.test(reason)) {
      hint = '請重新按轉換按鈕取得最新預覽，核對新的 ATR、停損／停利及口數後再確認。';
    } else if (/券商.*核對|核對尚未完成/.test(reason)) {
      const evidence = state.reconciliationError;
      hint = `${evidence && !reason.includes(evidence) ? `目前核對原因：${evidence}。` : ''}請等待券商核對完成，再重新操作。`;
    } else if (/tick|行情|即時來源/.test(reason)) {
      hint = '請等待此月份合約的有效即時行情恢復，再重新操作。';
    } else if (/平倉流程|平倉委託|進場委託.*結束/.test(reason)) {
      hint = '請先確認進場餘量或既有平倉結果，待委託結束後再操作。';
    } else {
      hint = '請核對此單最新狀態與上方交易提示後再操作。';
    }
    const text = `${order.contract_code} ${order.action === 'Buy' ? '多單' : '空單'} · ${label}未完成：${reason}。${hint}`;
    positionErrors.set(order.id, {action, text});
    message(text, true);
  }

  async function positionAction(order, action) {
    if (positionBusy.has(order.id) || riskSaving.has(order.id)) return;
    const core = action === 'core';
    const swing = action === 'swing';
    const wavePreview = order.swing_conversion_preview;
    if (swing && !wavePreview) {
      positionFailure(order, action, '缺少最新波段風控預覽');
      await refreshTrading().catch(() => {});
      renderOrders();
      return;
    }
    const converting = core || swing;
    const label = core ? '設為底單' : swing ? '轉為波段單' : '逐單平倉';
    const st = state.coreSupertrends?.[order.contract_code];
    const policy = state.corePolicy || {};
    const atr = coreEntryAtr();
    const preview = coreRiskPreview(order.avg_fill_price,atr,st,order.action,order.contract_tick,order.stop_price);
    let previewStop=preview.stop;
    if (core) {
      for (const floor of [order.breakeven_price,order.profit_lock_price]) {
        if (floor != null && previewStop != null) previewStop=order.action==='Buy' ? Math.max(previewStop,Number(floor)) : Math.min(previewStop,Number(floor));
      }
    }
    const description = core
      ? order.take_profit_mode === 'box'
        ? `轉換底單並鎖定 1h ATR（預估 ${number(atr,2)}）。\n停損 ${number(previewStop)}，保留較嚴格既有保護。\n保留此單已儲存箱體與 ${number(order.box_exit?.retest_percent)}% 回測停利；不啟用固定 target、固定保本或百分比回撤保本。\n同向 1h SuperTrend ±1 ATR 仍可收緊 Stop。`
        : `轉換時鎖定 1h ATR（預估 ${number(atr,2)}）。\n新停損：${number(previewStop)}（2 ATR，保留較嚴格原停損）；固定停利：${number(preview.target)}（10 ATR）。\n同向 1h SuperTrend ±1 ATR 只收緊停損；方向不同仍可轉換。\n取消畫線停利與固定保本；保留已生效保護。\n最高浮盈達 ${number(policy.profit_lock_trigger_points ?? 1000)} 點後，依 config 比例回撤保護；從切換後有效 tick 起追蹤。`
      : swing
        ? `將本單剩餘 ${order.manageable_quantity} 口轉為波段單。\n最新 1h ATR：${number(wavePreview.atr,2)}；${order.take_profit_mode === 'box' ? '停損 0.5 ATR，箱體停利沿用已儲存設定。' : '停損 0.5 ATR、停利 2 ATR。'}\n停損：${number(order.stop_price)} → ${number(wavePreview.stop_price)}（保留較嚴格既有保護）。\n停利：${number(order.target_price)} → ${number(wavePreview.target_price)}。\n${wavePreview.pending_atr ? 'ATR 待初始化：先保留原價格，資料可用後補入波段預設；逐單儲存出場設定可取消自動補入。\n' : ''}保留成本、最高浮盈 ${number(order.profit_lock_peak_points)} 點及已生效保護。\n停用底單 SuperTrend 自動收緊。\n${order.take_profit_mode === 'box'
          ? `保留已儲存箱體、${number(order.box_exit?.retest_percent)}% 回測比例及突破狀態；維持停用固定 target、固定保本與百分比回撤。`
          : '啟用波段固定保本與分段回撤；從轉換後有效 tick 起依保留的最高浮盈更新，只收緊已生效保護。\n若行情已碰到新停利或保護價，轉換生效後可能立即觸發出場。'}\n未儲存出場草稿不套用，轉換後可重新編輯出場。`
        : `以市價 MKT / IOC 平掉本單全部剩餘 ${order.manageable_quantity} 口。\n有未成交進場餘量時，先撤餘量再核對平倉。\n一次只送一筆 IOC，未全成交時請核對餘量再操作。`;
    positionBusy.add(order.id);
    renderOrders();
    try {
      if (!await confirmOperation(`環境：${state.mock ? '離線 Mock' : state.simulation ? '模擬' : '正式'}\n${label}：${order.position_role === 'core' ? '底單' : '波段單'}\n商品：${order.contract_code}\n方向：${order.action === 'Buy' ? '多單' : '空單'}\n${description}\n\n確認${converting ? '套用' : '平倉'}？`)) return;
      const response = await tradeFetch(`/api/trading/positions/${encodeURIComponent(order.id)}/${action}`,{
        method:converting ? 'PUT' : 'POST',headers:{'Content-Type':'application/json'},
        body:JSON.stringify({position_revision:order.position_revision,confirmed:true,...(swing ? {risk_revision:order.risk_revision,expected_atr:wavePreview.atr} : {}),...(core ? {expected_stop_price:previewStop,expected_atr:atr,...(atr>0 && !st?.error ? {supertrend_source_time:st?.source_time} : {})} : {})}),
      });
      const result = await response.json();
      if (!response.ok) throw new Error(typeof result.detail === 'string' ? result.detail : result.detail?.message || '操作未完成');
      positionErrors.delete(order.id);
      if (result.id) positionErrors.delete(result.id);
      if (converting) {
        // Conversion succeeded independently of any earlier risk edit failure.
        // Retain unsaved drafts, but close the old editor; revision checking
        // requires reviewing/restoring a stale draft before it can save.
        riskErrors.delete(order.id);
        if (result.id) riskErrors.delete(result.id);
        state.editingId = null;
      }
      message(converting ? (swing ? '已轉為波段單，原成本與已生效保護已保留。' : '底單設定已保存。') : '平倉要求已接受，請查看券商成交與剩餘口數。');
      if (converting && result.id) state.selectedId=result.id;
      await refreshTrading().catch(() => message('操作已成功，但畫面狀態更新失敗；請重新整理確認，勿重複送出。', true));
    } catch (error) {
      positionFailure(order, action, error.message);
      await refreshTrading().catch(() => {});
    }
    finally { positionBusy.delete(order.id); renderOrders(); }
  }

  function selectOrder(id) {
    if (state.selectedId !== id) state.editingId = null;
    state.selectedId = id;
    riskNotice = '';
    renderOrders();
  }

  function acceptOrders(orders) {
    const cancellationConfirmed = orders.some((order) => {
      const current = state.orders.find((item) => item.id === order.id);
      return current && current.entry_status !== 'Cancelled' && order.entry_status === 'Cancelled';
    });
    // A response begun before a save must not roll back its newer revision.
    state.orders = orders.map((order) => {
      const current = state.orders.find((item) => item.id === order.id);
      return current && Number(current.risk_revision) > Number(order.risk_revision) ? current : order;
    });
    for (const order of state.orders) {
      const failure = positionErrors.get(order.id);
      if (failure && ((failure.action === 'core' && order.position_role === 'core') ||
          (failure.action === 'swing' && order.position_role === 'swing'))) positionErrors.delete(order.id);
    }
    for (const id of riskDrafts.keys()) if (!orders.some((order) => order.id === id)) riskDrafts.delete(id);
    for (const order of state.orders) if (order.entry_status === 'Cancelled') cancelErrors.delete(order.id);
    if (cancellationConfirmed) void loadAccountMargin();
  }

  async function refreshOrders() {
    const response = await fetchRead('/api/trading/orders');
    if (!response.ok) return;
    acceptOrders(await response.json());
    renderOrders();
  }

  async function refreshTrading() {
    if (refreshing) return;
    refreshing = true;
    try {
      const [response, stateResponse] = await Promise.all([
        fetchRead('/api/trading/status'),
        state.mock || Date.now() - lastStateAt > 30000 ? fetchRead('/api/state') : Promise.resolve(null),
      ]);
      if (!response.ok) throw new Error('無法確認交易服務健康狀態');
      const info = await response.json();
      if (typeof window === 'object') window.TradeLatency?.received(info.latency);
      setMode(info);
      if (info.orders) acceptOrders(info.orders);
      renderExternalPositions(info);
      await loadCurves();
      renderOrders();
      if (typeof window === 'object') window.TradeLatency?.rendered(info.latency, state.orders);
      if (!Array.isArray(info.entry_contracts) && state.contracts.length === 0 && info.connected) await loadContracts();
      if ((state.mock || Date.now() - lastMarginAt > 30000) && info.connected) await loadAccountMargin();
      if (stateResponse) {
        if (stateResponse.ok) {
          state.atr = (await stateResponse.json()).hourly_atr;
          renderRiskEditor();
        }
        lastStateAt = Date.now();
      }
    } catch (error) {
      state.connected = state.entryReady = state.manualReady = false;
      $('trade-connection').textContent = '連線狀態查詢失敗：' + error.message;
      $('trade-connection').className = 'trade-connection bad';
      $('auto-exit-state').textContent = '保護狀態無法確認，請檢查獨立告警與券商端';
    } finally {
      refreshing = false;
    }
    renderPreview();
    renderEntry();
  }

  function renderEntry() {
    const entry = entrySnapshot;
    const side = entry?.action === 'Sell' ? '向下突破做空' : '向上突破做多';
    const labels = { armed: '等待' + side, submitting: '送單中，請勿重複送單', triggered: '已觸發' + (entry?.action === 'Sell' ? '做空' : '做多'), failed: '已停止，請核對委託狀態', cancelled: '已取消' };
    $('entry-state').textContent = entry
      ? `${entry.contract_code} · [${entry.timeframe || '1h'}] ${entry.kind === 'line' ? '直線' : '曲線'} #${entry.curve_id} · ${entry.quantity} 口 · ${side}：${labels[entry.state] || entry.state}${entry.error ? ' · ' + entry.error : ''}`
      : entryEnabled ? '尚未啟用畫線進場' : '自動進場：停用，請檢查 config/trading.json';
    if (entry?.state === 'armed' && !state.entryReady) $('entry-state').textContent += ' · 即時行情／券商未就緒，恢復後等待新訊號';
    else if (entry?.state === 'armed' && state.historyPending) $('entry-state').textContent += ' · 歷史回補中，仍檢查相鄰完整收定 1 分 K 訊號';
    const quantity = Number($('entry-quantity').value);
    const validCurve = state.curves.some((curve) => String(curve.id) === $('entry-curve').value);
    $('entry-arm').textContent = '啟用一次突破' + (entryAction() === 'Sell' ? '做空' : '做多');
    const coreEntry=$('entry-position-role')?.value==='core';
    const st=state.coreSupertrends?.[selectedContract()?.code];
    const coreReady=coreEntryAtr()>0 || state.liveTickTrading;
    $('entry-arm').disabled = entryBusy || !state.connected || !entryEnabled || !selectedContract() || (coreEntry && !coreReady)
      || !validCurve || !Number.isInteger(quantity) || quantity < 1 || quantity > 100
      || (!state.liveTickTrading && $('entry-position-role')?.value !== 'core' && !(Number(state.atr) > 0)) || ['armed', 'submitting'].includes(entry?.state);
    $('entry-cancel').disabled = entryBusy || entry?.state !== 'armed';
  }

  async function controlEntry(cancel = false) {
    if (entryBusy) return;
    const curveId = Number($('entry-curve').value);
    const quantity = Number($('entry-quantity').value);
    const contract = selectedContract();
    const simulation = state.simulation;
    const action = entryAction();
    if (!cancel) {
      if (!curveId || !contract || !Number.isInteger(quantity) || quantity < 1 || quantity > 100) {
        $('entry-message').textContent = '請先保存直線或曲線、選擇合約，並輸入 1 到 100 的整數口數。';
        return;
      }
      const mode = state.mock ? '離線 Mock' : simulation ? '券商 Simulation' : '正式交易';
      const side = action === 'Sell' ? '向下突破做空（賣出）' : '向上突破做多（買進）';
      const curve = state.curves.find((item) => Number(item.id) === curveId);
      const profile=$('entry-position-role')?.value==='core'
        ? `底單：成交時鎖定 1h ATR，固定停損 2 ATR、固定停利 10 ATR；同向月份合約 1h SuperTrend ±1 ATR 每小時只收緊，方向不同仍可進場。ATR 缺少時固定價待初始化；最高浮盈達 ${number(state.corePolicy?.profit_lock_trigger_points ?? 1000)} 點後依 config 比例回撤保護。`
        : `波段單：依成交均價設定停損 ${state.stopAtrMultiplier ?? 0.5} 倍、停利 ${state.targetAtrMultiplier ?? 2} 倍進場 1h ATR；ATR 缺少時先送單，固定價待初始化，期間保本及回撤仍使用有效 tick。`;
      if (!await confirmOperation(`環境：${mode}\n合約：${contract.code}\n線條：${curve ? curveLabel(curve) : '#' + curveId}\n訊號：相鄰已收盤 1 分 K 穿越\n方向：${side}\n口數：${quantity}\n委託：市價 MKT / IOC\n僅觸發一次。\n${profile}\n確認啟用？`)) return;
    }
    entryBusy = true;
    renderEntry();
    try {
      const response = await tradeFetch('/api/trading/curve-entry', {
        method: cancel ? 'DELETE' : 'POST', headers: { 'Content-Type': 'application/json' },
        ...(cancel ? {} : { body: JSON.stringify({ curve_id: curveId, contract_code: contract.code,
          action, quantity, simulation, confirmed: true, position_role:$('entry-position-role')?.value || 'swing' }) }),
      });
      const result = await response.json();
      if (!response.ok) throw new Error(typeof result.detail === 'string' ? result.detail : '請檢查輸入欄位');
      $('entry-message').textContent = cancel ? '已取消等待進場。' : `已啟用一次突破${action === 'Sell' ? '做空' : '做多'}。`;
      await refreshTrading();
    } catch (error) {
      $('entry-message').textContent = error.message;
    } finally {
      entryBusy = false;
      renderEntry();
    }
  }

  async function subscribeSelectedContract() {
    const contract = selectedContract();
    if (!contract || !state.connected) return;
    try {
      const response = await tradeFetch('/api/trading/subscribe', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ contract_code: contract.code }),
      });
      if (!response.ok) throw new Error((await response.json()).detail || '行情訂閱失敗');
    } catch (error) {
      $('trade-connection').textContent = error.message;
      $('trade-connection').className = 'trade-connection bad';
    }
  }

  function syncOrderType() {
    const limit = $('trade-price-type').value === 'LMT';
    const select = $('trade-order-type');
    for (const option of select.options) {
      option.disabled = option.value === 'ROD' && !limit;
    }
    select.value = limit ? 'ROD' : 'IOC';
  }

  async function submitOrder() {
    if (busy) return;
    const simulation = state.simulation;
    const contract = selectedContract();
    const action = currentAction();
    const quantity = Number($('trade-quantity').value);
    const priceType = $('trade-price-type').value;
    const orderType = $('trade-order-type').value;
    const price = Number($('trade-price').value || 0);
    const role = $('trade-position-role')?.value || 'swing';
    const curveId = role === 'core' ? null : $('trade-curve').value ? Number($('trade-curve').value) : null;
    if (priceType !== 'LMT' && orderType === 'ROD') {
      message('期貨市價／範圍市價不可搭配 ROD，請選擇 IOC 或 FOK。', true);
      return;
    }
    if (!contract || !Number.isInteger(quantity) || quantity < 1 || (priceType === 'LMT' && !(price > 0))) {
      message('請確認月份、口數與委託價格。', true);
      return;
    }
    const entry = priceType === 'LMT' ? price : state.price;
    const atr = role === 'core' ? coreEntryAtr() : state.atr;
    const side = action === 'Buy' ? '多單' : '空單';
    const coreLevels = coreRiskPreview(entry,atr,state.coreSupertrends?.[contract.code],action,contract.tick);
    const stop = role === 'core' ? coreLevels.stop : entry && atr ? entry - (action === 'Buy' ? 1 : -1) * (state.stopAtrMultiplier ?? 0.5) * atr : null;
    const target = role === 'core' ? coreLevels.target : entry && atr ? entry + (action === 'Buy' ? 1 : -1) * (state.targetAtrMultiplier ?? 2) * atr : null;
    const summary = `環境：${simulation ? '模擬' : '正式'}\n商品：${contract.delivery_month} ${contract.name}\n方向：${side} · ${quantity} 口\n委託：${priceType} / ${orderType}${priceType === 'LMT' ? ' / ' + number(price) : ''}\n停損：${number(stop)}\n停利：${curveId ? `${curveLabel(state.curves.find((curve) => Number(curve.id) === curveId) || { id: curveId })}，1m K 收盤穿越觸發` : number(target)}\n\n確認送單？`;
    const pendingRisk = role === 'core' ? stop == null : !(atr > 0);
    if (!await confirmOperation(summary + (role === 'core' ? `\n底單：成交時鎖定 1h ATR；固定停損 2 ATR、固定停利 10 ATR，同向 1h SuperTrend ±1 ATR 只收緊。最高浮盈達 ${number(state.corePolicy?.profit_lock_trigger_points ?? 1000)} 點後依 config 比例回撤保護。` : '\n波段單')
      + (pendingRisk ? '\n歷史指標待初始化，目前無對應固定停損／停利；有效 tick 的保本／回撤仍監控，資料可用後補入。' : ''))) return;
    busy = true;
    $('trade-submit').disabled = true;
    message('委託送出中…');
    try {
      const response = await tradeFetch('/api/trading/orders', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          contract_code: contract.code, action, quantity, price, price_type: priceType,
          order_type: orderType, curve_id: curveId, simulation, confirmed: true, position_role:role,
        }),
      });
      const result = await response.json();
      if (!response.ok) throw new Error(result.detail || '委託失敗');
      message(`已送出委託 ${result.entry_trade_id}；狀態 ${result.entry_status || '處理中'}`);
      state.selectedId = result.core_position_id || result.id;
      await refreshTrading();
    } catch (error) {
      message(error.message, true);
    } finally {
      busy = false;
      renderPreview();
    }
  }

  $('trade-price-type').addEventListener('change', () => {
    syncOrderType();
    renderPreview();
  });
  $('trade-contract').addEventListener('change', () => {
    state.price = null;
    state.entryReady = state.manualReady = false;
    $('trade-price').value = '';
    subscribeSelectedContract(); refreshTrading(); renderPreview(); renderEntry();
  });
  $('trade-price').addEventListener('input', renderPreview);
  $('trade-position-role')?.addEventListener('change', renderPreview);
  $('entry-position-role')?.addEventListener('change', renderEntry);
  $('trade-quantity').addEventListener('input', renderPreview);
  $('trade-curve').addEventListener('change', renderPreview);
  for (const id of ['manual-direction', 'entry-direction']) {
    const buttons = $(id).querySelectorAll('[data-action]');
    buttons.forEach((button) => {
      button.setAttribute('aria-pressed', String(button.classList.contains('active')));
      button.addEventListener('click', () => {
        buttons.forEach((item) => {
          item.classList.toggle('active', item === button);
          item.setAttribute('aria-pressed', String(item === button));
        });
        id === 'manual-direction' ? renderPreview() : renderEntry();
      });
    });
  }
  const tabs = Array.from(document.querySelectorAll('.trade-tabs [role="tab"]'));
  function selectTab(tab) {
    tabs.forEach((item) => {
      const selected = item === tab;
      item.setAttribute('aria-selected', String(selected));
      item.tabIndex = selected ? 0 : -1;
      $(item.getAttribute('aria-controls')).hidden = !selected;
    });
  }
  tabs.forEach((tab, index) => {
    tab.addEventListener('click', () => selectTab(tab));
    tab.addEventListener('keydown', (event) => {
      let next;
      if (event.key === 'ArrowRight') next = (index + 1) % tabs.length;
      else if (event.key === 'ArrowLeft') next = (index + tabs.length - 1) % tabs.length;
      else if (event.key === 'Home') next = 0;
      else if (event.key === 'End') next = tabs.length - 1;
      else return;
      event.preventDefault();
      selectTab(tabs[next]);
      tabs[next].focus();
    });
  });
  $('entry-curve').addEventListener('change', renderEntry);
  $('entry-quantity').addEventListener('input', renderEntry);
  $('trade-submit').addEventListener('click', submitOrder);
  $('margin-refresh').addEventListener('click', loadAccountMargin);
  $('entry-arm').addEventListener('click', () => controlEntry());
  $('entry-cancel').addEventListener('click', () => controlEntry(true));

  $('risk-editor').addEventListener('submit', saveRisk);
  $('risk-mode').addEventListener('change', (event) => changeRiskMode(state.selectedId, event.target.value === 'box' ? 'box' : event.target.value ? Number(event.target.value) : null));
  $('risk-box-draw').addEventListener('click',async () => {
    const id=state.editingId, order=state.orders.find(item=>item.id===id);
    if (!order || state.selectedId!==id) return;
    try {
      await window.SNRChart.drawBox(effectiveRiskOrder(order),box => {
        if (state.editingId!==id || state.selectedId!==id) return;
        const draft=riskDrafts.get(id);
        if (draft?.take_profit_mode==='box') updateRiskDraft(id,{box_exit:{...draft.box_exit,...box}});
      });
    } catch(error) { message(error.message,true); }
  });
  for (const [id,key] of [['risk-box-top','top'],['risk-box-bottom','bottom'],['risk-box-percent','retest_percent']]) {
    $(id).addEventListener('input',event => {
      const draft=riskDrafts.get(state.selectedId);
      if (draft?.take_profit_mode==='box') updateRiskDraft(state.selectedId,{box_exit:{...draft.box_exit,[key]:event.target.value===''?null:Number(event.target.value)}});
    });
  }
  for (const key of ['stop', 'target']) {
    $('risk-' + key).addEventListener('input', (event) => updateRiskDraft(state.selectedId, { [key + '_price']: event.target.value }));
  }
  $('risk-breakeven').addEventListener('change', (event) => updateRiskDraft(state.selectedId, { breakeven_enabled: event.target.checked }));
  $('risk-profit-lock').addEventListener('change', (event) => updateRiskDraft(state.selectedId, { profit_lock_enabled: event.target.checked }));
  $('risk-core-giveback').addEventListener('input', (event) => changeCoreGiveback(event.target.value));
  $('risk-core-giveback-number').addEventListener('input', (event) => changeCoreGiveback(event.target.value));
  $('risk-close').addEventListener('click', closeRiskEditor);
  $('risk-core-trigger').addEventListener('input', (event) => updateRiskDraft(state.selectedId, { core_profit_lock_trigger_points: event.target.value }));
  $('risk-core-supertrend').addEventListener('change', (event) => updateRiskDraft(state.selectedId, { core_supertrend_enabled: event.target.checked }));
  for (const [id, key] of [['trigger', 'breakeven_trigger_points'], ['offset', 'breakeven_offset_points']]) {
    $('risk-breakeven-' + id).addEventListener('input', (event) => updateRiskDraft(state.selectedId, { [key]: event.target.value }));
  }
  $('risk-reset').addEventListener('click', () => {
    riskDrafts.delete(state.selectedId);
    riskErrors.delete(state.selectedId);
    riskNotice = '';
    renderRiskEditor();
  });

  syncOrderType();
  window.TradingUI = { updateRiskDraft, message, refreshOrders, refresh: refreshTrading, refreshCurves: loadCurves, confirm: confirmOperation };
  document.addEventListener('trendlines-changed', () => loadCurves().catch((error) => message(error.message, true)));
  fetchRead('/api/state').then((response) => response.json()).then((data) => {
    state.atr = data.hourly_atr;
    renderPreview();
  }).catch(() => {});
  loadCurves().catch((error) => message(error.message, true));
  refreshTrading();
  refreshPendingCommand();
  setInterval(() => {
    refreshPendingCommand();
    if (lastTradeStatusAt && Date.now() - lastTradeStatusAt > 15000) {
      state.connected = state.entryReady = state.manualReady = false;
      $('trade-connection').textContent = '交易狀態更新逾時';
      $('trade-connection').className = 'trade-connection bad';
      $('auto-exit-state').textContent = '保護狀態無法確認，請檢查獨立告警與券商端';
      renderPreview();
      renderEntry();
    }
    refreshTrading();
  }, 2500);
})();
