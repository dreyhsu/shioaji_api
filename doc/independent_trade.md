# 獨立 trade 服務

2026-11-24：月份合約底單的 1h SuperTrend 與 Dashboard／monitor 共用已確認無成交區間覆蓋判定。已確認空白不補造價格、不改寫真實分鐘數；可由實際成交及無成交證據完整覆蓋的小時，正常延續指標。未知缺棒仍暫停更新，已儲存停損只收緊；本項實作與指標檢查不等於券商實際沖銷驗收。

模式改由 `config/runtime.ini` 控制（預設 Mock），不接受模式命令列參數。整體啟動與設定以 [runtime_and_dashboard.md](runtime_and_dashboard.md) 為準；以下個別服務命令只會在設定為非 Mock 時連線。
2026-11-01。使用 conda `tss`，支援 macOS／Windows；正式部署於 Windows laptop。本次只做離線開發與測試，未登入券商、送單或部署。

## 所有送單與歷史回補分離（2026-11-24 最新更新）

本節取代舊版「曲線自動進場等待整份歷史就緒」及「新單指標缺少一律拒單」限制。正式／模擬獨立 trade 的手動進場、曲線自動進場、逐單手動平倉及所有出場保護，不會只因歷史缺口、回補未完成、`bars.ready=false` 或 `history_not_bridged` 停用。即時行情及接收時間、monitor 同步、fetcher 模式／instance／generation、時段、券商委託／部位核對、未知指令及持久化 claim 仍須通過，SDK 送單前再核對有效 tick。

曲線突破仍以相鄰完整收定 1 分 K 判斷，沿用保存的來源週期幾何、曲線版本與收盤後 60 秒訊號有效期；缺少必要相鄰棒或控制點時等待新有效訊號，不跨缺棒、不用 tick 直接進場。訊號商品及實際月份合約的即時 tick 均須有效；月份合約不再要求收定 K 或全歷史就緒。API 的 `bars_ready`／`contract_bars_ready` 繼續忠實呈現歷史健康，新增 `curve_entry_ready` 表示即時送單條件，並不保證當下已有突破訊號。

新波段單若無可用 1h ATR，先保存 `atr=0`、固定停損／停利為空及持久化 `managed_pending_atr` 記錄，仍可送單，固定保本／回撤使用有效 tick。後續指標可用時按實際成交均價及該單保存的 ATR 倍數補上停損／停利（預設 0.5／2），保留畫線停利選擇、已生效保護及逐單自訂值。使用者儲存風控會取消該單待補預設，重啟不遺失尚待初始化的記錄。

新底單若月份合約完整已收定 1h SuperTrend 尚不可算，先保存無固定停損的底單策略；專用 tick 回撤保護照常追蹤。指標恢復且方向與持倉一致時初始化 SuperTrend 停損，保留較緊的既有回撤保護，且不以新停損追溯碰價舊 tick。已有有效指標時仍檢查方向及 tick 是否已越過停損。既有單切換底單仍須逐單確認及有效 SuperTrend，不能因這項改動批次切換。

Dashboard 的送單預覽及確認視窗會明示尚無對應 ATR／SuperTrend 固定保護，歷史健康與即時送單狀態分開顯示。自動回補維持原排程、不補造空白分鐘，不新增券商登入或行情來源。這些是程式與離線驗證行為；執行中的正式服務須經明確安排重啟才採用，未以正式測試單驗收。

## App 掛單自動納管與券商部位優先（2026-11-18 使用者最新更新）

本節取代下文舊版的「未管理掛單需人工核對」、「自動接管後仍須逐單保存風控」及「已結案批次只能保持衝突」規則。已配置實際月份合約的 App 委託，會由 trade 自動納管；Dashboard 不需要另做核對。掛單、改價、成交、取消與剩餘口數沿用原券商 session 同步，API 查詢仍只讀背景快照，不新增登入。正常 App 委託不再因來源不同而關閉全域送單閘門。

`broker_external_orders` 保存帳戶雜湊、商品、方向、交易日、seqno／ordno 的唯一身分與券商委託快照；App 開倉、平倉掛單均顯示於 Dashboard。改價讀取券商 `modified_price`，委託口數讀取 `order_quantity`，缺欄位時才沿用原委託值。新倉的已成交口數以未平倉進場批次核對，Auto 單中的平倉與新倉不混帳。App 平倉掛單尚未結束時，不對同部位再發一筆自動平倉；取消與成交後自動解除保留。

委託與兩次未平倉明細一致後，trade 以券商剩餘口數修正本機；保留原進場帳與逐單風控，`position_sync_events` 保存修正前後與來源證據。若本機已結案但券商仍持有同一唯一進場批次，會更正原管理紀錄；舊出場執行證據移至 `broker_unallocated_exit` 保留，不重播舊委託、不重複建進場帳。尚未收到已實現損益明細時，剩餘口數先同步，出場均價與損益標示待補；之後以原 session 自動回補可唯一配對的真實明細，不補造盤中成交時間或價格。

新納管部位預設啟用 2×1h ATR 固定停利、固定保本、獲利回撤保本；固定停損預設為 0.5×1h ATR（2026-11-19 更新）。以前自動接管但風控版本仍為 0、從未儲存設定的部位，也補上這些預設；已儲存的逐單設定不覆寫。缺 ATR 時不捏造固定停損停利，保本／回撤仍按有效 tick 監控；歷史指標可用後自動補入固定預設價。單純刷新未改變保護價的最高浮盈，不再使風控編輯版本失效；保護價或規則實際改變仍須通過版本檢查。

身分欄位尚未完整或資料正在變動時自動重試；不拿不完整資料送單。未知本機指令／claim、無法唯一對應的批次，以及未配置行情的商品仍保留安全閘門，不能猜測配對或略過券商核對。所有券商 I/O 仍在原背景執行緒，計算與 SQL 寫入不夾帶券商查詢；ATR 僅於新單／缺失預設時按資料版本快取計算，不在每次掛單輪詢掃描完整歷史。

Windows／conda `tss` 驗證：相關交易、部位、保本與帳務回歸批次 200 項通過，最新 App 同步專項 17 項通過（與回歸批次有重疊），另通過委託顯示、風控編輯、取消的 Node 測試。2026-11-18 20:20 協作重啟 production 完成，未強制結束程序；20:23 讀取快照確認後續定時核對持續 `broker_ready=true`、`reconciliation_error=null`，行情與手動下單就緒，兩筆未設定過個別風控的自動接管部位已啟用三項預設保護，`pending_external_risk=0`。當時沒有 App 未結束掛單，未為驗收額外送出正式測試單；掛單生命週期以隔離的假券商驗證。

## 部位核對診斷與歷史批次衝突（2026-11-18；歷史限制以上節最新規則為準）

自動同步遇到已接管／已存在本機歷史的進場批次時，保留核對閘門並明示歷史批次與本機剩餘部位衝突，不再只顯示 `ValueError`。不重複接管、不重啟已結案單；後續每次券商核對仍會重新比較，資料一致時自動恢復，真正新批次另建管理單並等待保存風控。這不代表可以忽略券商仍回報的部位。

