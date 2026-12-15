# opview-osm：DTM 改從 Release 取＋測速照相每日自動更新（2026-12-16）

## 檔案（直接覆蓋到 opview-osm 根目錄）

| 檔案 | 狀態 | 說明 |
|---|---|---|
| `build_tw_cameras.py` | 新增 | 測速照相資料建置（警政署 7320 API＋OSM），輸出 `tw_cameras.json.gz` |
| `npa_parse.py` | 新增 | 取自 osm_mapd，未修改（方向、分向速限、區間、座標錯誤檢查） |
| `.github/workflows/cameras.yml` | 新增 | 每天 04:41（台灣）自動跑，發佈到固定 Release `cameras` |
| `dtm_sources.csv` | 新增 | 你提供的 DTM 索引（23 筆），build 改讀這份，不再每次線上抓 |
| `dtm_fetch_local.py` | 新增 | 在自己電腦下載 DTM → 改 ASCII 檔名 → 上傳到 Release `dtm-2026` |
| `build_tw_ground.py` | 修改 | ASCII 檔名、讀 `dtm_sources.csv`、`--offline` |
| `dtm_probe.py` | 修改 | 加 `--local`（檢查 Release 上的檔） |
| `.github/workflows/build.yml` | 修改 | DTM 從 Release 取；清舊 Release 只清 `osm-*` |
| `.github/workflows/dtm_probe.yml` | 修改 | 加 `source`（release / tgos） |

## 一、DTM 索引（你提供的 CSV）分析

- 23 筆：1 個 `schema_hdr`、21 個縣市「分幅」、1 個「不分幅_全台」。沒有連江縣。
- 全部放在 `www.tgos.tw`，跟上次試抓的索引完全相同，所以 **Actions 一樣會 403**，CSV 本身解決不了下載問題。
- 澎湖縣那一筆標 2026，但網址的檔名是 `分幅_澎湖縣20MDEM(2025).zip`（官方沒更新到 2026）。
- 「不分幅_全台」單檔：如果裡面含澎湖、金門，程式無法判斷要用 119 分帶（整個檔只能選一個分帶），澎湖、金門的高程會錯位。**建議用 21 個縣市檔**，不要用全台單檔。

## 二、DTM 新流程（一年一次）

GitHub Release 會把檔名的中文換掉，所以一律改成 ASCII 檔名 `dtm_<縣市>.zip`（`dtm_tainan.zip`、`dtm_penghu.zip`…）。
`build_tw_ground.py` 也用這套名字找檔；`penghu`、`kinmen`、`lienchiang` 自動用 119 分帶。

在台灣的 Windows 電腦：

```
python dtm_fetch_local.py --dir D:\dtm
```

程式下載失敗（例如網站要求在瀏覽器下載）時，用瀏覽器把 21 個縣市 zip 存到 `D:\dtm`，再改名：

```
python dtm_fetch_local.py --dir D:\dtm --rename-only
```

上傳（先 `winget install GitHub.cli`、`gh auth login`）：

```
python dtm_fetch_local.py --dir D:\dtm --upload --repo herizon1054/opview-osm --tag dtm-2026
```

- Release `dtm-2026` 建成「**不是 latest**」，App 讀 `releases/latest/download/tw_signals.json` 不受影響。自己在網頁建 Release 的話，記得把「Set as the latest release」取消勾選。
- 單檔超過 2 GB 傳不上去，程式會標出來。

上傳後到 Actions 跑「DTM probe」（source = release），會列出 Release 上的檔、抓最小的一個試讀格式。
每月的 build 會先 `gh release download dtm-2026`（有快取），有檔就加 `--offline` 只用這些；一個都沒有才試 tgos.tw。缺的縣市會出 warning，那些道路點沒有地面高程，其餘照常發佈。

## 三、測速照相（`build tw_cameras`）

