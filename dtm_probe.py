#!/usr/bin/env python3
"""DTM 試抓（2026-12-16）：確認 GitHub Actions 抓不抓得到內政部 20 m DTM（data.gov.tw 178729），以及檔案格式讀不讀得懂

只做檢查、不產生任何發佈檔：
  1. 下載索引 CSV，列出每個縣市檔的名稱、類型、坐標系統、年度、網址
  2. 對每個網址送 HEAD 取檔案大小（取不到就顯示 ?）
  3. 實際下載前 N 個（--download，預設 1），列出 zip 內容、每個檔前 300 bytes
  4. 用 build_tw_ground.read_grid 試讀：格點數、E / N / H 範圍、推測 TM2 分帶；讀不懂就明講
結束碼：索引抓不到 = 2；下載的檔一個都讀不懂 = 3；一個都下載不到 = 4；其餘 0
"""
from __future__ import annotations

import argparse
import csv
import io
import os
import sys
import urllib.request
import zipfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from build_tw_ground import DTM_INDEX_URL, UA, ZONE119, download_all, quote_url, read_grid  # noqa: E402


def head_size(url: str) -> str:
  try:
    req = urllib.request.Request(quote_url(url), headers=UA, method="HEAD")
    with urllib.request.urlopen(req, timeout=60) as r:
      n = r.headers.get("Content-Length")
      return f"{int(n) / 1e6:.1f} MB" if n else "?"
  except Exception as e:  # noqa: BLE001
    return f"?（{type(e).__name__}: {e}）"


def main() -> int:
  ap = argparse.ArgumentParser()
  ap.add_argument("--download", type=int, default=1, help="實際下載前 N 個縣市檔")
  ap.add_argument("--cache", default="dtm_cache")
  ap.add_argument("--local", default=None, help="不連 tgos：直接檢查這個資料夾裡的 dtm_*.zip（從 Release 下載的）")
  a = ap.parse_args()

  if a.local:
    paths = sorted(os.path.join(a.local, f) for f in os.listdir(a.local) if f.lower().endswith(".zip"))
    print(f"本機檔 {len(paths)} 個：{[os.path.basename(p) for p in paths]}")
    if not paths:
      print("::error::資料夾裡沒有 zip（Release 還沒上傳？）")
      return 4
    return check_files(paths)

  print(f"索引：{DTM_INDEX_URL}", flush=True)
  try:
    text = urllib.request.urlopen(urllib.request.Request(DTM_INDEX_URL, headers=UA), timeout=60).read().decode("utf-8-sig")
  except Exception as e:  # noqa: BLE001
    print(f"::error::DTM 索引抓不到：{type(e).__name__}: {e}")
    return 2
  rows = list(csv.DictReader(io.StringIO(text)))
  print(f"索引欄位：{list(rows[0].keys()) if rows else '（空）'}")
  print(f"共 {len(rows)} 筆")
  for i, r in enumerate(rows):
    url = (r.get("連結網址") or "").strip()
    print(f"  [{i}] {r.get('圖資名稱')}｜{r.get('圖資類型')}｜{r.get('圖資坐標系統')}｜{r.get('年度')}｜"
          f"{head_size(url) if url else '沒有網址'}｜{url}", flush=True)

  if a.download <= 0:
    return 0
  paths = download_all(a.cache, a.download)
  if not paths:
    print("::error::DTM 檔一個都下載不到（看上面每個檔的錯誤）")
    return 4
  return check_files(paths)


def check_files(paths) -> int:
  readable = 0
  for p in paths:
    print(f"\n== {os.path.basename(p)}（{os.path.getsize(p) / 1e6:.1f} MB）")
    if not zipfile.is_zipfile(p):
      print(f"  不是 zip，前 300 bytes：{open(p, 'rb').read(300)!r}")
      continue
    with zipfile.ZipFile(p) as z:
      for info in z.infolist():
        print(f"  {info.filename}  {info.file_size / 1e6:.1f} MB")
      for info in z.infolist():
        if info.is_dir() or "schema" in info.filename.lower():
          continue
        blob = z.read(info)
        print(f"\n  -- {info.filename} 前 300 bytes：{blob[:300]!r}")
        if info.filename.lower().endswith(".zip"):
          print("     （內層 zip，build_tw_ground 會遞迴展開）")
          continue
        g = read_grid(info.filename, blob)
        if g is None:
          print("     ::warning::read_grid 讀不懂這個格式（需要依 schema_hdr 補讀取函式）")
          continue
        e, n, h = g
        if len(h) == 0:
          print("     ::warning::讀到 0 個格點")
          continue
        zone = 119 if any(k in os.path.basename(p) + info.filename for k in ZONE119) else 121
        print(f"     OK：{len(h)} 格點，E {e.min():.0f}～{e.max():.0f}、N {n.min():.0f}～{n.max():.0f}、"
              f"H {float(h[h == h].min()):.1f}～{float(h[h == h].max()):.1f} m，TM2 {zone} 分帶")
        readable += 1
  print(f"\n讀得懂的檔：{readable}")
  if readable == 0:
    print("::error::下載的 DTM 檔一個都讀不懂")
    return 3
  return 0


if __name__ == "__main__":
  sys.exit(main())
