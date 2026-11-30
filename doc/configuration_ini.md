# INI 設定與中文註解

新版服務的預設設定全面使用 `config/*.ini`，每份檔案均有中文註解。此次只轉換格式與引用路徑，保留原有模式、商品、DB、風控、通知開關、排程及交易日曆證據，不自動重啟程序或修改既有管理單。

## 設定檔分工

| 設定檔 | 用途 | 修改後何時生效 |
|---|---|---|
| `runtime.ini` | 模式、商品、DB、其他設定路徑與 trade 位址 | 協調停止舊程序後，重啟整套服務 |
| `dashboard.ini` | 顯示、快取、各週期載入與可見根數 | 重啟 Dashboard |
| `trading.ini` | 自動進出場、波段 ATR 倍數、固定保本、波段／底單回撤風控 | 新版 trade／Mock 動態讀取；ATR 倍數只作新單預設，已生效保護不放寬 |
| `alerts.ini` | Telegram 總開關與各通知規則 | 下一輪重讀；交易時鐘 `utc_offset_hours` 修改須重啟相關服務 |
| `mock.ini` | 離線行情、回放速度、假券商顯示 | 重啟 Mock Dashboard |
| `market_services.ini` | 登入／登出排程、行情發布與回補 | 重啟相關 fetcher／trade |
| `market_health.ini` | 健康、時效、重試、委託核對 | 重啟相關服務 |
| `market_calendar.ini` | 已核實交易時段與無成交證據 | 沿用既有日曆重讀流程；不得補造時段或證據 |
| `market_calendar.example.ini` | 日曆格式範例 | 僅供參考；程式仍拒絕把範例當成已核實日曆 |

憑證維持存放 `.env`／既有 CA 路徑。健康檔、程序鎖持有者紀錄、API JSON、DB 內的 JSON、JSONL 稽核日誌與回測報告都是資料紀錄，保留原格式。

## 基本格式

根設定放在 `[settings]`；巢狀設定使用點號區段，例如 `[timeframes.1m]`、`[core_position]`。欄位名稱區分大小寫；沿用既有英文鍵名，中文解釋放在獨立註解行。

```ini
[settings]
; 根數與秒數填數字，不加引號。
history_days = 30
; 布林值用 true 或 false，不加引號。
auto_exit_enabled = true

[timeframes.1m]
; 首次載入及向左擴充的根數。
load_bars = 300
; 初始畫面及「最近」按鈕的根數，不可大於載入根數。
visible_bars = 120
```

上述欄位分屬不同設定檔，只示範語法；實際欄位仍依各檔的既有驗證規則。註解以 `;` 或 `#` 開頭，請獨立一行，不在數值後追加行內註解。支援 UTF-8 及 UTF-8 BOM；`%` 不做字串插值，原始來源網址的百分比編碼會完整保留。

一般文字可不加引號。`null` 表示未設定；數字、布林及 null 會保留型別。要表示純文字的 `"300"`、`"true"` 或 `"null"`，需加雙引號。空字串使用 `""`，空清單使用 `[]`。Windows 路徑可直接填 `C:\Users\使用者\資料夾`；相對路徑仍依對應設定讀取器，以設定檔所在目錄解析。

## 清單與分段風控

波段新單的 ATR 倍數放在 `config/trading.ini` 的根設定：

```ini
[settings]
; 停損距離為 0.5 倍 1h ATR。
stop_atr_multiplier = 0.5
; 固定停利距離為 2 倍 1h ATR。
target_atr_multiplier = 2.0
```

兩者必須是有限正數；未設定各自使用 0.5／2。新版 trade／Mock 在建立手動、曲線進場或外部納管單時動態讀取並保存該單倍數，之後成交均價更新、缺 ATR 後補與重啟都沿用該單保存值。曲線進場於訊號觸發建立單子時取值。修改 INI 不批次重算既有單；既有舊單維持原 0.5／2 行為與已儲存價格。畫線停利仍取代固定停利，底單維持 SuperTrend 與專用回撤規則。

任一 ATR 倍數無效時，整對倍數沿用本程序上一份有效值；首次無有效值則用 0.5／2，狀態以 `atr_config_error` 顯示。完整 INI 語法錯誤也會觸發此回退。新程式需先依正常流程部署／重啟才支援新欄位；不自動重啟正式服務。