`reconciliation_diagnostic` 僅提供失敗步驟、例外型別與本專案程式位置，不包含任意例外全文、帳戶、憑證或 traceback locals。App 未結束委託仍阻擋送單，但背景可沿用原 session 做唯讀部位／明細驗證，該路徑不修帳、不接管、不下單。Windows owner／停止記錄的原子替換遇短暫檔案占用時最多嘗試四次，持續失敗仍停止啟動，保留原記錄且不強制結束舊服務。

2026-11-18 Windows／conda `tss` 驗證：部位核對與接管 43 項、協作停止 16 項、啟動器 34 項通過（另 1 項略過）。19:38 依原 production 設定協作重啟完成，未強制結束程序；現場 `broker_ready=true`、`reconciliation_error=null`、手動下單與行情健康檢查通過。現有 App 接管單仍須逐單保存風控；驗證沒有額外登入查詢、手動送單或取消使用者掛單。

## 新單預設風控（2026-11-18 使用者更新）

之後的手動／曲線進場管理單，預設啟用兩倍 1h ATR 固定停利、固定保本、獲利回撤保本；固定停損預設為 0.5 倍 1h ATR（2026-11-19 更新）。2026-11-26 起可在 `config/trading.ini` 的 `[settings]` 設定 `stop_atr_multiplier = 0.5` 與 `target_atr_multiplier = 2.0`，須為有限正數。倍數於新單建立／外部納管時動態讀取並逐單保存，後續成交均價更新及缺 ATR 後補均沿用保存值，修改 INI 不覆寫既有單。無效倍數整對沿用本程序上一份有效值，首次無有效值則用 0.5／2，狀態顯示 `atr_config_error`。價格依實際成交均價及合約 tick 對齊，不乘上口數。回撤追蹤從首次確認成交開始，不納入等待成交期間的 tick 極值。明確選擇畫線停利時，仍由該線條取代固定 target；全域自動出場開關及原健康／核對閘門維持有效。

既有單與已保存的逐單開關不批次改寫。外部 App 接管單仍須保存風控才開始自動管理，Dashboard 草稿預選固定保本與獲利回撤保本，保存前不啟動。固定保本點數與回撤門檻／級距沿用 `config/trading.ini`（目前固定保本超過 200 點、保留 10 點，回撤門檻 300 點）。更新後須重啟 trade／Dashboard 並重新整理頁面，新預設才套用至之後建立的單。

## 所有出場保護改用有效 tick（2026-11-18 使用者更新）

本節取代本文舊版「畫線／固定出場及固定保本等待收定 1 分 K」與「獲利回撤保本要求已收定歷史就緒」的規則。正式／模擬獨立 trade 的固定停損停利、固定保本與獲利回撤保本皆使用實際月份合約的有效 tick；畫線停利使用 TMFR1 的有效 tick，多單在線上／下方、空單在線上／上方觸發市價 IOC 平倉。開盤不等待首根 K 收定；歷史缺棒、回補、`bars.ready=false`、`history_not_bridged` 不阻擋這些出場保護。曲線突破進場仍使用相鄰完整收定 1 分 K，預設風控的 1h ATR 計算不變。

保留 monitor 即時同步、行情時間與接收時間、tick fetcher 模式／instance／generation／健康、交易時段、券商委託與剩餘部位核對、自動出場設定及持久化送單 claim。券商 I/O 仍由原背景執行緒處理，平倉送出前再檢查即時行情；來源失效仍暫停。不新增 session／訂閱，也不直接讀 acquisition DB。

原 `managed_profit_lock_ticks` 游標擴充供月份合約的所有出場保護共用；`managed_tick_exit_hits` 保存已觀察到的 stop／target／curve 碰價證據，`managed_curve_exit_ticks` 保存訊號 tick 游標，`managed_tick_risk_rules` 保存使用者儲存設定的生效時間。每單每輪最多讀 256 筆 tape tick；曲線單分給月份及訊號商品各 128 筆，有剩餘立即喚醒下一輪，不用最新價越過尚未消費的 tick。同批碰價後反彈仍保留觸發證據；啟用／設定前、過期、亂序、未發布 head 或舊世代 tick 不用作訊號。逐筆計算不持有 DB 寫鎖，沒有變化不額外保存游標。

曲線沿用完整來源週期的控制點／索引，依 tick 時間投影；只延伸日曆時間座標，不產生虛構 OHLC。歷史缺口本身不阻擋，但控制點或必要幾何確實不可解析時，只暫停該筆曲線停利，固定停損繼續監控。快照新增 `exit_signal_mode=tick`；`closed_1m_ready` 保留為歷史資訊，不用來判定 tick 出場保護。Mock 的離線曲線回放邏輯維持既有模式。

## 延遲追蹤與成交回報喚醒（2026-11-14，P2）

`latency_events` 保存新的端到端診斷事件，`latency_order_links`／`latency_entry_links` 保存本機委託及啟用曲線與原指令的關聯。手動委託沿用持久化 command ID 作 trace ID；曲線進場沿用啟用指令的 trace，另記 `signal_minute`。舊單沒有歷史 trace 時仍可按本機 order ID 查新事件，不補造舊時間或 SDK ID。

時間點包含 Dashboard 收到請求／回應就緒、command accepted／processing／completed、訊號判斷開始／完成、SDK 進出場與撤單開始／完成／失敗、券商查詢、SDK cache 首次觀察到狀態變更、callback 接收／消化、成交成功保存、快照發布、瀏覽器呈現及 Telegram 開始／完成。追蹤區分 SDK 成功後的本機保存失敗，不把後者記為券商拒單。`snapshot_published` 表示已提交快照；每單狀態版本改變另記 `order_snapshot_published`。

所有服務端 `occurred_at` 明確使用 Asia/Taipei `+08:00`。每筆有追蹤 recorder 的 `instance`，交易事件另記 session generation；fetcher／monitor 保留來源 instance／generation。`monotonic_ns` 與 `elapsed_ms` 只可在同一 recorder instance 內比較；重啟不延用舊 monotonic 起點，跨程序採事件牆鐘，須考慮系統校時。SDK cache 的事件表示本機第一次讀到該版本，不代表能觀察到 SDK 內部真正改寫的瞬間。

callback 僅擷取白名單識別欄位、接收時間並放入最多 1,024 筆的記憶體佇列，設定 wake event；不執行券商 I/O、SQLite 或持有風控鎖。原 `independent-trade` worker 在喚醒後消化事件、讀 SDK cache、保存成交與發布快照。重複／亂序 callback 不直接修改成交，舊世代丟棄；SDK cache 的累計成交口數或已終結狀態若倒退，不覆蓋已確認結果。佇列滿會留下診斷並要求原 worker 補查；不從 callback 下單或重送。

`config/market_health.ini` 新增 `pending_order_sync_seconds`，預設 2 秒。只有未終結／未完整確認委託或需要回報修復時採此間隔補查；終結後回到原 `order_sync_seconds`，正常 callback 仍優先讀 cache。既有新倉前強制核對保持不變。喚醒可省去閒置時的 0.5 秒輪詢等待，無法中斷正在等待的 SDK 呼叫，也不改收定 1 分 K 規則。

