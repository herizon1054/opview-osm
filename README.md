# opview-osm：opview 紅綠燈號誌資料

opview「紅綠燈偵測」用的台灣號誌與路口資料（`tw_signals.bin`）。由 GitHub Actions 每月從 OpenStreetMap 自動產生，並發佈成 Release。App 會自己下載更新。

## 檔案（每個 Release）

| 檔案 | 內容 |
|---|---|
| `tw_signals.bin` | opview 讀的二進位檔（格式見 `build_tw_signals.py` 的 `write_bin`） |
| `tw_signals.json` | 更新資訊：OSM 日期、筆數、大小、SHA-256。App 先讀這個，判斷要不要下載 |
| `tw_signals.geojson` | 人工檢查用，可以丟進 geojson.io 或 QGIS 看分布 |
| `tw_roads.bin.gz` | 2026-12-08 起：道路線形＋道路上的號誌＋路口中心（opview「OSM 號誌 → 動態實驗模式」用；格式見 `build_tw_roads.py` 開頭說明）。資訊寫在 `tw_signals.json` 的 `roads` 欄位。2026-12-09 起道路點多了鐵路平交道（bit4，舊版 App 會忽略） |

App 讀的是固定網址 `https://github.com/<帳號>/<repo>/releases/latest/download/tw_signals.json`。

## 政府資料補充號誌（2026-12-22）

OSM 漏標、但縣市政府資料確定是三色號誌的路口，列在 `extra_signals.csv`，建置時自動併入 `tw_signals.bin` 和 `tw_roads.bin.gz`。檔案格式不變。

- 60 m 內 OSM 已有號誌就略過，所以 OSM 之後補標了也不會重複。
- 閃光號誌不收。國道、匝道、橋、隧道、高架上的節點不標。
- 要拿掉某個來源，刪掉 `extra_signals.csv` 裡該 `source` 的列。整個不用時加 `--no-extra`。
- 統計寫在 `tw_signals.json` 的 `extra` 欄位。

來源（政府資料開放授權條款第 1 版）：臺中市號誌圖資、彰化縣路口號誌經緯度、臺北市路口時制號誌、臺南市號誌圖資／4G 熱點／行人專用時相、澎湖縣號誌。

## 中國大陸道路／路口資料（2026-12-28）

固定的 Release `cn-roads`：31 個省級行政區各一個 `.opj`，加上清單 `roads.json`（大小、SHA-256、省界），全部約 1.49 GB。

- **自動更新**：每月 26 日（台灣時間）凌晨檢查，Overture 有新版才重做並發佈，沒有就跳過。
- **手動執行**：Actions →「build cn_roads」→「Run workflow」。版本留空 = 最新一版。勾 `dry_run` 只產生並檢查，不發佈。
- **產生工具**：`build_cn_roads.py`（格式見開頭說明）與 `cn_regions.json`。
- **來源**：Overture Maps（道路與號誌來自 OpenStreetMap），ODbL 1.0，© OpenStreetMap contributors、Overture Maps Foundation。
- **不影響台灣資料**：`cn-roads` 是 pre-release，不會變成 latest。
- **移除**：刪掉 `cn-roads` 這個 Release 和同名標籤就好。

## GPS 輔助資料（2026-12-29）

固定的 Release `agps`：`agps.ubx`，目前有效的 GPS 衛星星曆，u-blox 格式（UBX-MGA-GPS-EPH），約 2.4 KB。給沒有向 comma 註冊的裝置縮短第一次定位的時間（openpilot `openpilot/system/ubloxd/agps.py` 會自動下載）。

- **自動更新**：每小時兩次。星曆約 2 小時就過期，裝置只會用還有效的。
- **來源**：BKG（IGS 資料中心）的合併廣播星曆，失敗時改用 NOAA CORS。都是公開資料，不用帳號。
- **防呆**：有效衛星少於 24 顆就不發佈，保留上一版。
- **停用**：在 Actions 頁面停用「build agps」。裝置拿不到時照常自己定位。
- **產生工具**：`build_agps.py`，測試在 `tests/`。

## 第一次設定

1. 在 GitHub 建一個 **公開** repo，例如 `opview-osm`，把這個資料夾的內容推上去。私有 repo 的 Release App 下載不到。
2. 到 repo 的 Actions 頁面，選「build tw_signals」→「Run workflow」，手動跑第一次（約 15–40 分鐘，道路資料比較久）。跑完 Releases 就會有第一版。
3. 之後每月 3 日（台灣時間）凌晨自動產生。
4. 在 opview 的「顯示設定 → 紅綠燈偵測 → 號誌資料」填入 `帳號/repo`。預設是 `herizon1054/opview-osm`，帳號或名稱不同時要改。

## 防呆

- 號誌少於 1000 個時不發佈，避免下載失敗產生的空資料蓋掉好的。
- 只保留最近 12 個 Release。
- App 下載後會驗證 SHA-256、大小、檔頭和筆數，全部對了才替換。失敗時保留舊資料。

## 更新產生工具

`build_tw_signals.py`、`build_tw_roads.py` 跟 opview 專案的 `tools/osm_signals/` 是同一份。opview 那邊改了，就複製過來。

## 授權

- **資料**：`tw_signals.bin` / `.json` / `.geojson` / `tw_roads.bin.gz` 由 OpenStreetMap 資料（併入上述政府開放資料）產生，屬於衍生資料庫，以 [Open Database License (ODbL) 1.0](https://opendatacommons.org/licenses/odbl/1-0/) 授權。© OpenStreetMap contributors，見 https://www.openstreetmap.org/copyright 。
- **產生工具**：`build_tw_signals.py` 和 workflow 與 opview 同一位作者，授權同 opview。
