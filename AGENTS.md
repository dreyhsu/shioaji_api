use conda env tss

## 2026-11-24 底單與逐單手動平倉

- 新單可明確選擇 `position_role=core`（底單／底倉）或 `swing`（波段，預設）；舊單不批次改動。底單規則取代該單原 ATR 固定出場預設，不改其他波段單。
- 底單以實際月份合約的完整已收定 1h SuperTrend（10、3）初始化停損，每小時只收緊；碰價仍使用有效月份 tick，不等待下一根 K 收盤。歷史缺棒只暫停指標更新，已保存停損與 tick 回撤保護繼續運作。
- 底單無固定停利，預設停用固定點數保本；`config/trading.json` 的 `core_position.profit_lock_trigger_points` 預設 1000（含），`profit_lock_giveback_ratio` 預設 0.5，表示保護最高浮盈的 50%。設定動態重讀、每批一致、錯誤沿用上一份有效值；已生效保護不放寬。
- 既有單逐單確認切換，保留已生效保護；新極值從切換後有效 tick 起算，不回算以前的高低點。
- 策略部位與券商批次分帳。參與底單分配的同組波段單，以及手動平倉的同組部位，保存穩定策略 ID、成本及各單風控。可確認的系統平倉造成批次錯位時延續剩餘策略角色；App 外部減倉依原承接批次減少，不自動借其他部位補回底單。未知、歧義與對帳不一致仍關閉送單閘門。
- 各單「平倉」經確認後只送一次市價 IOC，先取消尚可增加部位的進場餘量，再核對實際剩餘口數。未全成不因手動操作自動續單，待確認終態後可再按；原有自動保護保持有效。
- 手動平倉獨立於自動出場開關與歷史／ATR 就緒狀態，但仍要求時段、有效月份 tick、即時來源／世代、券商核對與持久化 claim。Dashboard 只代理 trade 指令，不新增券商 session。
- 實作與離線驗證不代表 Windows／macOS 原生及券商實際沖銷已驗收；不可自動套用到正式持倉或宣稱已完成實盤驗證。完整操作見 `doc/independent_trade.md` 的底單與手動平倉章節。

專案需同時支援 macOS 與 Windows。
正式區部署於 Windows laptop。

## Shioaji session 限制與用量