追蹤使用每 recorder 最多 4,096 筆的記憶體緩衝及短 SQLite 等待；儲存故障／滿載只記診斷 error／dropped，不阻斷送單、通知或登出。`status.latency_health` 顯示緩衝及 callback 資訊。無憑證、帳號或任意 exception／callback 全文；只保存白名單識別及狀態。診斷表目前不自動輪替，需納入 DB 容量管理；來源原始稽核事件維持既有保存規則。

fetcher 在 acquisition DB 記錄 `bar_published` 與理論 `closed_at`，monitor 在 unified DB 記錄採用／就緒及來源發布時間；可依商品與分鐘串連。理論 K 收盤時間是 metadata，不冒充曾在該瞬間收到事件；舊 fetcher 無紀錄時保留未知。Telegram 完成表示本機記錄傳送結果，不是手機彈出時間。瀏覽器透過兩次 animation frame 回報呈現取樣與 `performance.now()` 間隔；背景分頁可延遲取樣，客戶端資料僅作診斷，不更新健康或作交易判斷。P3 的畫面等待拆分及 SSE 尚未實作。

唯讀查詢（不登入券商）：

```text
conda run -n tss python tools/trace_latency.py --order-id <本機委託ID>
conda run -n tss python tools/trace_latency.py --command-id <指令ID>
conda run -n tss python tools/trace_latency.py --signal-minute "2026-11-13 12:28:00" --code TMFR1 --fetcher-db data/market_fetchers.db
conda run -n tss python tools/trace_latency.py --snapshot-id <快照ID>
```

Dashboard `GET /api/latency?order_id=...` 或 `?trace_id=...` 只讀本模式／商品的紀錄；瀏覽器回報使用 `POST /api/latency/browser`，只接收既有指令／委託的診斷欄位。服務下次正常啟動後生效；本次未登入券商、下單或重啟正式服務。測試寫入同樣經過 `db.connect` 的暫存 DB 保護，並另測正式 DB 路徑會被拒絕。


## 分工

```text
kbar_fetcher（歷史回補） ─┐
                         ├→ market_fetchers.db → monitor → tmf.db → trade
 tick_fetcher（即時行情） ┘                                  ↑
                                                    Dashboard 交易指令
```

`src/trade.py` 是常駐本機 API，預設 `127.0.0.1:8766`，一個程序、一個券商 session。`trade_service.py` 共用既有委託／成交／部位邏輯，但不註冊行情 callback、不訂閱 tick、不查歷史行情。Dashboard 正式／模擬模式改用 `TradeClient`，不再建立 `TradingService`；`runtime.ini` 的 Mock 模式 保留原來完全離線的回放引擎。

API handler 只寫指令或讀背景快照；所有券商 I/O 由同一背景執行緒依序處理。開啟 Dashboard、查詢訂單／保證金／合約不會額外登入或觸發券商查詢。背景委託狀態 RPC 依 `market_health.ini` 的 `order_sync_seconds` 節流（預設 60 秒），其間讀取 SDK 主動回報維護的本機 trade cache；保證金也由背景更新。

## 啟動

在專案根目錄開不同視窗，以下命令會連線券商；`simulation` 不是離線 Mock：

```text
conda run --no-capture-output -n tss python -X utf8 -u src/trade.py --db data/tmf.db
conda run --no-capture-output -n tss python -X utf8 -u src/dashboard.py --db data/tmf.db --trade-url http://127.0.0.1:8766
```

- 模式從 `config/runtime.ini` 讀取；正式環境須在檔案設定 `production` 並設定本機 CA。Dashboard 的模式、DB 路徑、商品代碼必須與 trade 一致，否則拒絕交易指令。
- `--config` 指向 `config/market_services.ini`，控制排程與交易日曆；`--health-config` 控制健康驗證及委託核對間隔；`--settings` 指向自動交易／保本設定。`--no-telegram` 關閉成交通知。
- trade 只允許 loopback 位址、單一 worker，不可使用 reload／多 worker 開出多個 session。健康檔與鎖沿用 `.health/<DB檔名>/trading-<code>.json` 的既有路徑格式，與舊內嵌交易服務互斥。
- 一般登入窗口為 08:44–13:46、14:59–次日 05:01，仍須經日曆驗證。休息期間 API 常駐且不登入；登出前盡可能核對狀態，不自動平倉、撤單或刪除不明委託。SDK 阻塞可能使實際登出晚於排程。
- 非預期斷線預設暫停；只有 `trading_reconnect_enabled=true` 才啟用自動重連，啟用前仍須券商模擬驗收。重新登入必須核對券商委託、部位與新鮮 DB 行情。2026-11-02 起，登出結果僅作稽核，不再阻擋後續登入。
- 原始 session 稽核位於統一 DB 旁 `logs/trade_events.jsonl`，monitor 會彙整到 `monitor_fetch_events`／`logs/monitor.log`。沒有查詢 `api.usage()`，不代表已查核實際連線用量。

## 必要行情資料

TMFR1 曲線與實際月份合約有不同價格，不能互相當作固定停損／停利的價格。

1. tick fetcher 的 `--codes` 同時指定 `TMFR1` 與實際月份合約，產生兩者最新價與收定候選。
2. kbar fetcher 的 `--codes` 也指定同一組代碼。現在同一個 kbar 程序可為多個合約各自維護回補起點，仍只使用一個 session、不訂閱 tick。
3. 每個代碼啟動一個 monitor，使用同一個 acquisition DB 與 unified DB，分別用 `--code` 指定 TMFR1／月份合約。多個 monitor 不登入券商，各自的健康檔／鎖按商品區分。
4. 先啟動 fetcher，再啟動 monitor 與 trade。Dashboard 可從 trade 的合約快照取得實際月份合約代碼；換月時必須更新 fetcher／monitor 的代碼設定。Dashboard 的「訂閱合約」目前只更新 trade 的本機關注清單，不會自動變更 fetcher 啟動參數。

依 2026-11-02 決策，broker 歷史接上 tick K 尾段、日曆／行情時效通過且目前 tick instance／generation 與健康狀態正常時，monitor 可就緒，不要求最新每根 K 都先經 broker 核對。明確 incomplete 的 tick 分鐘僅列為待修復，不單獨阻擋下單；策略資料不匯入該分鐘，曲線突破仍須使用相鄰完整收定分鐘。未解釋缺棒、串流中斷／過舊或世代不符仍關閉閘門；trade 共用 monitor 健康狀態。broker 修復／核對持續節流執行並優先覆蓋，來源整體驗收與實際時效仍須後續券商模擬驗證。

## 交易判斷

