# market-ticker

免費、開機自動啟動的桌面行情小工具（Ubuntu GNOME / Wayland）：加密貨幣、台股，之後可擴充其他金融商品。

- **浮動小卡片**：無邊框、半透明、可拖曳；雙擊切換 USDT／TWD；右鍵選單可設定置頂、隱藏或結束。
- **GNOME 頂部列**：`market-ticker@local` 擴充，讀取小卡片程式寫出的報價，點開可看兩種幣別與匯率。
- **控制後台**（本機網頁）：卡片或系統匣右鍵「開啟控制後台…」。可以：
  - 記錄倉位（做多／做空、開倉均價、數量、槓桿），即時看未實現損益（USDT／TWD）、漲跌幅、報酬率（對保證金）；卡片和頂部列選單也會顯示。
  - 設定通知（GNOME 桌面通知）：**放量**（當根 K 線量 > 前 N 根平均的 X 倍）、**急漲急跌**（N 分鐘內漲跌超過 X%）、**到價**（觸發一次後自動停用）、**停利／停損**（依報酬率）。
  - 切換 USDT／TWD、改追蹤幣種、透明度、字體；一鍵重新啟動。
  - 只聽 `127.0.0.1`，固定埠 8765（`config.toml` 的 `web_port`；被占用時不換埠，每 10 秒重試）。API 需要 token（`~/.local/state/market-ticker/web_token`，重啟不變），網址 `http://127.0.0.1:8765/?k=<token>` 固定，可存成書籤。
- **台股**（後台「台股」分頁）：追蹤上市／上櫃股票與 ETF，卡片與頂部列選單顯示行情（紅漲綠跌）。
  - 倉位：現股／融資（做多）、融券（做空）、均價、股數、槓桿；損益**已扣手續費（可設折扣與最低收費）與證交稅**（股票 0.3%、00 開頭 ETF 0.1%；融券借券費未計）。
  - 通知：到價、停利／停損（依淨報酬率）、急漲急跌（只在盤中）、**放量**（依已交易時間推估全日量，超過近 N 日均量 X 倍，每檔每天一次）。
  - 資料：證交所即時行情 MIS（非官方介面，盤中每 5 秒、盤後每分鐘）、證交所／櫃買中心每日成交資訊（均量）。
- **K 線圖**（後台「一般」→「K 線圖」，或卡片右鍵「K 線圖」）：樣式可切換——關閉、A 每列走勢線、B 每列迷你 K 棒、C 點選展開大圖（含成交量；單擊某列展開／收起，雙擊仍切換幣別）、E 每列面積走勢（標出期間高低）；另有 **K 線視窗**（卡片右鍵「K 線圖」→「開啟 K 線視窗」）：每個標的一格、可縮放、右鍵可置頂，週期與卡片分開設定，關程式時開著的話下次自動再開；週期 1 日／1 週／1 月／1 年；K 棒顏色依市場或統一。
  - 加密幣：Binance K 線（30 分／4 小時／日／週），即時報價會更新最後一根。
  - 台股：1 日（5 分 K）與 1 週（60 分 K）＝程式盤中自己累積＋Yahoo 非官方資料補之前的交易日（Yahoo 通常沒有當天盤中資料；程式重開後當天資料從重開時開始）；1 月（日 K）與 1 年（週 K）＝證交所／櫃買每日成交資訊，今天那根用即時行情的開高低。
- **資料來源**（全部免費、不需要 API key）：Binance WebSocket 即時報價；斷線或某個幣停止更新超過 15 秒，改用 CoinGecko（USD 會換算成 USDT）；USDT/TWD 匯率來自 MAX 交易所，取不到時改用 CoinGecko。

## 安裝 / 移除

需要 Python 3.11 以上。安裝程式會自動判斷系統（Linux／macOS／Windows），在專案資料夾建立 `.venv`、安裝套件，再開啟圖形化安裝精靈（選擇是否登入後自動啟動、是否安裝 GNOME 頂部列、是否立刻啟動）。

| 系統 | 安裝 | 移除（保留設定與資料） |
|---|---|---|
| Ubuntu / Linux | `python3 install.py`（或 `./install.sh`） | `python3 install.py --uninstall`（或 `./uninstall.sh`） |
| macOS | `python3 install.py` | `python3 install.py --uninstall` |
| Windows | `py install.py` | `py install.py --uninstall` |

其他選項：`--no-gui`（純文字）、`--no-autostart`、`--no-extension`、`--no-start`、`-y`（不詢問）。控制後台「一般」→「程式」也可以切換「開機（登入）後自動啟動」。

| | Linux（GNOME） | macOS | Windows |
|---|---|---|---|
| 登入後自動啟動 | systemd 使用者服務 `market-ticker` | LaunchAgent `~/Library/LaunchAgents/com.market-ticker.app.plist` | 登錄機碼 `HKCU\…\Run\market-ticker` |
| 快速查看價格／損益 | GNOME 頂部列 | 選單列圖示的選單 | 工作列右下角圖示的選單 |
| 設定檔 | `~/.config/market-ticker/` | `~/Library/Application Support/market-ticker/` | `%APPDATA%\market-ticker\` |

- Linux：第一次安裝後要**重新登入一次**，頂部列才會出現（GNOME Wayland 只在登入時掃描新擴充）。
- macOS／Windows：程式碼已支援，並加入了 GitHub Actions（`.github/workflows/tests.yml`，推送到 GitHub 後會在 macOS／Windows 上跑測試與實際啟動檢查），但**還沒有在實機上驗收**（卡片外觀、拖曳、選單列／工作列圖示、登入自動啟動）。macOS 內建的 python3 太舊，請從 python.org 安裝 3.11 以上。

**從舊名 crypto-ticker 升級**（Linux）：直接執行安裝程式。它會停用並移除舊的 `crypto-ticker` 服務、啟動器與頂部列擴充，再裝上 `market-ticker`；新版第一次啟動時會把 `~/.config/crypto-ticker`、`~/.local/state/crypto-ticker` 複製成 `market-ticker`（倉位、通知、台股、K 線設定、卡片位置、後台 token 都保留，後台網址不變；舊資料夾保留，確認沒問題後可自行刪除）。頂部列要重新登入一次才會換成新擴充。

## 常用指令

```bash
systemctl --user status market-ticker      # 狀態
systemctl --user restart market-ticker     # 改設定後重新啟動
journalctl --user -u market-ticker -f      # 日誌
market-ticker                              # 手動開啟／把隱藏的卡片叫出來
```

Linux 設定檔：`~/.config/market-ticker/config.toml`（幣種、透明度、字體、匯率更新間隔、後台埠）。
控制後台存的設定在 `~/.config/market-ticker/settings.json`（倉位、通知；幣種／透明度／字體有填就覆蓋 config.toml）。

## 測試

```bash
QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q -p no:cacheprovider tests
```