- 同一個 `person_id` 最多同時使用 **5 個連線**；每次 `api.login()` 建立一個連線。不同 API Key、程序或電腦的登入仍須按同一身分合計，不能將上限視為每個服務各有 5 個。
- 目標架構配置為 **3 / 5 個 session**：`tick_fetcher.py` 1 個、`kbar_fetcher.py` 1 個、獨立 `trade.py` 1 個；完成拆分後的 `monitor.py`、`dashboard.py` 不登入券商。
- 目前行情分工、monitor 資料統整、獨立 trade 與 Dashboard 交易代理已實作（離線驗證）；券商及 Windows 原生驗收尚未完成。因此 **3 / 5 是架構配置，不是已查核的即時使用量**。新版 Dashboard 正式／模擬模式不再登入；若另有舊版 Dashboard／monitor、既有程序或其他電腦登入，也須一併計入。
- 實際目前用量以已登入 API 的 `api.usage().connections` 查詢；未查詢時不得宣稱實際已使用幾個。檢查用量不要額外登入，避免查詢本身占用新 session。
- 啟動、重連及切換版本前須計入舊程序尚未釋放的連線；使用完畢呼叫 `api.logout()`，避免超過上限。
- 官方來源：[Shioaji 使用限制](https://sinotrade.github.io/zh/tutor/limit/)（2026-10-31 核對）。

## Script 分工與資料流（2026-11-01 決策）

本節取代 `plan/2026-10-31-independent-market-services.md` 中舊的「Kbar 服務自行訂閱 tick」與「trade 直接消費 tick 做進場」分工；不改動該計畫其他尚未完成事項。

| Script | 職責 | 券商 session |
|---|---|---|
| `src/kbar_fetcher.py` | 歷史 1 分 K 啟動回補、缺口修復、收盤核對；不訂閱即時 tick | 自有 1 個 |
| `src/tick_fetcher.py` | 即時 tick 訂閱、保存獲利回撤保本所需的逐筆 tick、每秒最新價、以完整 tick 彙整已收盤 1 分 K 候選；不查歷史 API | 自有 1 個 |
| `src/monitor.py` | 統一讀取兩 fetcher 的資料、同步共用 DB、更新指標與健康狀態、彙整稽核日誌；不登入、不抓券商資料 | 無 |
| `src/trade.py` | 由本機 API 接收 Dashboard 持久化交易指令，以共用 DB 的指標、curve、已收盤 1 分 K 及有效 tick，依各類交易規則判斷、執行及追蹤委託 | 自有 1 個 |
| `src/dashboard.py` | 圖表、曲線設定、交易需求輸入與狀態顯示；交易請求交給 trade 執行 | 無 |

資料流：`kbar_fetcher + tick_fetcher → acquisition DB → monitor → unified DB → dashboard / trade`。Dashboard 委託控制流：`dashboard → trade → 券商`。monitor 不承接下單責任，trade 不自行另抓一套策略行情。

- **2026-11-18 更新：曲線突破進場維持收定 1 分 K；所有停損停利、固定保本與獲利回撤保本使用有效 tick，歷史缺棒不阻擋出場保護。** 畫線停利也包含在此更新中，依訊號商品 tick 與線條來源週期幾何碰線／越線出場；不能改成 tick 碰線即進場。
- Dashboard 保存曲線於共用 DB `trendlines`（控制點、商品、週期、啟用狀態）；進場啟用狀態與委託執行狀態由 trade 維護。畫線／保存本身不等於啟用進場。
- Dashboard 支援 1m／5m／15m／1h 圖畫直線或曲線並保存來源週期；各週期線條皆可用於突破進場與逐單選擇的畫線停利。進場使用相鄰完整收定 1 分 K，畫線停利使用有效 tick，幾何沿用線條來源週期。Telegram 接近／突破與進出場成交通知沿用既有設定及去重；保存線條不等於啟用進場。預設固定風控的 ATR 仍使用 1h。
- Dashboard 必須將 order／啟用／取消需求送給獨立 trade API，不在 Dashboard 程序內下單。指令須有持久化唯一 ID；逾時查狀態，不盲目重送。正式／模擬模式使用 `TradeClient`，不得回退為 Dashboard 內嵌券商連線；僅設定檔選擇的 Mock／注入測試保留原來離線交易引擎。
- fetcher 預設寫 `data/market_fetchers.db` 的 `market_*` 資料表；monitor 透過 `--fetcher-db` 唯讀取得來源，透過 `--db` 寫統一資料庫（預設 `data/tmf.db`）。Dashboard／未來 trade 使用同一個統一 DB；不要直接跳過 monitor 讀 acquisition DB 作策略判斷。
- monitor 僅匯入已收盤完整 K 棒，歷史 broker 資料優先於 tick 候選；晚到 tick／中斷造成失效的候選須撤回。來源與 simulation／production 綁定於統一 DB，同一 DB 不可切換來源或模式混用；最新價保留原始行情與接收時間。
- 依 2026-11-02 決策，broker 歷史 K 已接上 tick 彙整區間，且日曆、行情時效、目前 tick instance／generation 與健康檢查通過時，monitor 即可就緒；不要求每根 tick K 先經 broker 核對。明確標記為 incomplete 的 tick 分鐘（含啟動／中斷分鐘、晚到 tick 失效）僅列為 `pending_repair`，不單獨停用下單或讓 UI 宣稱行情過舊；不匯入策略 K、不補造價格，後續由 broker 回補。未解釋缺棒、串流中斷／過舊或世代不符仍關閉閘門；曲線突破仍須使用相鄰完整收定分鐘，不能跨缺棒判斷。broker 核對優先覆蓋。`unverified_stream_minutes` 保留待核對數量，`staged_only` 僅表示仍不可採用的候選。Windows 原生與券商一致性驗證仍待完成。
- monitor 不使用券商五檔訂閱或 snapshot fallback；五檔搬至 fetcher 的串接尚待開發，不能為了五檔在 monitor 新增登入。

## Monitor 必備稽核紀錄

- 全部事件時間為 **Asia/Taipei**，須記錄來源角色、模式、instance、generation，區分發起時間與成功／失敗完成時間。
- session：`login_started`／`login_succeeded`／`login_failed`，`logout_started`／`logout_succeeded`／`logout_failed`；不能把開始登出當作已登出。程序被強制終止時，不得補造成功登出時間。
- 回補：`backfill_started`／`backfill_completed`／`backfill_failed`，保留查詢 `from_timestamp`、`to_timestamp`（日期查詢上界為排他）、已收盤篩選截止，以及實際寫入資料的起訖與筆數；空資料不視為缺口已補齊。
- 即時資料失敗：記錄發生時間與可辨識原因，如 `session_down`、`queue_overflow`、`stale_or_missing_tick`、錯誤分類／例外型別；恢復時另記 `realtime_fetch_recovered`。沒有新成交只代表行情過舊，不單靠安靜重登。
- fetcher 在 acquisition DB 旁 `logs/tick_events.jsonl`、`logs/kbar_events.jsonl` 保存原始事件；monitor 可於稍後啟動並補讀，依事件 ID 去重、持久化讀取位置。彙整輸出為統一 DB 旁 `logs/monitor.log` 及 `monitor_fetch_events` 資料表（後者是可查詢的稽核紀錄）。原始事件檔目前不自動輪替；不可直接刪除尚未彙整的事件。
- 登出失敗保留 `logout_unconfirmed` 作稽核紀錄；依 2026-11-02 決策，不以登出確認狀態阻擋啟動或後續登入，重連仍遵循原排程與重試設定。
- 不記錄金鑰、憑證或可能含憑證的任意例外全文；使用安全的錯誤分類與型別。稽核寫入故障不得阻止既有 session 登出，健康檔須顯示 `audit_error`。

## 獨立 trade 開發約定

### 服務與行情來源

- `trade.py` 為 loopback 常駐 API（預設 8766），所有券商 I/O 由單一背景執行緒依序執行；API 查詢僅讀背景快照。不得多 worker／reload 啟動多個登入。
- `trade_service.py` 是既有 `TradingService` 的獨立程序適配層，不註冊行情 callback、不訂閱 tick、不抓歷史資料；`trading.py` 保留離線回放與既有委託／部位邏輯。
- 所有策略行情均讀 unified DB。曲線使用 TMFR1；固定價格風控與獲利回撤保本使用實際月份合約，不將連續合約價格冒充月份合約價格。訊號商品與月份合約必須各有 monitor 健康狀態與共用 DB 資料。
- tick／kbar fetcher 的 `--codes` 須同時包含訊號商品與實際月份合約；kbar 支援多個合約共用同一 session、獨立回補游標。每個代碼用一個無券商連線的 monitor，寫入同一統一 DB。先啟動 fetcher，再啟動 monitor／trade。
- trade 的「訂閱」指令只更新本機關注清單，尚未動態調整 fetcher 訂閱；換月須更新 fetcher／monitor 代碼。不可為每個月份合約額外建立一個券商 session。
- 曲線檢查先篩出尚未判斷的收定分鐘，不得每輪用 `iloc` 掃描全歷史而阻塞 trade 的行情快照；保留完整曲線來源幾何及逐一相鄰分鐘判斷。最新合約收盤價使用索引讀取最後已收定分鐘，不因查價載入全歷史。tick fetcher 持續接收行情不代表 trade 快照必然新鮮，兩者時間須分別檢查。

### 交易價格與判斷時機

- **2026-11-18 新單預設更新**：之後由手動／曲線進場建立的管理單，預設啟用 1h ATR 的兩倍固定停利、固定保本及獲利回撤保本；固定停損預設為 0.5 倍 1h ATR（2026-11-19 更新：多單均價 −0.5 ATR、停利 +2 ATR；空單均價 +0.5 ATR、停利 −2 ATR）。回撤追蹤從首次確認成交起算，不消費成交前極值。既有單及逐單保存的開關不批次覆寫；外部接管單仍待保存風控才啟用自動管理，Dashboard 草稿預選兩種保本。明確選擇畫線停利時沿用原本取代固定 target 的行為；全域自動出場及原安全閘門保持有效。

| 規則 | 價格來源 | 判斷與執行時機 |
|---|---|---|
| 直線／曲線突破進場 | TMFR1 已驗證收定 1 分 K | 逐一比較未判斷的相鄰完整分鐘，不以 tick 碰線進場 |
| 畫線停利出場 | TMFR1 有效 tick | 多單 tick 在線上／下方、空單在線上／上方即觸發；不等待 K 收盤，不受歷史缺棒阻擋；來源週期幾何不變 |
| 固定停損／停利、固定保本 | 實際月份合約有效 tick | 逐筆更新保本與判斷碰價；不等待 K 收盤，不受歷史缺棒阻擋 |
| 獲利回撤保本 | 實際月份合約的有效 tick | 逐筆追蹤最高浮盈並更新保護價；tick 碰到／越過保護價即觸發市價 IOC 平倉，不等 1 分 K 收盤 |
| 手動委託 | 實際月份合約有效即時 tick | 不因歷史 K 棒缺口、回補或收定資料尚未就緒而阻擋；保留時段、券商核對、即時來源健康／世代及冪等檢查 |

- 2026-11-18 手動下單決策：獨立 trade 與 Dashboard 手動送單閘門使用所選月份合約的有效 tick，獨立於訊號與月份合約的歷史 K 棒就緒狀態；monitor 必須仍在同步即時資料，tick 行情時間、接收時間、fetcher 模式／instance／generation 及健康檢查均須有效。不繞過券商部位核對、未知委託／指令、排程、確認或持久化 ID。預設風控仍從既有 1h ATR 計算，不補造 ATR 或 K 棒；自動進出場與保本仍沿用各自的原資料閘門，UI 分開顯示手動可下單與自動保護受影響。

- **2026-11-18 使用者更新：所有出場保護與保本的計算／碰價均使用有效 tick，不要求歷史 K 棒或已收定資料健康。** 固定出場與保本要求月份合約即時來源有效；畫線停利另要求訊號商品有效 tick 及可解析的原曲線幾何。保留 monitor 即時同步、行情／接收時間、模式／instance／generation、券商核對、時段、自動出場與持久化 claim 閘門，不補造缺失的曲線控制點或 ATR。
- 月份合約收定 K 的時效沿用 monitor 的 `HealthSettings.bar_lag_seconds`，不得另外寫死 60 秒，造成收盤後正常 2 秒彙整／同步延遲期間誤拒單。報價新鮮度仍獨立檢查；曲線進場訊號的收盤後 60 秒有效期不變。

### 獲利回撤保本（tick）

- 逐單啟用後，以有效的月份合約 tick 追蹤每口最高浮盈：多單追蹤最高價、空單追蹤最低價。門檻讀取 `config/trading.json` 的 `profit_lock_trigger_points`（預設 **300 點**，含），各區間容許回吐比例讀取 `profit_lock_tiers`，不再固定保留 50%。預設最高浮盈未滿 500 點回吐 50%、500–未滿 600 點 40%、600–未滿 800 點 1/3、800–未滿 1,000 點 25%、1,000–未滿 1,500 點 20%、1,500 點以上 2/15；門檻前只追蹤極值，不觸發本功能。按最高浮盈選擇「下限含、上限不含」的區間，不在區間之間插值；超過最後一段沿用最後比例。保護獲利＝最高浮盈 ×（1－容許回吐比例），保護價依合約 tick 朝保留更多獲利方向對齊。
- 第一段 `from_points: 0` 定義基礎比例，實際啟動點數由 `profit_lock_trigger_points` 獨立控制；`giveback_ratio: 0.4` 代表容許回吐 40%。區間下限須遞增、回吐比例須不遞增且介於 0–1，數值須有限且非負。設定動態重讀，每批 tick 固定使用同一份完整設定；無效設定整份退回本程序上一份有效設定，首次無有效設定則使用內建預設，並透過 `profit_lock_config_error` 顯示錯誤。提高門檻不解除已生效保護、放寬比例不降低既有保護價，收緊設定於後續有效 tick 檢查套用。固定保本、原固定停損／停利及曲線進出場依上表各自判斷。
- 完整 tick 經 `tick fetcher → acquisition DB → monitor → unified DB → trade` 傳遞，不新增券商 session／訂閱。同批 tick 的極值與中途回撤不可因只讀最後價而遺失；不得以 K 棒收盤價代替 tick 計算本功能的最高浮盈，或用較早的收盤價觸發新抬高的 tick 保護價。
- 不得以過期、啟用前、亂序或其他 instance／generation 的 tick 觸發保護。tick 碰到／越過保護價時，仍須通過原健康／風控／冪等檢查才送單；不保證零延遲／零滑價。
- 獲利回撤保本不得增加原送單前的掃描等待：獨立 trade 保留既有行情載入／券商核對及曲線進場優先順序，接著處理已接受的 Dashboard 指令，再進行保本與保證金查詢。
- trade 每單每輪最多消費 256 筆 tick，有剩餘時立即喚醒下一輪，不能直接跳讀最新價越過尚未消費的 tick；計算不持有 DB 寫鎖、不重跑 schema 初始化，沒有狀態改變不額外寫入。
- monitor 以最多 256 筆的短交易分段寫 tick，完成後才將可消費序號上界（head）與該商品最新價／來源游標一起發布；部分寫入的 tick 不可被交易端提早採用。券商 I/O 仍限單一背景執行緒，不為效能跳過原健康／風控／冪等檢查。

### 曲線停利與固定保本（2026-11-18 tick 決策取代舊收盤規則）

- 曲線停利以 TMFR1 有效 tick 在當下時間的曲線投影判斷，多單 tick 在線上或下方、空單反向時觸發。開盤即可使用有效 tick，不等待新時段第一根收盤。來源週期、控制點及既有來源索引不變，時間軸可依已驗證日曆向即時分鐘延伸，不建立價格 K 棒。
- 歷史缺棒不關閉出場閘門；曲線必要控制點／幾何無法解析時僅停用該曲線出場，固定停損仍監控。過期或來源世代不符的 tick 不能出場。曲線進場維持要求時間相隔 1 分鐘的相鄰完整收定 K，不跨缺棒進場。
- Dashboard 停損／停利調整區可逐單保存固定保本的 `breakeven_trigger_points`（浮盈觸發點數）及 `breakeven_offset_points`（保留獲利點數）；未個別設定時沿用共用設定，程式預設 100／5。參數經 trade 持久化指令與風控版本檢查更新，不影響其他單。固定保本已觸發後，調高觸發點數不解除保護，調低保留點數不自動放寬既有 stop。

### 指令、排程與成交通知

- `trade_commands` 保存唯一 ID、正規化請求、執行狀態與結果；同 ID 同內容讀原結果，同 ID 不同內容回 409。HTTP handler 先保存 accepted，背景執行前改 processing；重啟遺留 processing 改 unknown，不自動重送。委託／指令結果不明時須人工核對，不能刪除 claim 後重送。
- Dashboard 使用 `Idempotency-Key`，瀏覽器保留未確認的指令 ID；逾時查原結果，同一操作重試沿用 ID。讀取 API 不觸發登入、同步委託或保證金查詢；關閉 Dashboard 不停止 trade。
- trade 跟隨行情排程登入／登出；收盤後停止新增委託，盡可能保存狀態但不自動平倉／撤單。排程外 API 仍常駐。非預期重連沿用 `trading_reconnect_enabled` 閘門；登出結果僅作稽核，不阻擋後續登入。
- `logs/trade_events.jsonl` 由 monitor 一併彙整，與 tick／kbar 一樣保留原始 session 時間。完整操作與限制見 `doc/independent_trade.md`；舊計畫的最後 10 秒 tick 參考價／額外價差補單尚未具備，不能宣稱已實作。
- trade 對本服務管理的進場／平倉委託，在券商確認成交口數增加並成功持久化後發送 Telegram；部分成交分次通知，依委託 ID、進出場階段與累計口數去重，重啟不重發。沿用 `telegram_enabled`／`--no-telegram`，Mock 停用。出場均價必須使用券商回報的 `avg_exit_price`，不能冒充為觸發價；通知背景傳送失敗不阻斷交易，暫停期間成交不補發。

### 外部 App 部位核對與接管

- **2026-11-18 使用者最新決策：App 未成交委託也要自動納管，不要求 Dashboard 手動核對；本機與券商不一致時，以可確認的券商委託、成交及未平倉明細為準。** 本條取代舊版「未管理掛單一律停用」與「已結案紀錄不可自動更正」的限制。獨立 trade 沿用原 session／單一背景執行緒，依帳戶、商品、方向、交易日、seqno／ordno 辨識與持久化；兩次部位與批次快照一致後同步掛單、改價、部分成交、取消及實際剩餘口數。原進場帳不縮減；以 `external_exit_quantity` 保存外部已平，並追加 `position_sync_events` 修正前後證據。券商仍持有本機已結案的同一唯一批次時，可更正該管理紀錄；已完成但歸屬不符的 SDK 出場證據移至 `broker_unallocated_exit` 保留，不當作尚未執行而重送。
- App 平倉委託納管與顯示，但不當作新進場部位；同商品的 App 平倉掛單尚未結束時，該方向自動保護不再重複送平倉。新納管單預設啟用兩倍 1h ATR 固定停利、固定保本與獲利回撤保本；舊自動接管單若從未儲存風控（版本 0）則補上預設，已明確儲存的逐單設定保留。ATR 缺失不補造固定價，保本／回撤仍依有效 tick 監控，指標可用後自動補入預設價；實際出場均價、時間等到券商明細完整後才補入。未配置行情商品、身分或資料歧義、未知本機指令／送單 claim 仍保留對應閘門，不猜測配對、不盲目重送；這些不等於一般有效 App 掛單需要人工核對。

- 券商總口數相同仍須在節流核對時比較進場批次，以辨識 App 部分平倉後再新開相同口數的換倉。依已保存的委託書號及逐價成交指紋分開保存原單剩餘與新批次，不把新批次成本或風控套入原單；外部平倉套用前重查未平倉批次，未能唯一對應仍暫停送單。

- **2026-11-18 使用者更新決策（取代下列舊版的外部部分平倉／自動接管限制）**：本機管理部位以券商部位與可唯一配對的明細為準，自動同步外部部分／完整平倉；部分平倉保留原單風控與保本追蹤，只管理剩餘口數，後續送單前再核對且僅平剩餘口數。原進場帳不縮減或覆寫，以 `external_exit_quantity` 分開記錄外部已平，與 SDK 後續出場合併累計。券商多出的已設定月份合約完整新批次可自動接管，依帳戶／商品／方向／交易日／委託書號核對兩次部位及明細，既有單風控保留，新單待儲存風控才啟用。`position_sync_events` 追加每次修正證據，完整平倉才停用原單保護。不新增 session、不補造成交價／盤中時間／SDK ID、不重播外部成交通知；未明委託／指令、歧義或資料不足仍保留送單閘門。詳見 `doc/independent_trade.md` 的 2026-11-18 更新。

- 外部 App 完整平倉自動結案沿用 trade session，依券商已實現損益明細的帳戶／商品／方向／交易日／進場序號與完整逐價進場口數配對；舊單無序號時須在本機歷史及券商序號分組皆有唯一完整指紋。再查一次部位且整戶一致後，原子保存結案、停用該單自動出場／保本、損益與 `external_close_reconciliations` 證據。不可僅憑空倉／均價猜測、處理部分平倉或冒充 SDK 委託 ID／盤中成交時間；只有交易日就明示「僅交易日」。不重播歷史外部通知，證據不足仍暫停交易。
- 券商 App 新倉可由 Dashboard 發送持久化接管指令，由 trade 原 session 核對完整未平倉明細並建立獨立管理單，保留 `external_position_adoptions` 證據；不可重啟原已結案單或猜測分攤部分平倉。接管後先停用該單自動出場／保本，由使用者逐單儲存停損／停利後啟用；啟用後各類風控依上表使用收定 1 分 K 或有效 tick，原健康閘門維持不變。不補造 SDK ID 或盤中進場時間。

## 模式、整體啟動與 Dashboard（2026-11-01）

- 模式唯一來源是 `config/runtime.json`，預設 `mock`；各服務與監督工具不再接受 `--mode`／`--mock`，可用 `--runtime-config` 指定另一份設定。讀取一次，變更後重啟。相對路徑以設定檔所在資料夾解析。
- Mock 沿用 Dashboard 內嵌離線回放／假券商，建立新的暫存 DB、初始暫停；不啟動 fetcher／monitor／獨立 trade，不讀券商憑證。非 Mock 必須明確配置訊號與實際月份合約。
- macOS 用 `start_all.sh` 或雙擊 `start_all.command`，自動找到 conda `tss`；共用的 `service_launcher.py` 也可於 Windows 執行。啟動器快照本次 runtime／Dashboard 設定，避免啟動途中混用模式。
- 非 Mock 啟動順序為 tick、kbar、每商品 monitor、trade、Dashboard。只管理本次建立的程序組；遇失敗或 Ctrl+C 先優雅停止，45 秒後才終止卡住者並記錄登出未確認，不自動重啟或廣泛終止其他 Python 程序。
- 啟動任何新服務前，`service_control.py` 檢查設定中兩個 DB 旁的本專案程序鎖。發現仍在執行的舊券商服務（含排程外待機者）時，以 instance 專屬停止要求通知原啟動器及服務，由原持有 API 的程序嘗試 logout；最多等 45 秒讓舊程序釋放鎖，不強制終止舊程序。只因程序仍在執行／無協作協定的舊版仍在執行而阻擋重複啟動，不再要求登出成功確認；已停止程序的未確認紀錄不阻擋啟動。單純 Mock 重複啟動仍拒絕，不停止原 Mock。
- `.health/<DB名>/*.owner.json`、`*.owner.lock` 與 `*.owner.stop.json` 保存持有者、OS 鎖與針對該 instance 的停止要求；登入意圖須在 SDK login 前持久化。取得程序鎖後可建立本次 owner 紀錄，歷史 session 事件仍保留於原始日誌，不偽造登出成功。不能憑 PID 猜測並終止其他程序。登出前若可行，僅透過既有 API 記錄 `connections_before_logout`；本機紀錄不是券商全域 session 清單。其他機器、不同 DB 路徑或未受管程序須由原持有者登出；失去原 API 物件的連線不能由新登入代為登出。
- `config/dashboard.json` 控制 UI 預設週期、歷史天數、可見根數、刷新／快取間隔與 hover 距離；預設 1h、30 天、120 根、60 秒、5 秒、8 像素。`/api/dashboard-config` 只提供顯示設定，`/api/ready` 提供本程序 PID／模式做啟動驗證。
- 1h 快速路徑須核對分鐘資料版本與完整的 monitor 衍生版本；缺少、過舊或只涵蓋部分歷史時退回分鐘重建。小週期資料依需求載入；保留完整 ATR、delta volume 與曲線來源幾何，不因加速更改交易價格或條件。
- 曲線 hover 使用畫面取樣線段距離；顯示純文字名稱／週期／ID，同距離以較小 ID 決定，繪製與拖曳期間不顯示。詳細操作見 `doc/runtime_and_dashboard.md`。