- 自動曲線進場使用 DB 的相鄰已收盤 1 分 K。逐一處理未判斷分鐘，monitor 暫時 `checking` 不重設進場起點。超過收盤後 60 秒的進場訊號略過；新鮮 TMFR1 報價還須位於突破側。停用或修改曲線會取消舊啟用版本，送單前再次核對版本。
- 曲線檢查先向量篩選 `check_from`／`last_checked_minute` 後尚未判斷的分鐘，再逐一處理；完整歷史仍供原曲線幾何計算使用。不能每輪以 pandas `iloc` 逐列掃描全部歷史而拖慢 tick 快照。最新月份合約收盤參考價以索引查詢最後一根已收定分鐘，不載入整段歷史；報價從統一 DB 唯讀取得，trade 不訂閱 tick、不繞過 monitor。
- 目前沒有完整逐筆歷史可驗證「收盤前最後 10 秒的實際合約參考價」，因此未實作舊計畫中的額外價差補單模式；不宣稱已完成該項補單條件。
- 固定停損／停利與固定保本使用月份合約最新已驗證收定 1 分 K，曲線出場使用 TMFR1 的相鄰收定分鐘；獲利回撤保本則使用有效月份合約 tick 計算極值、更新保護價與碰價出場。新成交部位不回用進場前已收定的分鐘；不合成缺少的 K 棒。
- 2026-11-11：突破進場與逐單畫線停利均可選擇已保存的 1m／5m／15m／1h 直線或曲線，沿用線條來源週期的錨點、種類與投影；多單向下、空單向上穿越時出場，仍以相鄰收定 1 分 K 判斷。Dashboard、獨立 trade 與 Mock 共用種類及幾何；直線不以三點 Bezier 計算。既有 API 的 `curve_id`／`arm_curve` 欄位名稱保留，亦接受直線 ID。進場啟用保留唯一 claim 與送單前版本核對（直線版本含 kind），修改或刪除線條須重新啟用。Telegram 行情提醒與進出場成交通知沿用既有設定及去重，固定停損與 1h ATR 預設不變。
- 2026-11-10：曲線停利出場允許跨交易日曆確認的正常休市，將上一時段最後一根與下一時段第一根完整收定 1 分 K 視為相鄰交易分鐘（日盤接夜盤、隔夜、週末與假日皆同）。例如多單上一時段收在曲線上方，08:45 跳空至下方且第一根收在線上或下方，待 08:46 收定並同步、行情與券商核對閘門通過後，依剩餘口數送出市價 IOC 平倉；不保證成交在曲線價。空單反向處理，Mock 共用相同邊界判斷。盤中缺棒、缺少前時段最後一根或本時段第一根、漏掉整個交易時段、日曆無法確認時仍拒絕跨棒；不補造價格。進場仍使用時間相隔 1 分鐘的相鄰收定 K 棒，本次不改動進場條件。
- Dashboard 選取已成交且可編輯的委託後，可在停損／停利調整區設定該筆的「浮盈觸發點數」與「保留獲利點數」，與保本開關、stop／target 一起儲存。兩者接受非負有限數字；未個別設定時沿用 `config/trading.ini` 的 100／5 預設，個別設定持久化於 `managed_orders.breakeven_trigger_points`／`breakeven_offset_points`，不影響其他單。浮盈須超過觸發點數才鎖定保護價，多空皆適用並依合約 tick 對齊。已觸發的保本不因提高觸發點數而解除，也不因調低保留點數而放寬既有 stop；提高保留點數可收緊保護價，可能立即出場時沿用確認流程。仍以收定 1 分 K 判斷，參數更新經唯一 ID 指令、風控版本檢查及單一 trade 背景執行緒執行。
- 2026-11-18：「獲利回撤保本」逐單勾選並儲存後，使用月份合約有效 tick 追蹤每口最高浮盈：多單使用曾出現的最高 tick 價、空單使用最低 tick 價。達到設定門檻（含，預設 **300 點**）後，依最高浮盈所在區間計算保護獲利＝最高浮盈 ×（1－容許回吐比例），不乘上口數；預設比例及設定方式見下節。保護價按 tick 朝保留更多獲利的方向對齊，與固定保本及手動 stop 取較嚴格者，回撤不放寬。tick 到達或越過本功能保護價時，沿用市價 IOC 平倉，不等待一分 K 收盤。原固定保本、較嚴格的固定 stop、固定 target／曲線出場仍依原收定規則。新抬高的 tick 保護價不與較早的收盤價比較，以免在目前價格仍高於保護價時誤出場。
- tick fetcher 在 `market_risk_ticks` 批次保存逐筆有效 tick（排除試撮及無效數值），與每秒最新價原子提交；monitor 依來源 DB identity、商品／模式及持久化游標，將仍在新鮮度範圍的新 tick 依序傳入統一 DB。tick 寫入分為最多 256 筆的短交易，最後才將 `market_risk_tick_heads` 可消費序號上界、該商品最新價及來源游標原子發布；交易端只讀發布上界內的 tick，中途故障留下的暫存列不會被提早採用，重試依 tick ID 去重。trade 不讀 acquisition DB、不訂閱券商行情；每單 `managed_profit_lock_ticks` 原子保存消費游標與碰價證據，避免同批資料先衝高／殺低再回彈而漏掉出場。過期、啟用前、亂序、來源 instance／generation 不符的 tick 不作訊號。保護價及極值重啟保留；舊版單缺啟用時間時由升級後首次檢查起追蹤，不補造過去 tick 極值。
- 保本新增運算不排在原送單前：保留原行情載入、券商核對及曲線進場的順序，接著執行已接受的 Dashboard 指令，再進行保本及保證金查詢。每單每輪最多處理 256 筆 tick，剩餘資料立即喚醒下輪接續，且不會將最新價插到未消費 tick 前。透過接收時間與序號索引跳過過期歷史；讀取及計算不持有寫入鎖，熱路徑不初始化 schema，狀態未變時不新增保本寫入。健康檢查、持久化指令及單一背景執行緒的券商 I/O 約定維持；這是送單流程與工作量限制，實機延遲仍須依 `latency_events` 量測，不能以離線測試宣稱固定毫秒數或零成本。
- 此功能仍要求新鮮行情、訊號與月份合約 monitor 健康及已收定資料就緒、券商核對與交易時段／自動出場閘門；不必等進場後第一根 K 收盤。行情中斷或停止服務期間不保證捕捉極值／回撤，過期 tick 不補發平倉。資料發布預設每秒一次、monitor 每秒輪詢、trade 背景輪詢仍有延遲；跳空、滑價及行情／券商故障可能使實際獲利低於保留值。需協作重啟 tick fetcher、monitor、trade 與 Dashboard 才完整生效，不自動重啟正式交易程序。兩個 DB 的 tick 紀錄目前不自動清理，須監控磁碟容量。
- 啟動門檻由 `config/trading.ini` 的 `profit_lock_trigger_points` 控制（使用 `--settings` 時讀指定檔案），預設 `300`；各區間使用 `profit_lock_tiers` 設定。新版程式部署／重啟後，日後只改這些設定不必重啟服務；每批 tick 使用同一份完整設定，不在逐筆計算時讀檔。提高門檻不解除已觸發的保護、放寬比例不降低既有 stop；降低門檻或收緊比例時沿用啟用後已追蹤的最高浮盈，於後續有效 tick 檢查套用，必要時立即觸發平倉。Dashboard 從 trade 快照顯示實際門檻、適用區間、回吐比例與保護價，不自行決定出場。
- 新進場單由交易引擎明確保存 `managed_orders.profit_lock_enabled=1`，包括沿用舊 DB schema 預設為 0 的資料庫；既有單不自動啟用。`profit_lock_peak_points`／`profit_lock_price`／`profit_lock_triggered_at` 保存最高浮盈、保護價及首次觸發時間，重啟後沿用。設定仍經唯一 ID 指令及 `risk_revision` 檢查，舊呼叫省略新開關時保留原設定。已觸發後須先關閉此保本並儲存，再另行放寬 stop；關閉會清除本條件的追蹤狀態但保留既有 stop，重新啟用後重新追蹤。外部 App 完整平倉自動結案時一併停用。
- 缺少合約收盤資料、報價過期、monitor 未就緒或券商部位／委託不一致時暫停相應動作。手動送單在指令核對與行情閘門通過後執行，無需另等下一根訊號；保存曲線本身不等於啟用交易。
- 月份合約收定 K 的時效統一使用 `config/market_health.ini` 的 `bar_lag_seconds`（目前 180 秒），trade 不另設 60 秒限制；未收定 K 不使用。曲線進場訊號「收盤後超過 60 秒不追單」的規則維持不變。
- 2026-11-18 手動送單改用月份合約有效即時 tick，不等待歷史缺棒回補，也不要求訊號／月份合約的收定 K 就緒。trade 驗證 monitor 的模式、DB、心跳與完成同步時間，以及原 tick fetcher 健康和 quote 的 instance／generation；行情與接收時間須在 `tick_stale_seconds`（目前 10 秒）內，計算風控後送單前再查一次。保留交易時段、券商核對、未知結果、確認與持久化唯一 ID。預設停損停利仍須有既有 1h ATR，不補造缺失指標。Dashboard 以 `manual_order_ready` 逐合約控制手動按鈕；歷史未就緒時提示自動出場保護受影響。曲線自動進場、固定出場與各種保本的資料條件維持原規則。修改後須重啟 trade／Dashboard 並重新整理頁面。
- 進場／出場沿用送單前持久化 claim；`submitting`／`unknown` 不在重啟或重連後自動重送。

