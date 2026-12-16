#!/usr/bin/env python3
"""opview-osm 測速照相資料（2026-12-16）：每天由 GitHub Actions 自動產生 tw_cameras.json.gz

取自 osm_mapd scripts/build_speed_cameras.py（Author: Candy）的資料來源與解析，輸出改成 opview 用的單一檔：
  1. 警政署「測速執法設置點」：政府資料開放平臺資料集 7320。
     先打 data.gov.tw API（https://data.gov.tw/api/v2/rest/dataset/7320）取最新 CSV 網址，
     資源網址換了也不會失效；解析用 npa_parse.py（方向、分向速限、區間測速、座標錯誤檢查）。
  2. OpenStreetMap highway=speed_camera（Overpass API，台澎金馬範圍），補官方沒有的點。
  3. 35 m 內已有警政署點位的 OSM 點不收（官方優先）。
  4. Overpass 全部失敗時（2026-12-16 兩台都故障過）：--prev-cameras 給上一版 tw_cameras.json.gz，沿用裡面的 OSM 點，
     不會發佈少了 OSM 點的版本；summary 的 osm_from 標 overpass / previous / none。

輸出（--out 目錄）：
  tw_cameras.json.gz  {"schema":1,"generated_at","npa_source","npa_rows","npa_kept","npa_dropped","osm","cameras":[...]}
    每筆 camera：id, lat, lon, limit_kph（0 = 未知）, bearing_deg（行進方位角，-1 = 雙向 / 未知）,
                 type（1 定點、2 區間）, source（tw_npa / osm）, road（地址或 OSM 名稱）, section_len_m,
                 redlight（兼闖紅燈）, freeway（國道 / 快速道路）, dest_text（方向只寫地名，待吸附道路判定）
  tw_cameras.geojson   給人看（GitHub 可直接開地圖）
  tw_cameras_summary.json  統計（workflow 檢查、寫 Release 說明用；含 tw_cameras.json.gz 的 sha256）
  npa_dropped.csv      座標錯誤沒收的警政署點（行號、縣市、地址、原因）

--probe：只檢查來源（API 回應、資源清單、CSV 大小、前幾行、解析筆數），不寫任何檔。
結束碼：0 正常；2 警政署抓不到；3 筆數太少（< --min-npa）
"""
from __future__ import annotations

import argparse
import csv
import datetime
import gzip
import hashlib
import json
import math
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from npa_parse import flag_anomalies, load_npa_csv  # noqa: E402

NPA_DATASET_API = "https://data.gov.tw/api/v2/rest/dataset/7320"
OVERPASS_URLS = ("https://overpass-api.de/api/interpreter", "https://overpass.kumi.systems/api/interpreter",
                 "https://overpass.private.coffee/api/interpreter")
OVERPASS_ROUNDS = 2         # 每台都失敗就等一下再整輪重試
OVERPASS_WAIT_S = 60
TW_BBOX = (21.85, 118.10, 26.45, 122.10)  # 與 npa_parse.TW_BBOX 相同（lat_min, lon_min, lat_max, lon_max）
UA = {"User-Agent": "opview-osm-cameras/1.0"}
DEDUPE_M = 35.0
SERIOUS_FLAGS = ("座標超出", "里程與座標")


def log(*a):
  print(*a, flush=True)


def haversine_m(lat1, lon1, lat2, lon2):
  r = 6371008.8
  p1, p2 = math.radians(lat1), math.radians(lat2)
  dp, dl = p2 - p1, math.radians(lon2 - lon1)
  a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
  return 2 * r * math.asin(min(1.0, math.sqrt(a)))


def quote_url(url: str) -> str:
  u = urllib.parse.urlsplit(url)
  return urllib.parse.urlunsplit((u.scheme, u.netloc, urllib.parse.quote(u.path, safe="/%"),
                                  urllib.parse.quote(u.query, safe="=&%"), u.fragment))


def http_get(url: str, timeout: int = 60, data: bytes | None = None) -> bytes:
  req = urllib.request.Request(quote_url(url), headers=UA, data=data)
  with urllib.request.urlopen(req, timeout=timeout) as r:
    return r.read()


