#!/usr/bin/env python3
"""opview 紅綠燈號誌資料產生工具（2026-12-07）

從 OpenStreetMap 台灣圖資抓出所有號誌節點與路口，輸出 opview 用的 tw_signals.bin。

流程：
  1. 下載 Geofabrik 的 taiwan-latest.osm.pbf（已下載且 7 天內就沿用，--force 重新下載）
  2. 第一輪：找號誌節點
       highway=traffic_signals                                  → kind 0（路口號誌）
       highway=traffic_signals + crossing=traffic_signals       → kind 1（行人穿越號誌）
       highway=crossing + crossing=traffic_signals / crossing:signals=yes → kind 1
     號誌的管制方向：traffic_signals:direction 或 direction = forward / backward（相對於道路的繪製方向）
  3. 第二輪：有方向的號誌，找它所在的道路（highway=*，排除人行道等），用前後節點算出道路方位角，
     forward = 道路方向、backward = 反方向 → 存成「這個號誌管的是往哪個方位行駛的車」
     沒有方向標記的號誌 → 不限方向（路口中心點那種畫法，台灣大多是這種）
  4. 路口（2026-12-07 追加）：OSM 沒標號誌的路口也存起來（kind 2），讓 opview 在 OSM 漏標號誌的路口也會辨識燈號
       條件：至少一條三級路以上（trunk / primary / secondary / tertiary）經過，交會的道路有兩條以上不同的路
       （依路名、道路編號判斷），而且有三個以上路臂（只是改路名的接續點不算）；
       25 m 內的路口節點合併成一個，號誌 40 m 內的路口不另外存。國道、匝道沒有平面路口，不算
       --no-junctions 可以只輸出號誌
  5. 輸出：
       tw_signals.bin      opview 讀的二進位檔（格式見 write_bin）
       tw_signals.csv      人工檢查用（lat,lon,kind,bearing）
       tw_signals.geojson  丟進 geojson.io 或 QGIS 看分布
       tw_signals.json     更新資訊（2026-12-07 追加）：OSM 時間、筆數、大小、SHA-256；
                           GitHub Release 自動更新用（opview-osm repo 的 workflow 發佈，App 先讀這個判斷要不要下載）

用法（Windows，見 README_zh-TW.md）：
  python build_tw_signals.py                  # 下載＋產生，輸出在 .\\out
  python build_tw_signals.py --pbf 某檔.pbf    # 用自己的 pbf
  python build_tw_signals.py --force          # 強制重新下載

需要：pip install osmium requests
"""
import argparse
import csv
import datetime
import hashlib
import json
import math
import os
import struct
import sys
import time

PBF_URL = 'https://download.geofabrik.de/asia/taiwan-latest.osm.pbf'
PBF_NAME = 'taiwan-latest.osm.pbf'
MAX_AGE_DAYS = 7

MAGIC = b'TWSG'
VERSION = 1
RECORD = struct.Struct('<iiBBH')   # lat_e7, lon_e7, kind, flags, bearing_cdeg
HEADER = struct.Struct('<4sHHIII')  # magic, version, record_size, count, built_unix, osm_unix
FLAG_BEARING = 1                    # bearing 有效：只管往這個方位（±60°）行駛的車
NO_BEARING = 0xFFFF

KIND_JUNCTION = 2                   # 沒有號誌標記的路口（2026-12-07 追加）
# 路口判定（2026-12-07 追加，取代 TDX 路口）：至少一條「主要道路」經過、兩條以上不同道路、三個以上路臂
JUNCTION_MAJOR = {'trunk', 'primary', 'secondary', 'tertiary'}
JUNCTION_ROADS = JUNCTION_MAJOR | {'unclassified', 'residential', 'living_street'}
JUNCTION_MERGE_M = 25.              # 這個距離內的路口節點合併成一個（雙向分隔道路的路口有好幾個節點）
JUNCTION_NEAR_SIGNAL_M = 40.        # 號誌這個距離內的路口不另外存

