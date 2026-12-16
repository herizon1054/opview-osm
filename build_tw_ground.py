#!/usr/bin/env python3
"""（opview-osm 2026-12-16：取自 osm_mapd scripts/build_tw_ground.py，演算法與輸出格式不變；
  只加 --summary（輸出統計 JSON 給 workflow 寫進 tw_signals.json）與 --max-files（試抓用）。
  2026-12-16 v4（opview 那邊驗證 Release 時發現）：Actions 2026-12-15 那次建置在第二個檔就失敗（153 GiB 記憶體錯誤），
    所以 osm-20261214-1856 沒有 tw_roads_ground.bin.gz。原因：內政部 zip 裡每一幅是 .grd（E N H 文字）＋ .hdr（圖幅說明），
    .hdr 裡的圖號、日期等數字被當成 E N H，格網範圍變成幾萬公里。修正：
    - 跳過 .hdr / .xml / .csv 等說明檔；E N H 檔只收 TWD97 TM2 合理範圍內的點，不合理的比例太高就整檔跳過
    - 格網太大（> 25M 格）跳過並警告
    - 圖幅換回經緯度要落在該縣市的範圍（澎湖、金門、連江用 119 分帶；其他在台灣本島），不在就跳過並警告
      （Release dtm-2026 的 dtm_penghu.zip 裝的是中部山區的圖幅，不是澎湖：會全部跳過）
    - 道路點的 TM2 坐標每個分帶只算一次（原本每一幅都重算 220 萬點，全台約 6000 幅會跑很久）
  2026-12-16 v3：tgos.tw 擋 Actions → DTM 改從 Release dtm-2026 取（ASCII 檔名 dtm_<縣市>.zip，見 dtm_fetch_local.py），
  索引改讀 repo 的 dtm_sources.csv；快取已有的檔不再下載，缺的才試 tgos。）

tw_roads.bin.gz 每個道路點的「地面高程」：內政部地政司 20 m 網格數值地形模型（DTM，data.gov.tw 資料集 178729）

輸出 tw_roads_ground.bin.gz（與 tw_roads.bin.gz 放同一個目錄，osm_mapd internal/twrd 自動載入）：
  'TWGH'、version u16 = 1、pad u16、points u32（= tw_roads 的點數）、roads_sha32 u32（tw_roads.bin.gz SHA256 前 4 bytes）
  接著 int16 × points（0.1 m；-32768 = 未知，例如 DTM 沒涵蓋的離島 / 海上）

用途（osm_mapd matcher，2026-12 在地化）：高架 / 平面重疊時的第二依據——平面路段累積 GPS 高度與地面高的偏差，
到重疊處看「車子比地面高多少」。DTM 是地表（不含橋梁），所以高架底下取到的就是平面道路的高度。

DTM 來源：資料集的資源 CSV（欄位：圖資名稱、製作說明、圖資類型、圖資坐標系統、年度、連結網址）列出各縣市 .zip，
坐標系統 TWD97（N、E、H）。zip 內的檔案格式依官方 schema_hdr 說明，本程式支援：
  - XYZ 文字（每行三個數字，空白 / 逗號分隔；自動判斷 E N H 或 N E H 順序）
  - ESRI ASCII Grid（ncols / nrows / xllcorner / yllcorner / cellsize / NODATA_value）
如果官方格式不是這兩種，請依 schema_hdr 補一個讀取函式（read_grid）。
TM2 分帶：檔名含「澎湖 / 金門 / 連江」用 119 分帶（EPSG:3825），其餘 121 分帶（EPSG:3826）。

用法：
  pip install numpy pyproj
  # 已下載解壓 / 未解壓的 zip 放在一個資料夾
  python build_tw_ground.py --roads out/tw_roads.bin.gz --dtm-dir dtm_zips/
  # 自動下載（GitHub Actions；檔案大，建議用 actions/cache）
  python build_tw_ground.py --roads out/tw_roads.bin.gz --download --cache dtm_cache/
"""
from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import io
import os
import re
import struct
import sys
import urllib.request
import zipfile

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from build_tw_roads import HEADER, POINT, WAY  # noqa: E402

DTM_INDEX_URL = ("https://opdadm.moi.gov.tw/api/v1/no-auth/resource/api/dataset/B6219841-E247-4743-958D-77FB61067092/"
                 "resource/D788C60B-33CB-4A84-A438-EC6E8B7060F1/download")