### 獲利回撤保本設定

`config/trading.ini` 中的點數皆為每口相對進場均價的浮盈，不是商品的絕對價格。預設設定：

```ini
; 設定範例；實際值以對應的 config/*.ini 為準。

[settings]
profit_lock_trigger_points = 300

[profit_lock_tiers.0]
from_points = 0
giveback_ratio = 0.5

[profit_lock_tiers.1]
from_points = 500
giveback_ratio = 0.4

[profit_lock_tiers.2]
from_points = 600
giveback_ratio = 0.3333333333333333

[profit_lock_tiers.3]
from_points = 800
giveback_ratio = 0.25

[profit_lock_tiers.4]
from_points = 1000
giveback_ratio = 0.2

[profit_lock_tiers.5]
from_points = 1500
giveback_ratio = 0.13333333333333333
```

- `profit_lock_trigger_points`：開始保護的最低浮盈，預設 300 點，包含等於門檻。門檻前仍追蹤有效 tick 極值，但本功能尚不設保護價。
- `from_points`：此段最高浮盈下限，包含下限；上限為下一段下限且不包含上限。第一段必須是 0，定義基礎比例，實際保護仍須達到啟動門檻。最後一段沒有上限，可自行加入後續區間。
- `giveback_ratio`：容許從最高浮盈回吐的比例，`0.4` 即 40%，保留 60%；不是保留比例。區間下限必須嚴格遞增，回吐比例必須不遞增且介於 0–1。所有值須為非負有限數字，不接受字串或布林值。

| 最高浮盈區間 | 容許回吐比例 | 範例最高浮盈 | 未計成本的保護獲利 |
|---|---|---|---|
| 300–未滿 500 點 | 50% | 300／400 點 | 150／200 點 |
| 500–未滿 600 點 | 40% | 500 點 | 300 點 |
| 600–未滿 800 點 | 1/3（約 33.3%） | 600 點 | 400 點 |
| 800–未滿 1,000 點 | 25% | 800 點 | 600 點 |
| 1,000–未滿 1,500 點 | 20% | 1,000 點 | 800 點 |
| 1,500 點以上 | 2/15（約 13.3%） | 1,500 點 | 1,300 點 |

採用區間固定比例，不在節點間插值。例如最高浮盈 700 點使用 1/3 回吐比例，保護約 466.67 點；合約 tick 為 1 點時，朝保留更多獲利的方向對齊為 467 點。33.3%／13.3% 是顯示近似值，設定檔保留完整精度，避免表格節點多偏移一個 tick。跨入新區間時保護價可能跳升。

設定以整份保本規則驗證及採用。缺少欄位使用內建預設；格式錯誤、區間順序／比例無效或讀檔失敗時，保留本程序上一份完整有效設定，首次沒有有效設定則使用上述預設。`profit_lock_config_error` 在狀態與各單快照顯示安全錯誤分類，Dashboard 顯示設定異常提示；不部分採用損壞設定，也不解除既有保護。設定錯誤修復後，後續讀取會清除錯誤。舊版只設定門檻而未提供區間時，採用新版預設區間比例。

升級此分段版本須正常重啟 trade 及 Dashboard，才能載入新的計算與顯示程式；本次未自動重啟正式服務。既有 tick fetcher／monitor 的資料協定不變。

## 指令與快照 API

2026-11-07：Dashboard 手動下單切換價格類別時，限價（LMT）自動選 ROD，市價（MKT）／範圍市價（MKP）自動選 IOC，後兩者停用 ROD 選項。仍可手動選合法 IOC／FOK；確認摘要與送出條件一致。Dashboard／trade API 與核心送單驗證會拒絕市價／範圍市價＋ROD，不在背景靜默修改指令條件，也不自動重送拒單。

### Telegram 進場與平倉成交通知

trade 在券商確認進場或出場成交口數增加、且交易狀態成功保存後，使用背景執行緒發送 Telegram。支援手動／曲線進場與停損、停利、保本、曲線出場等本服務管理的委託；委託送出、拒絕或取消但未成交不通知為開倉／平倉。部分成交分次通知累計口數，部分平倉顯示剩餘部位，全部平倉才顯示部位已清空。

沿用 `.env` 的 `TELEGRAM_BOT_TOKEN`／`TELEGRAM_CHAT_ID`、`config/alerts.ini` 的 `telegram_enabled` 總開關，以及 trade 的 `--no-telegram`。Mock 仍不發送。訊息包含商品、方向、環境、台北時間、券商成交均價與口數；出場另含原因、剩餘口數及每口未扣費價差。實際平倉均價保存於 `managed_orders.avg_exit_price`，未收到成交價格時明示待回報，不以觸發價或最新 tick 代替。未經本服務追蹤的外部委託／其他電腦操作不保證通知。

`telegram_alerts` 以 managed order、進場／出場階段、累計成交量持久化去重，事件分別為 `entry_fill`／`exit_fill`，重新啟動或重複回報不重發。通知暫停期間的成交不在恢復開關後補發。傳送與紀錄故障不阻斷下單或出場監控；傳送結果保存在 `ok` 欄位，沿用有限次網路重試，不保證 Telegram 一定送達。

### HTTP endpoints

查詢快照及原指令結果使用 SQLite `mode=ro` 連線，不初始化 schema、不改 journal 設定、不建立缺少的 DB。schema 初始化／遷移由服務啟動處理，避免高頻讀取端點參與 schema 操作。