# 號誌所在道路：只看車輛會走的道路（人行道、自行車道上的行人號誌不算方向）
CAR_HIGHWAYS = {
  'motorway', 'trunk', 'primary', 'secondary', 'tertiary', 'unclassified', 'residential',
  'motorway_link', 'trunk_link', 'primary_link', 'secondary_link', 'tertiary_link',
  'living_street', 'service', 'road',
}


def log(*a):
  print(*a, flush=True)


def _force_ipv4() -> None:
  """只用 IPv4 連線（2026-12-08：GitHub Actions 的 runner 沒有 IPv6 路由，
  連 download.geofabrik.de 走到 IPv6 位址會 [Errno 101] Network is unreachable）"""
  import socket
  import urllib3.util.connection as uc
  uc.allowed_gai_family = lambda: socket.AF_INET


def download(path: str, force: bool) -> None:
  if os.path.exists(path) and not force:
    age = (time.time() - os.path.getmtime(path)) / 86400
    if age < MAX_AGE_DAYS:
      log(f'沿用已下載的 {path}（{age:.1f} 天前）')
      return
  import requests
  _force_ipv4()
  url = os.environ.get('OSM_PBF_URL') or PBF_URL
  tmp = path + '.part'
  err = None
  for attempt in range(1, 5):                      # 最多 4 次，間隔 30 / 60 / 120 秒
    log(f'下載 {url}（第 {attempt} 次，只用 IPv4）')
    try:
      with requests.get(url, stream=True, timeout=60) as r:
        r.raise_for_status()
        total = int(r.headers.get('content-length', 0))
        done = 0
        last = 0.
        with open(tmp, 'wb') as f:
          for chunk in r.iter_content(1 << 20):
            f.write(chunk)
            done += len(chunk)
            if time.time() - last > 1:
              last = time.time()
              pct = f'{done / total * 100:5.1f}%' if total else ''
              print(f'\r  {done / 1e6:7.1f} MB {pct}', end='', flush=True)
      print()
      if total and done != total:
        raise IOError(f'下載不完整（{done} / {total} bytes）')
      os.replace(tmp, path)
      return
    except Exception as e:  # noqa: BLE001
      err = e
      print()
      log(f'  失敗：{e}')
      if attempt < 4:
        time.sleep(30 * 2 ** (attempt - 1))
  if os.path.exists(path):
    log(f'下載失敗，改用舊的 {path}（{(time.time() - os.path.getmtime(path)) / 86400:.1f} 天前）')
    return
  raise SystemExit(f'下載台灣圖資失敗：{err}')


def signal_kind(tags) -> int | None:
  hw = tags.get('highway')
  crossing = tags.get('crossing')
  if hw == 'traffic_signals':
    return 1 if crossing == 'traffic_signals' else 0
  if hw == 'crossing' and (crossing == 'traffic_signals' or tags.get('crossing:signals') == 'yes'):
    return 1
  return None


def signal_direction(tags) -> str | None:
  d = tags.get('traffic_signals:direction') or tags.get('direction')
  return d if d in ('forward', 'backward') else None


def bearing(lat1, lon1, lat2, lon2) -> float:
  """方位角（度，0 = 北，順時針）"""
  p1, p2 = math.radians(lat1), math.radians(lat2)
  dl = math.radians(lon2 - lon1)
  x = math.sin(dl) * math.cos(p2)
  y = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
  return math.degrees(math.atan2(x, y)) % 360.


def road_identity(tags) -> str:
  """同一條路的識別：路名 → 道路編號 → 道路等級（沒名字的同等級小路視為同一條，避免把分段點當路口）"""
  return tags.get('name') or tags.get('ref') or f"_{tags.get('highway')}"