# ------------------------------------------------------------------ 警政署
def npa_csv_urls(verbose: bool = False) -> list[str]:
  """data.gov.tw API → 資源清單裡的 CSV 下載網址（可能有多個，依序試）"""
  meta = json.loads(http_get(NPA_DATASET_API, 30).decode("utf-8"))
  res = meta.get("result") or {}
  dists = res.get("distribution") or []
  if verbose:
    log(f"資料集：{res.get('title')}｜更新頻率：{res.get('updateFrequency')}｜資源 {len(dists)} 個")
    for d in dists:
      log(f"  {d.get('resourceFormat')}｜{d.get('resourceDescription')}｜{d.get('resourceModifiedDate')}｜{d.get('resourceDownloadUrl')}")
  urls = [d.get("resourceDownloadUrl") for d in dists
          if (d.get("resourceFormat") or "").upper() == "CSV" and d.get("resourceDownloadUrl")]
  if not urls:
    raise RuntimeError("data.gov.tw 7320 的資源清單裡沒有 CSV")
  return urls


def decode_csv(raw: bytes) -> str:
  for enc in ("utf-8-sig", "cp950"):
    try:
      return raw.decode(enc).lstrip("﻿")
    except UnicodeDecodeError:
      pass
  raise RuntimeError("CSV 編碼不是 UTF-8 也不是 Big5")


def download_npa(dest: str, verbose: bool = False) -> str:
  last = None
  for url in npa_csv_urls(verbose):
    try:
      raw = http_get(url, 60)
      text = decode_csv(raw)
      if "Latitude" not in text[:500]:
        raise RuntimeError(f"欄位不對（開頭：{text[:120]!r}）")
      with open(dest, "w", encoding="utf-8-sig", newline="") as f:
        f.write(text)
      log(f"警政署 CSV：{len(raw) / 1e3:.0f} KB ← {url}")
      return url
    except Exception as e:  # noqa: BLE001
      log(f"::warning::{url} 失敗：{type(e).__name__}: {e}")
      last = e
  raise RuntimeError(f"警政署 CSV 全部失敗：{last}")


def serious(r: dict) -> bool:
  if any(k in f for f in r["flags"] for k in SERIOUS_FLAGS):
    return True
  outl = [f for f in r["flags"] if "中位點" in f]
  return len(outl) >= 2 or any("鄉鎮" in f for f in outl)


# 2026-12-16 v2（opview 用實際資料驗證時發現）：原本抓「所有帶 K / 公的數字」取前兩個，
#   「台61線177至168.1公里(…20公噸以上…)」變成 |20 − 168.1| = 148.1 km；「8.5-13.7K」前一個沒單位抓不到 → 0。
#   改成找第一個「里程 至 / - / ～ 里程」，兩端至少一端有 K / 公里；終點前可以有地名和路線（「至蘇澳鎮台9線108k」）
_KM = r"(\d+(?:\.\d+)?)\s*([Kk]|公里)?(?:\s*\+\s*(\d+)\s*m?)?"
_RANGE_RE = re.compile(_KM + r"[^\d]{0,3}?\s*(?:至|-|－|~|～|到)\s*(?:[^\d]{0,8}?(?:\d+線)?)?" + _KM)
MAX_SECTION_M = 30000.0


def section_len_m(address: str) -> float:
  for m in _RANGE_RE.finditer(address):
    a1, u1, p1, a2, u2, p2 = m.groups()
    if not (u1 or u2):
      continue
    v1 = float(a1) + (float(p1) / 1000 if p1 else 0)
    v2 = float(a2) + (float(p2) / 1000 if p2 else 0)
    d = round(abs(v2 - v1) * 1000, 1)
    return d if 0 < d <= MAX_SECTION_M else 0.0
  return 0.0


def npa_cameras(csv_path: str, dropped_csv: str | None):
  rows = flag_anomalies(load_npa_csv(csv_path))
  cams, dropped = [], []
  for r in rows:
    if serious(r):
      dropped.append(r)
      continue
    if r["limit_by_heading"]:
      dirs = list(r["limit_by_heading"].items())
    elif r["headings"]:
      dirs = [(h, r["limit"]) for h in r["headings"]]
    else:
      dirs = [(-1.0, r["limit"])]
    uid = f"npa_{r['id']:08x}"
    for k, (brg, lim) in enumerate(dirs):
      cams.append({
        "id": uid if len(dirs) == 1 else f"{uid}_{k}",
        "lat": round(r["lat"], 6), "lon": round(r["lon"], 6),
        "limit_kph": int(lim or 0), "bearing_deg": float(brg),
        "type": 2 if r["section"] else 1, "source": "tw_npa", "road": r["address"],
        "section_len_m": section_len_m(r["address"]) if r["section"] else 0.0,
        "redlight": bool(r["redlight"]), "freeway": bool(r["freeway"]),
        "dest_text": r["dest_text"],
      })
  if dropped_csv:
    with open(dropped_csv, "w", encoding="utf-8-sig", newline="") as f:
      w = csv.writer(f)
      w.writerow(["行號", "縣市", "地址", "拍攝方向", "緯度", "經度", "原因"])
      for r in dropped:
        w.writerow([r["line"], r["city"], r["address"], r["direct"], r["lat"], r["lon"], "；".join(r["flags"])])
  return cams, len(rows), len(dropped)