| API | 用途 |
|---|---|
| `GET /api/snapshot` | 背景保存的 status、contracts、margin、orders；不查券商 |
| `POST /api/commands` | 接受具唯一 `id` 的指令，回傳 202 與持久化狀態 |
| `GET /api/commands/{id}` | 查詢原指令結果，不重新執行 |
| Dashboard `GET /api/trading/commands/{id}` | 代理查詢同一個指令 |

POST 格式為 `{id, name, target, payload}`。支援 `place_order`、`arm_curve`、`cancel_curve`、`subscribe`、`cancel_entry`、`update_levels`、`update_risk`、`update_curve`、`select_curve`。操作既有委託時 `target` 是 managed order ID；其他操作為 null。payload 與既有 Dashboard 欄位一致，經共用模型驗證。

`trade_commands` 保存 `accepted → processing → succeeded / failed / unknown`。同 ID／同內容回傳原結果；同 ID／不同內容回傳 409。程序中斷遺留的 `processing` 改為 `unknown`，禁止自動重送；未處理的 `accepted` 可由新程序接續。結果不明的交易需人工核對券商及本機 claim，不能直接刪除紀錄解除保護。

Dashboard 使用 `Idempotency-Key` 轉交指令 ID；瀏覽器在 sessionStorage 保留尚未確認的請求，逾時後重試沿用同 ID。存在未確認請求時阻止其他新操作，並提供指令 ID 供查詢。關閉 Dashboard 不會停止 trade 或取消已啟用的條件。

Dashboard → trade 的單次 HTTP 逾時預設 8 秒（`TradeClient.request_timeout`），與等待指令完成的時間分開。傳輸逾時顯示「回應逾時」，不等同服務停止或指令失敗。送出指令的回覆遺失、或輪詢暫時失敗時，只 GET 查詢原指令 ID，不自動重新 POST。瀏覽器定期查詢 sessionStorage 的未確認指令；成功／失敗結果確認後清除該筆 pending，並更新曲線啟用提示。`accepted`／`processing`／`unknown` 或查詢中斷仍保留原 ID。僅使用者明確重試同一操作、且查詢確認原 ID 無紀錄（404）時，才可沿用原 ID 再送；不另建 ID 猜測重送。

## 券商部位對帳與 Auto 平倉歸帳（2026-11-12）

2026-11-18 更新：本機管理口數以券商確認的部位與明細為準，自動同步外部部分／完整平倉。此決策取代本節舊版「外部部分平倉一律人工核對」與「App 新倉不自動接管」限制；SDK `Auto → Cover` 的舊歸帳限制仍保留。

- 外部部分平倉須能依帳戶、月份合約、方向、交易日、委託書號及逐價成交口數對應原單。以已實現明細累計更新 `external_exit_quantity`／`exit_filled_quantity`；例如原成交 2 口、App 平 1 口後，只管理剩餘 1 口。保留該單停損／停利、曲線、固定保本及 tick 保本設定與追蹤狀態；後續真正出場前再查券商，僅送剩餘口數。再次 App 平倉與重啟均按累計證據去重。
- 全平才結案並停用保護。外部部分平倉的 `exit_status` 保持可供剩餘部位出場；原進場成交帳與 SDK 身分不改寫。SDK 後續出場與外部成交分開保存，再合計管理單累計出場；Telegram 僅通知本服務真正追蹤到的 SDK 成交口數與均價，不重播 App 歷史成交。
- 券商多出的可辨識完整新批次自動接管，包含與現有同商品同方向並存的新批次。核對前後兩次整戶口數及進場明細，按委託書號扣除既有管理單；僅處理 trade 已設定的月份合約。新單初始停用自動出場／保本，儲存風控後才啟用；既有單風控不受影響。接管前已有部分平倉且缺完整原始成交帳的新批次仍待核對。
- `position_sync_events` 逐次保存修正前後、券商證據與台北時間；`external_close_reconciliations` 保留每單最新累計平倉證據，`external_exit_costs` 保存各外部出場的實際進場成本。日期型成交仍標示「僅交易日」，不補造盤中時間、平倉價或 SDK ID。DB 寫入失敗整筆回滾。
- 資料不完整、明細無法唯一對應、未知指令／委託、尚未結束的委託或查詢期間部位變動時仍保留送單閘門；不以總口數猜測應分配給哪一筆單。沿用原 trade session、單一券商背景執行緒與核對節流，不新增登入。
- 每次節流的部位核對也比對未平倉明細的進場批次。即使總口數仍相同，例如原空單 2 口中 App 平 1 口、再新開 1 口，也會先按原委託書號記錄平掉的 1 口並保留原單剩餘 1 口，再將新批次另列 1 口。原單風控保持，新批次待儲存風控；不將新成交成本冒充原進場成本。已知批次缺少明細或價格／口數無法還原原完整成交指紋時仍等待核對；外部平倉套用前也再次核對批次，避免總量不變的換倉穿過確認閘門。

