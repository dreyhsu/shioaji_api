# 1h SuperTrend 順勢回檔至 5m 布林中線：Telegram 提醒

訊號商品（`runtime.signal_code`，通常為 TMFR1）的 monitor 使用 unified DB 行情產生「可能進場點」觀察提醒。1h SuperTrend 使用標準 ATR 10／倍數 3；5m 布林中線使用最近 20 根完整已收定 5 分 K 收盤價的 SMA。僅中線參與條件，上下軌倍數不影響提醒。

| 已收定 1h 趨勢 | 即時價格條件 | 提醒 |
|---|---|---|
| 多頭 | 嚴格低於 5m 中線 | 順勢回檔，偏多機會觀察 |
| 空頭 | 嚴格高於 5m 中線 | 順勢反彈，偏空機會觀察 |

以有效即時價格每個 monitor 輪詢週期檢查，不等待 5m 收盤；中線本身不納入形成中的 5m K。等於中線不觸發。這是區域條件，不要求先觀察穿越或連續下跌／上漲；啟動或恢復時，當下有效報價仍符合即可提醒，不補發過去事件。持續符合時可重複提醒，期間離開條件不重設冷卻。

```json
"supertrend_bollinger_pullback": {
  "enabled": true,
  "cooldown_minutes": 30
}
```

設定在 `config/alerts.json`，下個週期重讀；錯誤保留上一份完整有效設定。冷卻必須是有限非負數。多空方向共用商品／模式／規則的持久化 `telegram_alerts` claim，以本次提醒建立時間計算間隔，保留秒數。例如 15:00:17 提醒後，15:30:17 才能再提醒，且屆時必須仍符合條件。重啟或方向翻轉不重設冷卻；傳送失敗沿用既有 claim，不盲目重送。冷卻設為 0 仍不重送相同時間的 claim。

沿用 monitor 日曆、同步與訊號健康閘門。報價時間、接收時間、tick fetcher 心跳、模式、DB 路徑、instance／generation 都必須有效；只使用目前有效時段內的報價。5m 均線所需的 100 個分鐘必須完整且無重複，不跨資料缺口湊足 20 根；只允許已驗證的正常休市。最新應收定小時缺失、不完整或 ATR 暖機不足時不沿用過期趨勢。完整 5m／1h 指標在正常開盤後資料可用時沿用上一時段結果，最新應收定區間尚未同步時先暫停提醒。

訊息列出商品、偏多／偏空、即時價格、SMA20、1h 趨勢與指標收定時間、行情及提醒時間（Asia/Taipei）。僅訊號商品的非 Mock monitor 產生，沿用 `telegram_enabled`、`--no-telegram` 與背景傳送紀錄。這項提醒不送交易指令，也不建立券商 session。

新增程式需重啟訊號商品 monitor 才會載入；本次開發不重啟正式程序、不登入券商、不發送真實 Telegram。離線測試涵蓋多空、嚴格中線邊界、完整指標、過期／世代錯誤行情、持久化 30 分鐘冷卻、重啟與 monitor 代理傳送；正式行情與 Telegram 端到端，以及 macOS 原生驗收仍需另行完成。

離線測試（conda `tss`）：

```sh
conda run -n tss python -m pytest src/test_pullback_alerts.py -q
```