# ------------------------------------------------------------------ OSM
def osm_cameras() -> list[dict]:
  s, w, n, e = TW_BBOX
  q = f'[out:json][timeout:90];node["highway"="speed_camera"]({s},{w},{n},{e});out body;'
  data = urllib.parse.urlencode({"data": q}).encode()
  last = None
  payload = None
  for rnd in range(OVERPASS_ROUNDS):
    if rnd:
      log(f"Overpass 全部失敗，{OVERPASS_WAIT_S} 秒後重試")
      time.sleep(OVERPASS_WAIT_S)
    for url in OVERPASS_URLS:
      try:
        payload = json.loads(http_get(url, 120, data).decode("utf-8"))
        if not isinstance(payload, dict) or "elements" not in payload:
          raise ValueError("回應沒有 elements")
        break
      except Exception as ex:  # noqa: BLE001
        log(f"::warning::Overpass {url} 失敗：{type(ex).__name__}: {ex}")
        last = ex
        payload = None
    if payload is not None:
      break
  if payload is None:
    raise RuntimeError(f"Overpass 全部失敗：{last}")
  out = []
  for el in payload.get("elements", []):
    if el.get("lat") is None:
      continue
    tags = el.get("tags", {})
    m = re.search(r"(\d+)", tags.get("maxspeed", ""))
    brg = -1.0
    dm = re.search(r"(\d+(?:\.\d+)?)", tags.get("direction", ""))
    if dm:
      brg = float(dm.group(1)) % 360.0
    out.append({
      "id": f"osm_{el['id']}", "lat": round(float(el["lat"]), 6), "lon": round(float(el["lon"]), 6),
      "limit_kph": int(m.group(1)) if m else 0, "bearing_deg": brg, "type": 1, "source": "osm",
      "road": tags.get("name", ""), "section_len_m": 0.0, "redlight": False, "freeway": False, "dest_text": "",
    })
  return out


def previous_osm(path: str | None) -> list[dict]:
  """上一版 tw_cameras.json.gz 裡 source=osm 的點（Overpass 抓不到時沿用）；讀不到 = []"""
  if not path or not os.path.exists(path):
    return []
  try:
    doc = json.loads(gzip.decompress(open(path, "rb").read()).decode("utf-8"))
  except Exception as ex:  # noqa: BLE001
    log(f"::warning::上一版 {path} 讀不到：{type(ex).__name__}: {ex}")
    return []
  return [c for c in doc.get("cameras", []) if c.get("source") == "osm"]


def dedupe(primary: list[dict], secondary: list[dict]) -> list[dict]:
  """35 m 內已有官方點就不收 OSM 點；用 0.001° 網格加速"""
  grid: dict[tuple[int, int], list[dict]] = {}
  for c in primary:
    grid.setdefault((int(c["lat"] * 1000), int(c["lon"] * 1000)), []).append(c)
  out = list(primary)
  for c in secondary:
    gy, gx = int(c["lat"] * 1000), int(c["lon"] * 1000)
    near = (p for dy in (-1, 0, 1) for dx in (-1, 0, 1) for p in grid.get((gy + dy, gx + dx), ()))
    if not any(haversine_m(c["lat"], c["lon"], p["lat"], p["lon"]) <= DEDUPE_M for p in near):
      out.append(c)
  return out