def cluster(points, radius_m):
  """把 radius_m 內的點合併成一個（取平均）：雙向分隔道路的路口在 OSM 常是 2–4 個節點"""
  cell = radius_m / 111000.
  grid = {}
  out = []
  for lat, lon in points:
    gy, gx = int(lat / cell), int(lon / (cell / max(math.cos(math.radians(lat)), .1)))
    hit = None
    for dy in (-1, 0, 1):
      for dx in (-1, 0, 1):
        for idx in grid.get((gy + dy, gx + dx), ()):
          c = out[idx]
          if dist_m(lat, lon, c[0] / c[2], c[1] / c[2]) < radius_m:
            hit = idx
            break
        if hit is not None:
          break
      if hit is not None:
        break
    if hit is None:
      out.append([lat, lon, 1])
      grid.setdefault((gy, gx), []).append(len(out) - 1)
    else:
      c = out[hit]
      c[0] += lat; c[1] += lon; c[2] += 1
  return [(c[0] / c[2], c[1] / c[2]) for c in out]


def dist_m(lat1, lon1, lat2, lon2) -> float:
  kx = 111320. * math.cos(math.radians((lat1 + lat2) / 2))
  return math.hypot((lon2 - lon1) * kx, (lat2 - lat1) * 110540.)


def collect(pbf: str, junctions: bool = True):
  import osmium

  class Nodes(osmium.SimpleHandler):
    def __init__(self):
      super().__init__()
      self.sig = {}        # id -> [lat, lon, kind, direction, bearing]

    def node(self, n):
      k = signal_kind(n.tags)
      if k is None or not n.location.valid():
        return
      self.sig[n.id] = [n.location.lat, n.location.lon, k, signal_direction(n.tags), None]

  log('第一輪：找號誌節點…')
  t = time.time()
  h1 = Nodes()
  h1.apply_file(pbf)
  directed = {i for i, s in h1.sig.items() if s[3] is not None}
  log(f'  號誌節點 {len(h1.sig)} 個（其中有方向標記 {len(directed)} 個），{time.time() - t:.0f} 秒')

  # 第二輪：主要道路（三級路以上）經過的節點 → 路口候選（只記 id，省記憶體）
  major_nodes = set()
  if junctions:
    class Major(osmium.SimpleHandler):
      def way(self, w):
        if w.tags.get('highway') in JUNCTION_MAJOR:
          for nd in w.nodes:
            major_nodes.add(nd.ref)

    log('第二輪：找主要道路的節點…')
    t = time.time()
    Major().apply_file(pbf)
    log(f'  主要道路節點 {len(major_nodes)} 個，{time.time() - t:.0f} 秒')

  # 第三輪（需要座標）：有方向號誌的道路方位＋路口判定
  jn = {}  # 節點 -> [lat, lon, 第一條路的識別, 是否有第二條不同的路, 路臂數]
  if directed or major_nodes:
    class Ways(osmium.SimpleHandler):
      def __init__(self):
        super().__init__()
        self.found = 0

      def way(self, w):
        hw = w.tags.get('highway')
        if hw not in CAR_HIGHWAYS:
          return
        nodes = w.nodes
        n = len(nodes)
        if directed:
          for i in range(n):
            ref = nodes[i].ref
            if ref not in directed:
              continue
            s = h1.sig[ref]
            if s[4] is not None:
              continue  # 已經從其他道路算過
            a = nodes[i - 1] if i > 0 else nodes[i]
            b = nodes[i + 1] if i < n - 1 else nodes[i]
            if a.ref == b.ref or not (a.location.valid() and b.location.valid()):
              continue
            br = bearing(a.location.lat, a.location.lon, b.location.lat, b.location.lon)
            s[4] = br if s[3] == 'forward' else (br + 180.) % 360.
            self.found += 1
        if major_nodes and hw in JUNCTION_ROADS:
          ident = road_identity(w.tags)
          closed = n > 2 and nodes[0].ref == nodes[n - 1].ref
          for i in range(n):
            nd = nodes[i]
            if nd.ref not in major_nodes or not nd.location.valid():
              continue
            if closed and i == n - 1:
              continue  # 環狀道路的頭尾是同一個節點，只算一次
            arms = 1 if (i == 0 or i == n - 1) and not closed else 2
            e = jn.get(nd.ref)
            if e is None:
              jn[nd.ref] = [nd.location.lat, nd.location.lon, ident, False, arms]
            else:
              if ident != e[2]:
                e[3] = True
              e[4] += arms

    log('第三輪：號誌方位、路口判定…')
    t = time.time()
    h2 = Ways()
    # 需要節點座標：sparse_mem_array 對台灣這種大小的 pbf 足夠，記憶體約 1–2 GB
    h2.apply_file(pbf, locations=True, idx='sparse_mem_array')
    if directed:
      log(f'  算出方位 {h2.found} / {len(directed)} 個')
    log(f'  {time.time() - t:.0f} 秒')

  out = []
  for lat, lon, kind, _d, br in h1.sig.values():
    out.append((lat, lon, kind, br))

  if jn:
    # 路口：兩條以上不同道路、三個以上路臂（只是改路名的接續點只有 2 個路臂，不算）
    raw = [(e[0], e[1]) for e in jn.values() if e[3] and e[4] >= 3]
    merged = cluster(raw, JUNCTION_MERGE_M)
    # 號誌附近的路口不另外存（號誌已經涵蓋）
    sig_pts = cluster([(r[0], r[1]) for r in out], 1.)
    grid = {}
    cell = JUNCTION_NEAR_SIGNAL_M / 111000.
    lon_cell = cell / math.cos(math.radians(23.5))  # 經度方向的格寬要依緯度放大（台灣約 23.5°N）
    for lat, lon in sig_pts:
      grid.setdefault((int(lat / cell), int(lon / lon_cell)), []).append((lat, lon))
    kept = 0
    for lat, lon in merged:
      gy, gx = int(lat / cell), int(lon / lon_cell)
      near = any(dist_m(lat, lon, a, b) < JUNCTION_NEAR_SIGNAL_M
                 for dy in (-1, 0, 1) for dx in (-1, 0, 1) for a, b in grid.get((gy + dy, gx + dx), ()))
      if not near:
        out.append((lat, lon, KIND_JUNCTION, None))
        kept += 1
    log(f'  路口 {len(raw)} 個節點 → 合併 {len(merged)} 個 → 扣掉號誌附近 {JUNCTION_NEAR_SIGNAL_M:.0f} m 內的，存 {kept} 個')

  out.sort(key=lambda r: (r[0], r[1]))   # 依緯度排序：手機端用二分搜尋找附近的號誌
  return out