商品、時間及線型等純量清單使用縮排，每行一項；即使只剩一項，也保留換行與縮排。

```ini
[settings]
; 必須含訊號商品與實際要交易的月份合約，以下僅示範格式。
contracts =
    TMFR1
    TMFL6

[trendline_near]
kinds =
    curve
    line
```

多筆物件以從 0 開始的連續區段編號表示，不能跳號或混用數字與名稱。若原本使用 `confirmed_empty_minutes = []` 等空清單，新增第一筆編號區段前先移除該空清單欄位，避免同一名稱同時定義純量與區段。獲利回撤級距例如：

```ini
[settings]
; 波段單每口最高浮盈的實際啟動門檻。
profit_lock_trigger_points = 500

[profit_lock_tiers.0]
; 級距從 0 開始；啟動點數另由上方門檻控制。
from_points = 0
giveback_ratio = 0.5

[profit_lock_tiers.1]
from_points = 500
giveback_ratio = 0.4

[core_position]
; 底單風控與波段分開。
profit_lock_trigger_points = 1000
profit_lock_giveback_ratio = 0.5
```

**不可直接刪除 `[profit_lock_tiers.0]`。** 保留 `.1` 起頭會違反從 0 連續編號的 INI 規則；即使重新編號，第一段 `from_points` 仍必須是 0。刪除後屬於無效設定，回撤保護會沿用本程序上一份有效策略；首次載入就無效則使用內建預設，並顯示 `profit_lock_config_error`。這不代表剩餘級距已套用。若想從最高浮盈 500 點才啟動、起始容許回吐 40%，應保留 `.0` 並設定 `from_points = 0`、`giveback_ratio = 0.4`，同時設定 `[settings]` 的 `profit_lock_trigger_points = 500`；後續區段維持連續編號、下限遞增、比例不遞增。若把所有級距區段都移除，則回到內建級距，並不會停用回撤保護。

日曆時段使用 `[sessions.0]`、`[sessions.1]` 等，每筆保留 `start`、`end`。無成交證據使用 `[confirmed_empty_minutes.0]` 等，保留商品 `code`、`minute_start` 與原始 `evidence`。這只是格式說明，不構成新增任何交易時段或無成交證據的依據。

重複鍵、重複區段、區段／純量衝突、跳號與 `DEFAULT` 繼承均拒絕，不默默覆寫。既有數值驗證保持有效，例如 `visible_bars <= load_bars`、回撤比例有限且介於 0–1、級距下限遞增且回吐比例不遞增。回撤策略與通知格式錯誤時，沿用既有上一份完整有效設定及錯誤狀態；不能把局部有效欄位拼成新策略。

## 舊程序與 JSON 相容

移轉時偵測到舊版程序仍在運作，因此 `config/*.json` 暫時保留原值，供舊程序繼續動態讀取。新版預設只選擇 INI，不會把 INI 與 JSON 合併，也不會自動雙向同步。**整套新版完成協調重啟前，只修改 INI 不會讓既有舊程序切換讀取來源；不可先刪除舊 JSON。**

依既有程序所有權與登出流程停止舊服務，再用正常啟動器啟動新版。啟動器保存 `runtime.ini`、`dashboard.ini` 的本次啟動快照，所有子程序共用同一份模式與路徑。不要同時另開未受管程序或另建 session 來驗證格式。檢查設定讀取本身不需要登入券商。

確認沒有舊程序或外部命令仍引用 JSON 後，才可另行清理舊副本。以 `--runtime-config`、`--settings`、`--config` 等明確指定的舊 JSON 仍可讀取，方便原有離線測試與部署逐步切換；INI 檔內誤放整份 JSON 則會拒絕。離線驗證不代表已部署或已通過實盤驗收。

## 離線驗證

2026-11-26 使用 conda `tss` 完成三批離線測試：214、197、105 項通過，共 516 項；3 項依測試條件略過。涵蓋 9 份設定的逐值比對、日曆／無成交證據、INI 型別與錯誤拒絕、相容讀取、啟動快照、風控與通知熱載入、行情同步、底單、部位快照及回測。包含獨立 trade 使用 INI 配合注入假券商的送單及風控熱更新，未登入真實券商。Python 編譯檢查與 Dashboard JavaScript 行為檢查亦通過；macOS 原生與實盤驗收仍另行進行。