- 來源：
  1. 警政署「測速執法設置點」：打 `https://data.gov.tw/api/v2/rest/dataset/7320`（你記得的 API）取資源清單裡的 CSV 網址再下載，資源網址換了也不會失效。CSV 有多個時依序試。
  2. OSM `highway=speed_camera`（Overpass，台澎金馬範圍；主站失敗換 kumi 鏡像）。
  3. 35 m 內已有警政署點位的 OSM 點不收（官方優先；改用 0.001° 網格比對，比原本逐一比快）。
- 與 Candy 版 `build_speed_cameras.py` 的差異（刻意）：
  - 輸出改成單一 `tw_cameras.json.gz`（不切 0.25° 圖磚），台灣全部約幾千筆，App 一次載入即可。
  - 速限存 `limit_kph`（整數），不轉 m/s。
  - 多保留 `redlight`（兼闖紅燈）、`freeway`（國道 / 快速道路）、`dest_text`（方向只寫地名的原文）。
  - 座標錯誤判斷（`SERIOUS_FLAGS`、分局 + 鄉鎮離群）與 osm_mapd 相同。
- 發佈到固定 Release `cameras`（不是 latest），檔案每天覆蓋：
  - `tw_cameras.json.gz`、`tw_cameras_summary.json`（含 `sha256` 和 `content_sha256`）、`tw_cameras.geojson`、`npa_dropped.csv`
  - 內容沒變（`content_sha256` 相同）就不發佈；手動跑可勾 `force`。
  - App 固定網址：`https://github.com/herizon1054/opview-osm/releases/download/cameras/tw_cameras_summary.json`，比對 `sha256` 再下載 `tw_cameras.json.gz`。
- 檢查：警政署收錄少於 1000 個點位當失敗、不發佈（避免壞資料蓋掉好的）。
- 第一次請手動跑一次，勾 `probe`：只看 API 回應、資源清單、CSV 前幾行、解析筆數，不發佈。

`tw_cameras.json.gz` 每筆欄位：

| 欄位 | 說明 |
|---|---|
| `id` | `npa_xxxxxxxx`（地址＋方向＋座標雜湊，穩定）；分向速限加 `_0`、`_1`；OSM 為 `osm_<node id>` |
| `lat` `lon` | WGS84 |
| `limit_kph` | 速限，0 = 未知 |
| `bearing_deg` | 受拍攝車流的行進方位角，-1 = 雙向 / 未知 |
| `type` | 1 定點、2 區間 |
| `section_len_m` | 區間長度（從地址里程推算，算不出來 = 0） |
| `source` | `tw_npa` / `osm` |
| `road` | 地址或 OSM 名稱 |
| `redlight` `freeway` `dest_text` | 兼闖紅燈、國道 / 快速道路、方向只寫地名的原文 |

## 四、本機測試（沒有 Dart、這台連不到 data.gov.tw / Overpass / tgos）

- `build_tw_cameras.py`：假的警政署 CSV 5 筆（含北向南、南向60北向70、區間 100k至101k、雙向、座標出界），結果：出界那筆進 `npa_dropped.csv`；北向南 → 180°；分向速限拆成兩筆 180° / 0°；區間長度 1000 m；雙向 -1。`--probe` 不寫檔；去重 35 m 內丟、1 km 外留。
- `build_tw_ground.py`：快取放 `dtm_tainan.zip`，其餘 20 個缺 → 照常產生，`--offline` 不去 tgos，結果與不加相同。
- `dtm_fetch_local.py --rename-only`：中文檔名（含澎湖 2025）正確改名，`schema_hdr` 略過。
- 三個 workflow YAML 語法檢查通過。**實際的 API、Overpass、Release 下載要在 Actions 上跑才知道。**

## 五、還沒做

- 測速點吸附到 `tw_roads`（決定所在道路、把 `dest_text` / 雙向換成道路方向、區間起訖點）。
- opview App 端：讀 `tw_cameras.json.gz`、地面高程（`height.go` 移植到 Dart）。