def add_extras(rows, path=None):
  """2026-12-22：加入政府資料補充號誌（extra_signals.csv；說明見 extra_signals.py）→ (rows, 實際加入的補充點, 統計)"""
  from extra_signals import EXTRA_CSV, Near, filter_extras, load_extras
  extras = load_extras(path or EXTRA_CSV)
  keep, n_osm, n_dup = filter_extras(extras, [(r[0], r[1]) for r in rows if r[2] in (0, 1)])
  near = Near(JUNCTION_NEAR_SIGNAL_M + 5)
  for e in keep:
    near.add(e[0], e[1])
  n0 = len(rows)
  rows = [r for r in rows if r[2] != KIND_JUNCTION or next(near.find(r[0], r[1], JUNCTION_NEAR_SIGNAL_M), None) is None]
  dropped = n0 - len(rows)
  rows += [(e[0], e[1], 0, None) for e in keep]
  rows.sort(key=lambda r: (r[0], r[1]))
  by = {}
  for e in keep:
    by[e[4]] = by.get(e[4], 0) + 1
  log(f'補充號誌：{len(extras)} 筆 → 加入 {len(keep)}（OSM 已有 {n_osm}、重複 {n_dup}），取代無號誌路口 {dropped} 個')
  return rows, keep, {'listed': len(extras), 'added': len(keep), 'in_osm': n_osm, 'duplicate': n_dup, 'sources': by}


