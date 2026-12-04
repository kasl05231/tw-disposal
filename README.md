# tw-disposal 處置股試算引擎

每個交易日晚上自動抓證交所、櫃買中心的官方資料，照「公布注意暨處置作業要點」逐日重算，
列出下一個交易日可能被處置的股票、各款的觸發價，並用歷史公告驗證準不準。

網頁：https://kasl05231.github.io/tw-disposal/docs/

## 架構

| 檔案 | 做什麼 |
|---|---|
| `scripts/fetch.py` | 下載原始資料到 `data/raw`（注意、處置、行情、成交量、本益比、休市日、官方候選名單），有快取，只抓新的 |
| `scripts/engine.py` | 處置規則重播、第一款觸發價、回測命中率、處置前後股價、自選股狀態，輸出 `docs/data.json` |
| `scripts/clauses.py` | 第二、三、四、六款的判斷與觸發價 |
| `scripts/selftest.py` | 每天自我檢查，有問題時 GitHub Actions 會失敗並寄信 |
| `.github/workflows/update.yml` | 週一到週五 20:17、21:47（台北）自動執行 |
| `docs/index.html` | 網頁，讀 `docs/data.json` |

## 每天自動驗證

- 規則重播要對中 99% 以上的實際處置，且多報不超過 2 次
- 「差 1 次」名單要跟官方「可能達處置標準」名單一樣
- 21:30 以後還沒拿到當天資料就報錯

僅供參考，不是買賣建議，請以官方公告為準。
