# tw-disposal 處置股試算引擎

每個交易日晚上自動抓證交所、櫃買中心的「公布注意」「公布處置」公告和收盤行情，
用處置規則重播、逆推第一款觸發價，並回測命中率。

- 網頁：https://kasl05231.github.io/tw-disposal/
- `scripts/fetch.py`：下載原始資料到 `data/raw`（有快取，只抓新的）
- `scripts/engine.py`：計算並輸出 `docs/data.json`
- `.github/workflows/update.yml`：週一到週五 20:17、21:47（台北時間）自動執行

僅供參考，不是買賣建議，請以官方公告為準。