NO_GROUND = -32768
ZONE119 = ("澎湖", "金門", "連江", "馬祖", "penghu", "kinmen", "lienchiang", "matsu")
# 2026-12-16：tgos.tw 擋 GitHub Actions（全部 403）→ 改由 Merlin 在台灣電腦下載後傳到 Release（tag dtm-2026）。
# GitHub Release 檔名的中文會被換掉，所以一律用 ASCII 檔名（dtm_<縣市>.zip）；本機快取也用同一套名字。
COUNTY_ASCII = {
  "臺北市": "taipei", "台北市": "taipei", "新北市": "newtaipei", "基隆市": "keelung", "桃園市": "taoyuan",
  "新竹市": "hsinchucity", "新竹縣": "hsinchu", "苗栗縣": "miaoli", "臺中市": "taichung", "台中市": "taichung",
  "彰化縣": "changhua", "南投縣": "nantou", "雲林縣": "yunlin", "嘉義市": "chiayicity", "嘉義縣": "chiayi",
  "臺南市": "tainan", "台南市": "tainan", "高雄市": "kaohsiung", "屏東縣": "pingtung", "宜蘭縣": "yilan",
  "花蓮縣": "hualien", "臺東縣": "taitung", "台東縣": "taitung", "澎湖縣": "penghu", "金門縣": "kinmen",
  "連江縣": "lienchiang",
}
SOURCES_CSV = os.path.join(os.path.dirname(os.path.abspath(__file__)), "dtm_sources.csv")


def asset_name(name: str) -> str:
  """索引的「圖資名稱」→ Release / 快取用的 ASCII 檔名"""
  if "schema" in name.lower():
    return "dtm_schema_hdr.zip"
  if "不分幅" in name:
    return "dtm_taiwan_all.zip"
  for k, v in COUNTY_ASCII.items():
    if k in name:
      return f"dtm_{v}.zip"
  return "dtm_" + hashlib.sha1(name.encode()).hexdigest()[:8] + ".zip"
CELL = 20.0


def log(*a):
  print(*a, flush=True)


def read_points(roads_gz: str) -> tuple[np.ndarray, np.ndarray, bytes]:
  data = open(roads_gz, "rb").read()
  raw = gzip.decompress(data)
  h = HEADER.unpack_from(raw, 0)
  n_ways, n_pts = h[3], h[4]
  o = HEADER.size + n_ways * WAY.size
  arr = np.frombuffer(raw, dtype=np.dtype([("lat", "<i4"), ("lon", "<i4"), ("f", "u1")]), count=n_pts, offset=o)
  assert POINT.size == 9
  return arr["lat"] / 1e7, arr["lon"] / 1e7, hashlib.sha256(data).digest()[:4]


# ------------------------------------------------------------------ DTM 讀取
def _parse_asc(text: str):
  hdr = {}
  lines = text.splitlines()
  i = 0
  while i < len(lines) and re.match(r"^[A-Za-z_]+\s", lines[i]):
    k, v = lines[i].split()[:2]
    hdr[k.lower()] = float(v)
    i += 1
  nc, nr, cs = int(hdr["ncols"]), int(hdr["nrows"]), hdr["cellsize"]
  x0 = hdr.get("xllcorner", hdr.get("xllcenter", 0) - cs / 2)
  y0 = hdr.get("yllcorner", hdr.get("yllcenter", 0) - cs / 2)
  nd = hdr.get("nodata_value", -9999)
  z = np.array(" ".join(lines[i:]).split(), dtype=np.float32).reshape(nr, nc)[::-1]  # 由南往北
  z[z == nd] = np.nan
  ys, xs = np.mgrid[0:nr, 0:nc]
  return (x0 + (xs + 0.5) * cs).ravel(), (y0 + (ys + 0.5) * cs).ravel(), z.ravel()