- trade 每次節流的券商委託同步後，同時核對期貨未平倉；成交／委託狀態改變時也重新核對。新增進場與真正送出自動平倉前會強制更新委託與部位，核對先於曲線策略判斷。查詢沿用 trade 原 session，HTTP 讀取仍只讀快照。
- 委託同步成功不代表部位一致。失配、查詢失敗、未知送單結果或無法配對的反向平倉都維持交易閘門關閉，直到完整核對成功；不因多空淨額為零而直接刪除本機部位。
- 保留 `Auto` 下單；以券商確認的 `broker_octype` 區分新倉與平倉。反向單確認為 `Cover` 時不通知為新開倉，也不當作另一筆部位進行出場監控。只有單一原部位、完整成交、數量完全相符、進出成交順序可驗證、無未明出場，且修復後整個帳戶部位一致時，才自動歸帳。部分平倉、多個候選與額外差異保留人工核對，不猜測 FIFO 或補造成交。
- 歸帳以原子交易保存至 `order_reconciliations`，保留 source／target 修復前內容及被取代的拒絕平倉委託。原部位使用券商實際 Cover 成交價與成交時間結案，反向紀錄顯示「買進／賣出平倉 · 已歸入原部位」，不虛構它自身的出場成交。損益只計原部位的實際出場。
- 重新登入的歷史委託可能只有成交口數，沒有逐筆明細。已保存且數量一致的成交帳保留；成交均價不回退至限價／修改價。Cover 明細另以 `pnl_fills.phase='cover'` 保存，供重啟後核對；資料不足仍關閉閘門。
- 快照提供 `last_position_sync_at` 與 `broker_positions`。背景失敗或快照自身過期時，讀取端會關閉可交易／保護狀態，不能只憑新 heartbeat 判定舊快照有效。
- trade 的曲線顯示及收定 K 判斷依 `market_data_versions` 共用完整分鐘歷史與來源週期彙整；新增、修正、刪除 K 棒均使快取失效，曲線控制點修改仍即時重算。收定截止隨時間前進，不採用未收定分鐘，也不裁切線條來源歷史。每次背景快照只建立一次訂單清單，完成歷史／曲線顯示計算後再從統一 DB 更新最新價，狀態與 Dashboard 行情欄位使用同一次讀取結果；讀取 API 仍只讀持久化快照。
- 部位失配提示列出各商品／方向的券商與本機口數。券商口數較多時顯示「含本機未管理部位，請人工核對」；只有本機口數較多時才顯示「等待外部平倉明細核對」。券商 App 新開倉不會自動接管或沿用已結案訂單的風控。
- Dashboard「接管券商部位」透過持久化 `adopt_external` 指令交給 trade 背景執行緒；沿用原 session 查詢未平倉及明細，以帳戶／商品／方向／交易日／委託書號分組，完整保存逐價口數及 `external_position_adoptions` 證據。接管前後重查整戶口數及進場明細；不新增進場、不平倉、不發歷史進場通知。初版僅接管該商品／方向尚無本機持倉、整戶差異可一次完整解釋、且無部分平倉的完整批次；既有未知指令／未結束委託、同方向混合持倉、資料不足或接管中變更時拒絕。
- 接管單標記 `order_origin=external_position`，本機來源 ID 使用明示的 `external-position:` 前綴，未取得的 SDK ID、委託型別及盤中成交時間不補造；成交帳保留券商交易日。接管單先停用自動出場／保本，Dashboard 顯示「待設定出場」；逐單儲存停損／停利後才啟用該單自動出場，保本依該次儲存設定。沿用收定 1 分 K、月份合約／訊號商品健康檢查與既有持久化出場 claim。舊已結案單及原風控保持歷史紀錄，重啟及重送不重複接管。
- 接管時以共用 DB 的當時 1h ATR 保存預設停損／停利（多單均價 −0.5 ATR 停損、+2 ATR 停利；空單 +0.5 ATR 停損、−2 ATR 停利，依 tick 對齊），證據註明為接管時 ATR，不冒充原進場時 ATR。ATR 不可用時仍可接管，但預設價保持空白。舊接管單缺 ATR 時，Dashboard 僅用目前 1h ATR 補入尚未設定的草稿欄位；已儲存價格不自動覆蓋，仍須儲存才啟用。選擇曲線只取代停利，預設停損保留。
- 2026-11-13：券商 App／外部完整平倉可自動結案。部位出現差異時，trade 沿用原 session 查詢已實現損益及明細（最多每 `order_sync_seconds` 秒一次，至少間隔 5 秒），以帳戶、商品、方向、交易日及已保存的進場委託書號對應 `entry_seqno`，再比對完整逐筆進場價與口數。SDK 1.7.7 的損益明細 `entry_seqno` 實際回傳 `order.ordno`（如 `v00rI`），與平台 `order.seqno` 不同，兩者分欄保存。舊單缺少委託書號時，僅接受在本機全部同模式歷史與券商序號分組中皆唯一的完整逐價成交指紋；不以均價或多空淨額推定。部分平倉、明細不足、多個候選、未知／未結束出場及帳戶仍有其他差異均保留交易閘門。
- 自動結案前再次查詢券商部位，並在單一 SQLite 交易內更新原單、風控版本、損益及 `external_close_reconciliations`（完整證據與修復前內容），停用該單自動出場／保本。`broker_order_identities` 保存雜湊帳戶識別與進場序號；不另登入、不下單／撤單，也不重播歷史外部成交通知。Dashboard 顯示「券商 App／外部平倉 · 已自動結案」。
- 損益明細的 `dseq`／`entry_seqno` 不冒充 SDK 委託 ID。券商只有交易日的資料在成交帳以日期字串及 `realized:` 來源識別保存，損益日曆顯示「僅交易日」，不補造盤中時間；外部平倉均價使用 `cover_price`，保留原停損／停利數值作歷史稽核。重啟不重複歸帳。
- 夜盤交易日超過當日（含週末）時，分開查詢截至當日的歷史與截至夜盤交易日的範圍；後者回空不清除前者。每段先取得該段明細再進行下一段查詢（`detail_id` 是該次查詢的索引），重疊結果按完整明細的最大重複次數合併，保留真實同價成交且不重複累計。`external_close_checked` 事件保存查詢範圍及正規化明細供 monitor 稽核。
- 服務停止時可執行 `conda run -n tss python tools/reconcile_positions.py` 預覽。工具取得 startup／trade 所有權鎖及交易健康鎖，備份整個 DB，在副本執行核對；加 `--apply` 才寫回經比對未變動的本機交易／損益紀錄。它只唯讀登入券商，不啟用 CA、不送單／撤單、不啟動服務，並保存登入／登出事件。若需沿用先前直接查核保存的逐筆成交，可指定 `--evidence <broker_query.json>`；帳戶／模式必須一致，後續摘要必須與舊成交的委託 ID、買賣、倉別、商品、狀態及累計口數相符，且不覆蓋新回傳的明細。

## 離線驗證

```text
conda run -n tss pytest -q src/test_independent_trade.py src/test_market_fetchers.py src/test_trading_recovery.py src/test_trading.py src/test_curve_entry.py src/test_dashboard.py
```

測試使用暫存 DB、注入時鐘與 MockBroker，封鎖真實券商及網路。Windows 原生行為、正式 CA、跨 session 互動及實際券商行情／委託核對仍待驗收。

### 本次驗證結果

- 2026-11-10 跨時段曲線停利修正：Windows／conda `tss` 的專項離線測試 **39 項通過**，涵蓋四種曲線週期、多空兩口、日夜盤銜接／隔夜／週末、未收定不出場、剩餘口數與不重複送單，以及盤中與時段邊界缺棒阻擋。擴大執行 market health、獨立 trade、trading、recovery、curve entry、三模式 parity 共 **304 通過、27 失敗**，並非全套通過。失敗為斷線指令處理／快照時效與錯誤顯示 3 項，以及 parity 對進出場兩次 Telegram 通知仍預期一次的 24 項；從未修改的 HEAD 副本重跑前 3 項及模擬／正式通知各 1 個代表案例，5 項均重現相同失敗。這些既有問題未納入本次修正；沒有登入真實券商、送實單或重啟既有服務。
- conda `tss`：獨立 trade、fetcher、Dashboard、曲線進場、委託、重連、monitor、watchdog、風控設定、DB、行情健康與 Mock routes 的相關測試 **286 項通過**（16.87 秒）。這是相關測試組合，未宣稱全套通過。
- 新 trade 整合測試涵蓋只讀查詢不登入／不查券商、同 ID 去重及內容衝突、送單已接受但回應遺失不重送、processing 重啟轉 unknown、排程外不登入、登出不平倉、登入跨登出時間先釋放 session、登出失敗仍可在下次排程登入、tick 越線不提前出場、曲線版本變更、monitor checking 不重設起點，以及實際報價與收定判斷價格分離。
- JavaScript 語法、Python 語法與 diff 空白檢查通過；另以離線瀏覽器環境替身驗證「回應遺失 → 頁面重載 → 同指令 ID 重試」，不產生新指令 ID。
- 未登入券商、未送單、未部署；實際券商多 session、CA、回報／部位跨 session 核對、資料時效與 Windows 原生行為仍待驗收。
# 2026-11-20：委託與結案管理頁