def write_bin(path: str, rows, osm_unix: int) -> None:
  """tw_signals.bin（little-endian）
  header 20 bytes：magic 'TWSG'、version u16 = 1、record_size u16 = 12、count u32、產生時間 u32、OSM 檔時間 u32
  每筆 12 bytes：lat×1e7 i32、lon×1e7 i32、kind u8（0 路口號誌 / 1 行人穿越號誌 / 2 沒有號誌標記的路口）、
                 flags u8（bit0 = bearing 有效）、
                 bearing u16（度 ×100；0xFFFF = 不限方向）
  依緯度由小到大排序"""
  with open(path, 'wb') as f:
    f.write(HEADER.pack(MAGIC, VERSION, RECORD.size, len(rows), int(time.time()), osm_unix))
    for lat, lon, kind, br in rows:
      flags = FLAG_BEARING if br is not None else 0
      f.write(RECORD.pack(round(lat * 1e7), round(lon * 1e7), kind, flags,
                          NO_BEARING if br is None else round(br * 100) % 36000))


def read_bin(path: str):
  """自我檢查用：讀回 tw_signals.bin"""
  with open(path, 'rb') as f:
    data = f.read()
  magic, ver, rsize, count, built, osm = HEADER.unpack_from(data, 0)
  assert magic == MAGIC and ver == VERSION and rsize == RECORD.size, 'bad header'
  assert len(data) == HEADER.size + count * rsize, 'bad length'
  rows = []
  for i in range(count):
    la, lo, k, fl, br = RECORD.unpack_from(data, HEADER.size + i * rsize)
    rows.append((la / 1e7, lo / 1e7, k, br / 100 if fl & FLAG_BEARING else None))
  return rows, built, osm


def pbf_time(pbf: str) -> int:
  """OSM 資料時間（unix）：pbf 檔頭的 osmosis_replication_timestamp（Geofabrik 有）；沒有就用檔案修改時間"""
  try:
    import osmium
    h = osmium.io.Reader(pbf, osmium.osm.osm_entity_bits.NOTHING).header()
    ts = h.get('osmosis_replication_timestamp') or h.get('o5m_timestamp') or h.get('timestamp')   # 備援來源是 o5m
    if ts:
      return int(datetime.datetime.fromisoformat(ts.replace('Z', '+00:00')).timestamp())
  except Exception as e:  # noqa: BLE001
    log(f'讀 pbf 檔頭時間失敗，改用檔案時間：{e}')
  return int(os.path.getmtime(pbf))