def _parse_xyz(text: str):
  vals = np.array(re.findall(r"-?\d+(?:\.\d+)?", text), dtype=np.float64)
  # 只取每行三個數字的檔：長度須為 3 的倍數
  if len(vals) < 3:
    return None
  vals = vals[: len(vals) // 3 * 3].reshape(-1, 3)
  a, b, h = vals[:, 0], vals[:, 1], vals[:, 2]
  if np.median(a) > 1_000_000:  # 第一欄是 N（TWD97 N 約 2.4e6～2.9e6，E 約 1.5e5～3.6e5）
    a, b = b, a
  ok = (a > E_RANGE[0]) & (a < E_RANGE[1]) & (b > N_RANGE[0]) & (b < N_RANGE[1])
  if ok.sum() < 0.9 * len(a):  # 不是 E N H 格網（例如圖幅說明檔）
    return None
  return a[ok], b[ok], h[ok]


SKIP_EXT = (".hdr", ".xml", ".csv", ".prj", ".pdf", ".doc", ".docx", ".txt.xml", ".aux", ".ovr")
# TWD97 TM2（121 / 119 分帶）合理範圍
E_RANGE, N_RANGE = (50_000.0, 450_000.0), (2_350_000.0, 2_920_000.0)
MAX_CELLS = 25_000_000


def read_grid(name: str, blob: bytes):
  """回傳 (E, N, H) 陣列；不認得的格式回傳 None"""
  if name.lower().endswith(SKIP_EXT):
    return None
  try:
    text = blob.decode("utf-8")
  except UnicodeDecodeError:
    text = blob.decode("cp950", errors="ignore")
  head = text[:200].lower()
  if "ncols" in head:
    return _parse_asc(text)
  # 跳過表頭行（非數字開頭）
  body = "\n".join(l for l in text.splitlines() if l[:1].isdigit() or l[:1] in "-.")
  return _parse_xyz(body)


def iter_dtm_files(paths):
  """(檔名, 原始 zip / 檔案名稱, bytes)，zip 會遞迴展開"""
  for p in paths:
    if p.lower().endswith(".zip"):
      with zipfile.ZipFile(p) as z:
        for info in z.infolist():
          if info.is_dir():
            continue
          blob = z.read(info)
          if info.filename.lower().endswith(".zip"):
            with zipfile.ZipFile(io.BytesIO(blob)) as z2:
              for i2 in z2.infolist():
                if not i2.is_dir():
                  yield i2.filename, os.path.basename(p), z2.read(i2)
          else:
            yield info.filename, os.path.basename(p), blob
    else:
      yield os.path.basename(p), os.path.basename(p), open(p, "rb").read()


# ------------------------------------------------------------------ 取樣
# 各分帶圖幅換回經緯度後應落在的範圍（lat_min, lat_max, lon_min, lon_max）
ZONE_BBOX = {119: [(23.10, 23.85, 119.25, 119.80),   # 澎湖
                   (24.35, 24.55, 118.10, 118.50),   # 金門
                   (25.90, 26.45, 119.85, 120.55)],  # 連江
             121: [(21.85, 25.35, 119.95, 122.05),   # 本島
                   (21.95, 22.15, 121.45, 121.65),   # 蘭嶼
                   (22.60, 22.70, 121.45, 121.52),   # 綠島
                   (25.60, 25.65, 122.05, 122.12)]}  # 彭佳嶼等


def _in_zone(zone, la, lo):
  return any(a <= la <= b and c <= lo <= d for a, b, c, d in ZONE_BBOX[zone])


def sample(lat, lon, ground, files, transformers, inverse=None):
  """把每一份 DTM 檔（一個縣市 / 一幅）做成規則格網，對落在範圍內、還沒有高程的道路點做雙線性內插"""
  proj = {}  # 分帶 → 所有道路點的 TM2（只算一次）
  skipped = {"format": 0, "size": 0, "place": 0}
  for fname, src, blob in files:
    if "schema" in (src + fname).lower():
      continue
    g = read_grid(fname, blob)
    if g is None:
      if not fname.lower().endswith(SKIP_EXT):
        skipped["format"] += 1
      continue
    e, n, h = (np.asarray(x, dtype=np.float64) for x in g)
    ok = np.isfinite(h)
    e, n, h = e[ok], n[ok], h[ok]
    if len(h) == 0:
      continue
    zone = 119 if any(k in src + fname for k in ZONE119) else 121
    e0, n0 = e.min(), n.min()
    ix = np.rint((e - e0) / CELL).astype(np.int64)
    iy = np.rint((n - n0) / CELL).astype(np.int64)
    if (iy.max() + 1) * (ix.max() + 1) > MAX_CELLS:
      skipped["size"] += 1
      log(f"  ::warning::{src}/{fname}：範圍太大（{ix.max() + 1}×{iy.max() + 1} 格），跳過")
      continue
    if inverse is not None:
      la, lo = inverse[zone]((e0 + e.max()) / 2, (n0 + n.max()) / 2)
      if not _in_zone(zone, la, lo):
        skipped["place"] += 1
        if skipped["place"] <= 5:
          log(f"  ::warning::{src}/{fname}：圖幅中心換算後在 {la:.3f}, {lo:.3f}，不在 {zone} 分帶的縣市範圍，跳過")
        continue
    grid = np.full((iy.max() + 1, ix.max() + 1), np.nan, dtype=np.float32)
    grid[iy, ix] = h
    if zone not in proj:
      pe, pn = transformers[zone](lon, lat)
      proj[zone] = (np.asarray(pe), np.asarray(pn))
    pe, pn = proj[zone]
    fx = (pe - e0) / CELL
    fy = (pn - n0) / CELL
    inside = (fx >= 0) & (fy >= 0) & (fx < grid.shape[1] - 1) & (fy < grid.shape[0] - 1) & (ground == NO_GROUND)
    if not inside.any():
      continue
    idx = np.flatnonzero(inside)
    fx, fy = fx[idx], fy[idx]
    x0, y0 = np.floor(fx).astype(np.int64), np.floor(fy).astype(np.int64)
    dx, dy = fx - x0, fy - y0
    z00, z10 = grid[y0, x0], grid[y0, x0 + 1]
    z01, z11 = grid[y0 + 1, x0], grid[y0 + 1, x0 + 1]
    z = z00 * (1 - dx) * (1 - dy) + z10 * dx * (1 - dy) + z01 * (1 - dx) * dy + z11 * dx * dy
    good = np.isfinite(z)
    ground[idx[good]] = np.clip(np.rint(z[good] * 10), -32767, 32767).astype(np.int16)
    if good.any():
      log(f"  {src}/{fname}：{len(h)} 格點，填入 {int(good.sum())} 個道路點")
  if any(skipped.values()):
    log(f"::warning::跳過的 DTM 檔：格式不認得 {skipped['format']}、範圍太大 {skipped['size']}、"
        f"不在該分帶縣市範圍 {skipped['place']}")
  return skipped


def make_transformers():
  from pyproj import Transformer
  out = {}
  for zone, epsg in ((121, 3826), (119, 3825)):
    t = Transformer.from_crs("EPSG:4326", f"EPSG:{epsg}", always_xy=True)
    out[zone] = lambda lo, la, t=t: t.transform(lo, la)
  return out


def make_inverse():
  from pyproj import Transformer
  out = {}
  for zone, epsg in ((121, 3826), (119, 3825)):
    t = Transformer.from_crs(f"EPSG:{epsg}", "EPSG:4326", always_xy=True)
    out[zone] = lambda e, n, t=t: tuple(reversed(t.transform(e, n)))  # → (lat, lon)
  return out


# 2026-12-16（opview-osm）：DTM 檔放在 www.tgos.tw，網址含中文 → 要先 percent-encode（否則 UnicodeEncodeError）。
#   索引第 0 筆是 schema_hdr（欄位說明，不用下載）；最後一筆「不分幅_全台」與各縣市「分幅」重複 → 預設只抓分幅。
#   單檔失敗（403 等）記下來繼續抓下一個，不讓整批中斷。
UA = {"User-Agent": "opview-osm-dtm/1.0"}


def quote_url(url: str) -> str:
  from urllib.parse import quote, urlsplit, urlunsplit
  u = urlsplit(url)
  return urlunsplit((u.scheme, u.netloc, quote(u.path, safe="/%"), quote(u.query, safe="=&%"), u.fragment))


def dtm_index(index_csv: str | None = None) -> list[dict]:
  """index_csv：本機索引（repo 裡的 dtm_sources.csv）；沒給就線上抓 opdadm.moi.gov.tw"""
  if index_csv:
    text = open(index_csv, encoding="utf-8-sig").read()
  else:
    text = urllib.request.urlopen(urllib.request.Request(DTM_INDEX_URL, headers=UA), timeout=60).read().decode("utf-8-sig")
  return list(csv.DictReader(io.StringIO(text)))


def pick_rows(rows: list[dict], whole: bool = False) -> list[dict]:
  """預設：各縣市「分幅」檔；whole=True：只抓「不分幅」全台單檔。schema_hdr 一律不抓"""
  out = []
  for r in rows:
    name = (r.get("圖資名稱") or "").strip()
    if not (r.get("連結網址") or "").strip() or "schema" in name.lower():
      continue
    if ("不分幅" in name) == whole:
      out.append(r)
  return out


def download_all(cache: str, max_files: int = 0, whole: bool = False, index_csv: str | None = None,
                 offline: bool = False) -> list[str]:
  """快取（或從 Release 下載下來的）資料夾已經有的 dtm_<縣市>.zip 直接用，缺的才去 tgos.tw 抓"""
  os.makedirs(cache, exist_ok=True)
  rows = dtm_index(index_csv)
  todo = pick_rows(rows, whole)
  log(f"DTM 索引：{len(rows)} 筆，要抓 {len(todo)} 個（{'不分幅全台' if whole else '各縣市分幅'}）")
  out, failed = [], []
  for r in todo:
    if max_files and len(out) + len(failed) >= max_files:
      break
    name = r["圖資名稱"].strip()
    url = quote_url(r["連結網址"].strip())
    path = os.path.join(cache, asset_name(name))
    if not os.path.exists(path) and offline:
      failed.append(name)
      continue
    if not os.path.exists(path):
      log(f"下載 {name}")
      try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=900) as resp, \
            open(path + ".tmp", "wb") as f:
          while chunk := resp.read(1 << 20):
            f.write(chunk)
        os.replace(path + ".tmp", path)
      except Exception as e:  # noqa: BLE001
        log(f"  ::warning::{name} 下載失敗：{type(e).__name__}: {e}")
        if os.path.exists(path + ".tmp"):
          os.remove(path + ".tmp")
        failed.append(name)
        continue
    log(f"  {name}：{os.path.getsize(path) / 1e6:.1f} MB")
    out.append(path)
  if failed and offline:
    log(f"::warning::Release / 快取缺 {len(failed)} 個（沒去 tgos 抓）：{'、'.join(failed)}")
  elif failed:
    log(f"下載失敗 {len(failed)} 個：{'、'.join(failed)}（缺的縣市道路點不會有地面高程）")
  return out