新增 Dashboard `/orders`，整合完整本機歷史、已保存與當前可取得的券商委託、曲線條件及交易指令。核對、預覽及套用使用持久化唯一指令 ID，由原 trade 背景執行緒執行；Dashboard 不增加券商登入。原始未知結果與 claim 保留，後續核對另存 resolution，不能重送原單。

可撤銷已確認的掛單餘量、同步券商證據、配對原進出場委託，以及在沒有送單 claim／SDK 證據或矛盾紀錄時，經人工確認結束舊曲線／指令。預覽綁定帳戶、session 與資料版本，套用前再核對。取消尚未送單的條件可在排程外執行。詳見 [委託與結案管理](order_reconciliation.md)。

目前為離線驗證的實作；尚未更新正式服務，原生瀏覽器版面、macOS 與券商現場驗收待完成。


## 2026-11-24：底單、策略承接與逐單手動平倉

### 底單規則與設定

下單可選「波段單」或「底單」，預設波段單，原有管理單不會批次變更。手動與曲線進場都會保存分類；曲線進場時機仍是相鄰完整收定 1 分 K 突破。

底單停損來源是所選實際月份合約的完整已收定 1h SuperTrend（ATR 10、倍率 3），不是 TMFR1 價格。建立底單須有有效且方向一致的指標與月份 tick；之後每小時多單只上移、空單只下移。歷史缺棒或暖機不足會顯示更新暫停，既有停損與有效 tick 回撤保護不會因歷史缺棒停用。採用 monitor 小時衍生資料時，核對來源版本、筆數及完整涵蓋範圍；不符則由分鐘資料重建，計算以完整小時內容快取。

底單沒有固定停利，原固定點數保本預設停用。於 `config/trading.ini` 加入：

```ini
; 設定範例；實際值以對應的 config/*.ini 為準。

[settings]

[core_position]
profit_lock_trigger_points = 1000
profit_lock_giveback_ratio = 0.5
```

門檻為每口最高浮盈，含下限。最高浮盈 1000 點時保護 500 點；1600 點時保護 800 點。`giveback_ratio` 是容許回吐比例，保護獲利為最高浮盈 ×（1－比例），多空價格依合約跳動單位朝較嚴格方向對齊。觸發後仍需有效 tick 碰到保護價才送平倉，不是在 1000 點直接停利。

門檻須有限且非負，比例須在 0–1；只接受上述兩個底單設定欄位。設定動態重讀，同批 tick 使用同一完整設定；讀取或驗證失敗保留上一份有效值，首次使用 1000／0.5，UI 顯示設定錯誤。提高門檻不解除保護，放寬比例或指標修正不降低已有停損。波段單仍使用原本頂層設定及各單開關。

既有已確認部位可按「設為底單」，核對來源時間、新舊停損、保護規則後確認；預覽過期會要求重新核對。新極值從切換後有效 tick 開始，已生效保護價保留。底單可逐單手動收緊停損；不可藉由儲存放寬已保存保護，或填入固定／畫線 target。

### 策略角色與券商批次分帳

底單與參與同組分配的波段單使用穩定策略 ID。`core_positions` 是策略紀錄（歷史表名；同時保存同組波段），`core_allocations` 對應真實券商管理批次與承接口數。首次手動平倉也會為同組部位保存策略紀錄，避免券商沖銷另一批次時把其他波段的成本與風控套錯。

策略成本、最高浮盈、停損與各單開關獨立保存；券商進場帳、委託書號及實際剩餘口數仍以原管理紀錄與券商明細為準。可確認的系統平倉造成批次錯位時，減少目標策略口數，原子更新其他策略對剩餘批次的承接，保持原策略成本與風控。多筆底單先保留有效承接，不足時按策略建立時間／ID 及批次進場時間／ID 決定分配。

App 外部減倉不自動借其他批次維持底單；依已確認的原承接減少對應策略口數。來源不明、同時發生無法拆分的外部操作、未知 claim 或口數不一致時，顯示待核對並暫停送單，不以猜測完成換掛。

策略價格差不是券商實際已實現損益。交易圖表管理單顯示策略成本及券商承接成本；委託核對頁保留原券商批次帳。`position_events` 保存角色、模式、instance、generation 及 Asia/Taipei 時間；`position_exit_attempts`、`position_exit_fills` 保存每次平倉及真實券商逐筆成交證據。未知狀態不可直接刪除 claim 後重送。

### 逐單平倉

每筆有剩餘部位的波段單、底單均有「平倉」。確認視窗列出環境、月份、分類、方向及口數；只平選取策略全部剩餘口數，不提供整戶全部平倉。底單尚未成交時仍可取消原進場委託。

- 明確手動平倉不依賴自動出場開關、ATR 或歷史就緒；仍檢查排程、券商核對、月份有效 tick、monitor 即時同步、模式／instance／generation 與持久化 claim。
- 先持久化唯一平倉意圖，再由原 trade 單一背景執行緒送市價 MKT／IOC、Cover。部分成交進場仍可能增加部位時，先撤銷餘量，等待確認後把晚到成交一併納入平倉口數。
- 每次手動操作只送一筆 IOC。已接受／已送單不代表已平倉；未全成時顯示餘量，前筆已確認終態且對帳一致後才能再次操作。原自動保護保持有效，其規則另行觸發時仍可能出場。
- 重複點擊、不同 ID 及自動保護共用同方向預留檢查；逾時查詢原指令，結果未知不自動重送。關閉 Dashboard 不取消持久化的待確認撤餘量／平倉流程。
- 成交通知沿用背景傳送與持久化去重，出場均價使用券商回報；策略參考價差明示與券商已實現損益不同，不用觸發價冒充成交價。

介面：新單／曲線進場可帶 `position_role: swing|core`；省略維持原行為。`POST /api/trading/positions/{position_id}/close` 帶 `position_revision`、`confirmed`，`PUT /api/trading/positions/{position_id}/core` 另可帶 `expected_stop_price`、`supertrend_source_time` 核對預覽。兩者均要求 `Idempotency-Key`，正式／模擬透過 TradeClient 對應持久化 `close_position`／`set_position_role` 指令；離線 Mock 亦保存唯一 ID，暫停回放時可完成平倉同步。

### 離線驗證與上線界線

`tools/preview_core_positions.py` 使用暫存 DB、暫停的假券商及合成行情，禁止建構真實 SDK，供本機 UI 驗收；不讀正式 runtime 憑證。可用 conda tss 執行，預設 loopback 8787，預覽專用 `POST /__preview_shutdown` 可優雅關閉。

新增測試涵蓋多空保護、完整 tick 的中途回撤、256 筆分批、既有單切換、原子回滾、實際批次錯位後策略保留、App 減倉、晚到成交、部分 IOC 及唯一指令。瀏覽器自動化不可用時，HTTP／JavaScript 驗證不視為視覺驗收；完整長回放、macOS 原生及券商模擬／正式沖銷一致性須另行驗收。實作不會自動重啟正式服務或修改正式持倉。

版本回退：尚有策略部位、承接或待確認平倉時，不可直接以舊版 trade 接管同一 DB；舊版無法辨識上述策略及預留紀錄。須先以新版完成券商與策略核對、處理部位及未決指令，保存 DB 備份後再規劃回退。