def write_manifest(path: str, bin_path: str, rows, osm_unix: int, built_unix: int, roads: dict | None = None,
                   extra: dict | None = None) -> dict:
  """tw_signals.json：opview 自動更新用（App 端 lib/services/osm/osm_update.dart 驗證這些欄位）"""
  data = open(bin_path, 'rb').read()
  iso = lambda t: datetime.datetime.fromtimestamp(t, datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
  m = {
    'format': VERSION,
    'osm_time': osm_unix, 'osm_date': iso(osm_unix),
    'built_time': built_unix, 'built_date': iso(built_unix),
    'count': len(rows),
    'signals': sum(1 for r in rows if r[2] == 0),
    'crossings': sum(1 for r in rows if r[2] == 1),
    'junctions': sum(1 for r in rows if r[2] == KIND_JUNCTION),
    'size': len(data),
    'sha256': hashlib.sha256(data).hexdigest(),
    'source': os.environ.get('OSM_SOURCE') or PBF_URL,
    'license': 'ODbL 1.0 — © OpenStreetMap contributors (https://www.openstreetmap.org/copyright)',
  }
  if roads is not None:
    m['roads'] = roads   # 2026-12-08：tw_roads.bin.gz（build_tw_roads.py；opview OSM 號誌 → 動態實驗模式）
  if extra is not None:
    m['extra'] = extra   # 2026-12-22：政府資料補充號誌的統計（App 不讀）
  with open(path, 'w', encoding='utf-8') as f:
    json.dump(m, f, ensure_ascii=False, indent=2)
  return m


def write_preview(base: str, rows) -> None:
  with open(base + '.csv', 'w', newline='', encoding='utf-8') as f:
    w = csv.writer(f)
    w.writerow(['lat', 'lon', 'kind', 'bearing'])
    for lat, lon, k, br in rows:
      w.writerow([f'{lat:.7f}', f'{lon:.7f}', k, '' if br is None else f'{br:.1f}'])
  feats = [{'type': 'Feature', 'geometry': {'type': 'Point', 'coordinates': [round(lon, 7), round(lat, 7)]},
            'properties': {'kind': {0: '路口號誌', 1: '行人穿越號誌'}.get(k, '路口（無號誌標記）'),
                           **({'bearing': round(br, 1)} if br is not None else {})}}
           for lat, lon, k, br in rows]
  with open(base + '.geojson', 'w', encoding='utf-8') as f:
    json.dump({'type': 'FeatureCollection', 'features': feats}, f, ensure_ascii=False)


def main(argv=None) -> int:
  ap = argparse.ArgumentParser(description='產生 opview 紅綠燈號誌資料 tw_signals.bin')
  ap.add_argument('--pbf', help='使用指定的 .osm.pbf / .osm 檔（不下載）')
  ap.add_argument('--out', default='out', help='輸出資料夾（預設 .\\out）')
  ap.add_argument('--force', action='store_true', help='強制重新下載 pbf')
  ap.add_argument('--no-junctions', action='store_true', help='只輸出號誌，不輸出沒有號誌標記的路口')
  ap.add_argument('--no-roads', action='store_true', help='不產生道路資料 tw_roads.bin.gz（動態實驗模式用）')
  ap.add_argument('--no-extra', action='store_true', help='不加入政府資料補充號誌 extra_signals.csv')
  a = ap.parse_args(argv)

  os.makedirs(a.out, exist_ok=True)
  pbf = a.pbf
  if pbf is None:
    pbf = os.path.join(a.out, PBF_NAME)
    download(pbf, a.force)
  if not os.path.exists(pbf):
    log(f'找不到 {pbf}')
    return 1
  osm_unix = pbf_time(pbf)

  rows = collect(pbf, junctions=not a.no_junctions)
  if not rows:
    log('沒有找到任何號誌或路口，檢查 pbf 是否正確')
    return 1
  extras, extra_info = [], None
  if not a.no_extra:
    rows, extras, extra_info = add_extras(rows)
  path = os.path.join(a.out, 'tw_signals.bin')
  write_bin(path, rows, osm_unix)
  back, built_unix, _ = read_bin(path)
  assert len(back) == len(rows)
  roads = None
  if not a.no_roads:
    from build_tw_roads import build_roads
    roads = build_roads(pbf, a.out, osm_unix, extras)
  write_manifest(os.path.join(a.out, 'tw_signals.json'), path, rows, osm_unix, built_unix, roads, extra_info)
  write_preview(os.path.join(a.out, 'tw_signals'), back)

  n_sig = sum(1 for r in rows if r[2] == 0)
  n_cross = sum(1 for r in rows if r[2] == 1)
  n_jct = sum(1 for r in rows if r[2] == KIND_JUNCTION)
  n_br = sum(1 for r in rows if r[3] is not None)
  log(f'完成：號誌 {n_sig + n_cross} 個（路口 {n_sig}、行人穿越 {n_cross}、有方向 {n_br}），沒有號誌標記的路口 {n_jct} 個')
  log(f'  {path}（{os.path.getsize(path) / 1024:.0f} KB）、tw_signals.json（GitHub 自動更新用）')
  log('  複製到 opview 專案的 assets/osm/tw_signals.bin 後重新編譯 APK；')
  log('  或放到手機 Android/data/org.dragonpilot.opview/files/tw_signals.bin（不用重新編譯，App 優先讀這個）')
  if roads is not None:
    log('  道路資料 tw_roads.bin.gz（動態實驗模式用）同樣放到 Android/data/org.dragonpilot.opview/files/，'
        '或 assets/osm/tw_roads.bin.gz')
  return 0


if __name__ == '__main__':
  sys.exit(main())