def main(argv=None) -> int:
  ap = argparse.ArgumentParser(description="tw_roads 道路點地面高程（DTM 20 m）")
  ap.add_argument("--roads", required=True, help="tw_roads.bin.gz")
  ap.add_argument("--dtm-dir", help="DTM zip / 檔案資料夾")
  ap.add_argument("--download", action="store_true", help="從 data.gov.tw 178729 下載")
  ap.add_argument("--cache", default="dtm_cache")
  ap.add_argument("--out", default=None, help="預設與 --roads 同目錄的 tw_roads_ground.bin.gz")
  ap.add_argument("--summary", default=None, help="統計 JSON 輸出路徑（workflow 用）")
  ap.add_argument("--max-files", type=int, default=0, help="只下載前 N 個縣市檔（試抓用，0 = 全部）")
  ap.add_argument("--whole", action="store_true", help="改用「不分幅」全台單檔（不用各縣市）")
  ap.add_argument("--index-csv", default=SOURCES_CSV if os.path.exists(SOURCES_CSV) else None,
                  help="DTM 索引 CSV（預設 repo 的 dtm_sources.csv；給空字串 = 線上抓）")
  ap.add_argument("--offline", action="store_true", help="只用 --cache 裡已有的檔，缺的不去 tgos.tw 抓")
  a = ap.parse_args(argv)

  lat, lon, sha4 = read_points(a.roads)
  ground = np.full(len(lat), NO_GROUND, dtype=np.int16)
  if a.download:
    paths = download_all(a.cache, a.max_files, a.whole, a.index_csv or None, a.offline)
  elif a.dtm_dir:
    paths = sorted(os.path.join(a.dtm_dir, f) for f in os.listdir(a.dtm_dir))
  else:
    ap.error("需要 --dtm-dir 或 --download")
  log(f"道路點 {len(lat)}，DTM 檔 {len(paths)}")
  skipped = sample(lat, lon, ground, iter_dtm_files(paths), make_transformers(), make_inverse())
  known = int((ground != NO_GROUND).sum())
  out = a.out or os.path.join(os.path.dirname(os.path.abspath(a.roads)), "tw_roads_ground.bin.gz")
  raw = b"TWGH" + struct.pack("<HHI", 1, 0, len(lat)) + sha4 + ground.astype("<i2").tobytes()
  with open(out, "wb") as f:
    f.write(gzip.compress(raw, 9, mtime=0))
  log(f"完成：{out}，有高程的點 {known}/{len(lat)}（{known / max(1, len(lat)) * 100:.1f}%）")
  if a.summary:
    import json
    blob = open(out, "rb").read()
    with open(a.summary, "w", encoding="utf-8") as f:
      json.dump({"file": os.path.basename(out), "size": len(blob), "sha256": hashlib.sha256(blob).hexdigest(),
                 "points": int(len(lat)), "known": known, "ratio": round(known / max(1, len(lat)), 4),
                 "roads_sha32": sha4.hex(), "dtm_files": len(paths), "dtm_names": sorted(os.path.basename(p) for p in paths),
                 "skipped": skipped, "source": "data.gov.tw 178729 (20 m DTM)"},
                f, ensure_ascii=False, indent=2)
  return 0 if known > 0 else 1


if __name__ == "__main__":
  sys.exit(main())