# ------------------------------------------------------------------ main
def main(argv=None) -> int:
  ap = argparse.ArgumentParser(description="opview 測速照相資料 tw_cameras.json.gz")
  ap.add_argument("--out", default="out")
  ap.add_argument("--npa-csv", default=None, help="本機警政署 CSV（不給就從 data.gov.tw 7320 自動下載）")
  ap.add_argument("--no-osm", action="store_true", help="不抓 OSM 測速點")
  ap.add_argument("--prev-cameras", default=None, help="上一版 tw_cameras.json.gz；Overpass 全部失敗時沿用它的 OSM 點")
  ap.add_argument("--min-npa", type=int, default=1000, help="警政署收錄點數少於這個就當失敗（避免壞資料蓋掉好的）")
  ap.add_argument("--probe", action="store_true", help="只檢查來源，不寫檔")
  a = ap.parse_args(argv)
  os.makedirs(a.out, exist_ok=True)

  src = a.npa_csv or "(local)"
  csv_path = a.npa_csv
  if csv_path is None:
    csv_path = os.path.join(a.out, "NPA_TD1.csv")
    try:
      src = download_npa(csv_path, verbose=True)
    except Exception as e:  # noqa: BLE001
      log(f"::error::警政署資料抓不到：{type(e).__name__}: {e}")
      return 2
  if a.probe:
    with open(csv_path, encoding="utf-8-sig") as f:
      for i, line in enumerate(f):
        if i >= 4:
          break
        log(f"  {line.rstrip()}")

  npa, n_rows, n_drop = npa_cameras(csv_path, None if a.probe else os.path.join(a.out, "npa_dropped.csv"))
  n_kept = n_rows - n_drop
  log(f"警政署 {n_rows} 筆 → 收錄 {n_kept} 個點位（{len(npa)} 筆方向），座標錯誤不收 {n_drop} 筆")
  stats = {
    "section": sum(c["type"] == 2 for c in npa), "bidir": sum(c["bearing_deg"] < 0 for c in npa),
    "redlight": sum(c["redlight"] for c in npa), "freeway": sum(c["freeway"] for c in npa),
    "dest_text": sum(bool(c["dest_text"]) for c in npa), "no_limit": sum(c["limit_kph"] == 0 for c in npa),
  }
  log(f"  區間 {stats['section']}、雙向/未知方向 {stats['bidir']}（其中只寫地名 {stats['dest_text']}）、"
      f"兼闖紅燈 {stats['redlight']}、國道/快速道路 {stats['freeway']}、沒有速限 {stats['no_limit']}")

  osm: list[dict] = []
  osm_from = "none"
  if not a.no_osm:
    try:
      osm = osm_cameras()
      osm_from = "overpass"
    except Exception as e:  # noqa: BLE001
      osm = previous_osm(a.prev_cameras)
      if osm:
        osm_from = "previous"
        log(f"::warning::OSM 測速點抓不到（{e}）→ 沿用上一版的 {len(osm)} 個 OSM 點")
      else:
        log(f"::warning::OSM 測速點抓不到，上一版也沒有 OSM 點（只用警政署）：{e}")
  merged = dedupe(npa, osm)
  osm_added = len(merged) - len(npa)
  log(f"OSM {len(osm)} 個，35 m 內已有官方點的不收 → 加入 {osm_added} 個；合計 {len(merged)} 筆")

  if n_kept < a.min_npa:
    log(f"::error::警政署收錄只有 {n_kept} 個點位（< {a.min_npa}），不正常")
    return 3
  if a.probe:
    return 0

  now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
  doc = {"schema": 1, "generated_at": now, "npa_source": src, "npa_rows": n_rows, "npa_kept": n_kept,
         "npa_dropped": n_drop, "osm": osm_added, "cameras": merged}
  raw = json.dumps(doc, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
  gz_path = os.path.join(a.out, "tw_cameras.json.gz")
  with open(gz_path, "wb") as f:
    f.write(gzip.compress(raw, 9, mtime=0))
  # 內容雜湊（不含 generated_at）：資料沒變就不用重新發佈
  content_sha = hashlib.sha256(json.dumps(merged, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
  blob = open(gz_path, "rb").read()
  geo = {"type": "FeatureCollection", "features": [
    {"type": "Feature", "geometry": {"type": "Point", "coordinates": [c["lon"], c["lat"]]},
     "properties": {k: v for k, v in c.items() if k not in ("lat", "lon")}} for c in merged]}
  with open(os.path.join(a.out, "tw_cameras.geojson"), "w", encoding="utf-8") as f:
    json.dump(geo, f, ensure_ascii=False, separators=(",", ":"))
  summary = {"file": "tw_cameras.json.gz", "size": len(blob), "sha256": hashlib.sha256(blob).hexdigest(),
             "content_sha256": content_sha, "generated_at": now, "cameras": len(merged), "npa_rows": n_rows,
             "npa_kept": n_kept, "npa_dropped": n_drop, "osm": osm_added, "osm_from": osm_from, **stats}
  with open(os.path.join(a.out, "tw_cameras_summary.json"), "w", encoding="utf-8") as f:
    json.dump(summary, f, ensure_ascii=False, indent=2)
  log(f"完成：{gz_path}（{len(blob) / 1e3:.0f} KB）")
  return 0


if __name__ == "__main__":
  sys.exit(main())
