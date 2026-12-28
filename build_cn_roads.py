#!/usr/bin/env python3
"""製作中國大陸的道路／路口節點資料（opview 用）。全部 31 省用 4 核心約 13 分鐘。

GitHub 上由 .github/workflows/cn_roads.yml 執行並發佈到固定的 Release「cn-roads」。

需要：python3 -m pip install numpy pyarrow shapely scipy

資料來源：Overture Maps Foundation 每月發佈的 transportation、base、divisions（AWS 公開資料，不需要帳號），
         道路、號誌、省界都來自 OpenStreetMap（ODbL 1.0，© OpenStreetMap contributors）。坐標是 WGS-84。
為什麼不用 Geofabrik：中國大陸只有整個國家一個檔，要把全部道路放進記憶體才切得開；Overture 可以依位置只讀需要的部分。

  build_cn_roads.py regions                     → 印出地區 id（cn_regions.json）
  build_cn_roads.py build [地區 id …] [--out out] [--work work] [--jobs 4]
                                             → out/<id>-<日期>-<檢查碼>.opj 與 out/roads.json（不給 id = 全部）
  build_cn_roads.py latest                      → 印出 Overture 最新一版（排程用來判斷有沒有新版）
  build_cn_roads.py check out                   → 發佈前檢查（筆數、檢查碼、讀得回來）
  build_cn_roads.py bbox 西 南 東 北 --out x.opj → 只做一個範圍（測試、比對用）

做法：
  1. 讀 Overture 的線段與號誌點，依 2° 的區塊分開存（[fetch]）
  2. 每個區塊：找路口、合併路口中心、對應號誌，再切成 0.5° 的格子（[build_block]）
     格子四周多留 [MARGIN_M] 2 公里，車子在格子邊緣時前方 600 m 的道路一定在同一格裡
  3. 每個省一個檔：放進和省界相交的所有格子，跨省開車時兩邊都有邊界那一排格子（[pack]）
App 只把車子所在的那一格讀進記憶體。

收錄的道路（汽車會走的）：motorway / trunk / primary / secondary / tertiary / unclassified / residential / living_street
以及各級匝道；不收 service（停車場、小區內部道路）、步道、自行車道、施工中的路。

每個道路點帶一個旗標（u8），和 build_tw_roads.py 相同：
  bit0-1 種類：0 沒有 / 1 路口號誌（highway=traffic_signals）/ 2 行人穿越號誌 / 3 沒有號誌標記的路口
  bit2 號誌只管順著這條路畫的方向（traffic_signals:direction=forward）、bit3 只管逆向、bit4 鐵路平交道
路口（種類 3）：兩條以上不同的路（路名 → 編號 → 等級）在這個點交會，而且有三個以上路臂。
路口中心：路口節點 25 m 內合併成一個（雙向分隔道路的路口在 OSM 是 2–4 個節點），取平均位置；
  號誌點 40 m 內、路口點 25 m 內對應到最近的中心。
平交道：Overture 沒有 railway=level_crossing 的點，改用「鐵路和道路共用同一個節點」判斷（OSM 平交道的畫法就是共用節點）。

.opj 檔（little-endian）：
  header 24 bytes：'OPJR'、version u16 = 1、每度幾格 u16 = 2、格數 u32、產生時間 u32、OSM 時間 u32、保留 u32
  index × 20 bytes：iy i16、ix i16（格子西南角 = iy / 2、ix / 2 度）、位移 u32、壓縮後大小 u32、解壓後大小 u32、CRC-32 u32（解壓後）
  每格一段 gzip，內容 = TWRD 第 2 版：
    header 52 bytes：'TWRD'、version u16 = 2、保留 u16、ways、points、strings、string_bytes、grid、centers、links、
                     產生時間、OSM 時間（u32）、原點緯度、經度（×1e7 i32）
    之後和第 1 版相同（見 [encode]）；空間索引的格子從原點算起：cell = cy × 8192 + cx，
    cx = floor((lon − lon0) × KX / 100)、cy = floor((lat − lat0) × KY / 100)，KX = 111320 × cos(lat0)、KY = 110540
"""
import argparse
import collections
import datetime
import gzip
import hashlib
import json
import math
import multiprocessing as mp
import os
import pickle
import shutil
import struct
import sys
import time
import zlib
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import pyarrow.compute as pc
import pyarrow.fs as pafs
import pyarrow.parquet as pq
import shapely

HERE = os.path.dirname(os.path.abspath(__file__))
BUCKET = 'overturemaps-us-west-2/release'
ROAD_CLASSES = ['motorway', 'trunk', 'primary', 'secondary', 'tertiary', 'unclassified', 'residential', 'living_street']
LINK_OF = {0: 8, 1: 9, 2: 10, 3: 11, 4: 12}     # 匝道：motorway_link … tertiary_link
CLASS_OF = {c: i for i, c in enumerate(ROAD_CLASSES)}
RAIL_CLASSES = {'standard_gauge', 'narrow_gauge', 'broad_gauge', 'light_rail', 'unknown'}   # 地鐵、單軌、路面電車不算

PER_DEG = 2                  # 一度切幾格（0.5°，約 55 × 45 公里）
BLOCK = 2                    # 處理用的區塊（度）
MARGIN_M = 2000.             # 格子四周多留的範圍
BLOCK_MARGIN_M = 5000.       # 區塊四周多讀的範圍（要大於 MARGIN_M，邊緣的路口才判斷得對）
CELL_M = 100.
KY = 110540.
CENTER_MERGE_M, LINK_SIGNAL_M, LINK_JUNCTION_M = 25., 40., 25.
K_SIGNAL, K_CROSSING, K_JUNCTION = 1, 2, 3
F_FWD, F_BWD, F_RAIL = 4, 8, 16
W_ONEWAY, W_ONEWAY_REV, W_BRIDGE, W_TUNNEL = 1, 2, 4, 8
NO_STR = 0xFFFFFFFF
HEADER = struct.Struct('<4sHHIIIIIIIIIii')
PACK_HEADER = struct.Struct('<4sHHIIII')
PACK_INDEX = struct.Struct('<hhIIII')
WAY_T = np.dtype([('first', '<u4'), ('n', '<u2'), ('cls', 'u1'), ('flags', 'u1'), ('layer', 'i1'), ('speed', 'u1'),
                  ('pad', '<u2'), ('name', '<u4'), ('ref', '<u4')])
PT_T = np.dtype([('lat', '<i4'), ('lon', '<i4'), ('flag', 'u1')])
CTR_T = np.dtype([('lat', '<i4'), ('lon', '<i4'), ('n', 'u1'), ('flags', 'u1'), ('arms', 'u1'), ('pad', 'u1')])


def log(*a):
  print(*a, flush=True)


def kx_at(lat):
  return 111320. * math.cos(math.radians(lat))


# ---------------------------------------------------------------- 讀 Overture
def s3():
  return pafs.S3FileSystem(anonymous=True, region='us-west-2')


def latest_release(fs):
  return max(x.base_name for x in fs.get_file_info(pafs.FileSelector(BUCKET)) if x.type == pafs.FileType.Directory)


def row_groups(fs, release, kind, box):
  """和範圍相交的 row group：[(檔案, 第幾組)]（只讀檔尾的統計值）"""
  w, s, e, n = box

  def one(path):
    m = pq.ParquetFile(path, filesystem=fs).metadata
    at = {m.row_group(0).column(i).path_in_schema: i for i in range(m.num_columns)}
    out = []
    for g in range(m.num_row_groups):
      r = m.row_group(g)
      st = {k: r.column(at['bbox.' + k]).statistics for k in ('xmin', 'xmax', 'ymin', 'ymax')}
      if st['xmin'].min <= e and st['xmax'].max >= w and st['ymin'].min <= n and st['ymax'].max >= s:
        out.append((path, g))
    return out
  files = [x.path for x in fs.get_file_info(pafs.FileSelector(f'{BUCKET}/{release}/{kind}'))]
  with ThreadPoolExecutor(32) as ex:
    return [y for x in ex.map(one, files) for y in x]


def provinces(fs, release, regions):
  """{地區 id: 省界（shapely）}"""
  iso = {r['iso']: r['id'] for r in regions}
  out = {}
  for x in fs.get_file_info(pafs.FileSelector(f'{BUCKET}/{release}/theme=divisions/type=division_area')):
    t = pq.read_table(x.path, filesystem=fs, columns=['region', 'geometry'],
                      filters=[('subtype', '=', 'region'), ('is_land', '=', True), ('region', 'in', list(iso))])
    for r in t.to_pylist():
      out[iso[r['region']]] = shapely.make_valid(shapely.from_wkb(r['geometry']))
  miss = set(iso.values()) - set(out)
  if miss:
    sys.exit(f'找不到省界：{sorted(miss)}')
  return out


def tiles_of(poly):
  """和省界相交的格子 {(iy, ix)}"""
  w, s, e, n = poly.bounds
  shapely.prepare(poly)
  d = 1 / PER_DEG
  return {(iy, ix) for iy in range(math.floor(s * PER_DEG), math.floor(n * PER_DEG) + 1)
          for ix in range(math.floor(w * PER_DEG), math.floor(e * PER_DEG) + 1)
          if poly.intersects(shapely.box(ix * d, iy * d, ix * d + d, iy * d + d))}


def block_of(iy, ix):
  return iy // (PER_DEG * BLOCK), ix // (PER_DEG * BLOCK)


def pts_e7(wkb_col):
  """WKB → (每條的點數, 緯度 e7, 經度 e7)"""
  g = shapely.from_wkb(wkb_col.to_numpy(zero_copy_only=False))
  c, idx = shapely.get_coordinates(g, return_index=True)
  return np.bincount(idx, minlength=len(g)), np.rint(c[:, 1] * 1e7).astype(np.int64), np.rint(c[:, 0] * 1e7).astype(np.int64)


def _car(when):
  """這條限制是不是對所有汽車、全天有效"""
  if when is None:
    return True
  if when.get('during') or when.get('using') or when.get('recognized') or when.get('vehicle'):
    return False
  m = when.get('mode')
  return not m or bool({'vehicle', 'motor_vehicle', 'car'} & set(m))


def attrs(flags, level, access, speed, routes, names, sources):
  """一條線段的屬性 → [(起, 迄, 等於匝道, 旗標, 高度層, 速限, 路名, 編號, OSM 道路編號)]；屬性只管其中一段、
  或由好幾條 OSM 道路接成時（between）切開。None = 施工中、廢棄，不收"""
  cuts = {0., 1.}
  sources = [x for x in sources or () if not x.get('property') and (x.get('record_id') or '').startswith('w')]
  for rules in (flags, level, access, speed, sources):
    for r in rules or ():
      b = r.get('between')
      if b:
        cuts.update(max(0., min(1., x)) for x in b)
  c = sorted(cuts)
  name = (names or {}).get('primary')
  ref = next((r['ref'] for r in routes or () if r.get('ref')), None)
  out = []
  for a, z in zip(c, c[1:]):
    mid = (a + z) / 2

    def on(rules):
      return [r for r in rules or () if not r.get('between') or r['between'][0] <= mid <= r['between'][1]]
    v = {x for r in on(flags) for x in r['values'] or ()}
    if v & {'is_under_construction', 'is_abandoned'}:
      out.append(None)
      continue
    f = (W_BRIDGE if 'is_bridge' in v else 0) | (W_TUNNEL if 'is_tunnel' in v else 0)
    for r in on(access):
      if r['access_type'] == 'denied' and _car(r.get('when')):
        h = (r.get('when') or {}).get('heading')
        f |= W_ONEWAY if h == 'backward' else W_ONEWAY_REV if h == 'forward' else 0
    if f & W_ONEWAY and f & W_ONEWAY_REV:
      f &= ~(W_ONEWAY | W_ONEWAY_REV)
    lv = next((r['value'] for r in on(level) if r['value']), 0)
    sp = 0
    for r in on(speed):
      m = r.get('max_speed')
      if m and m.get('value') and not r.get('when'):
        sp = m['value'] if m['unit'] == 'km/h' else round(m['value'] * 1.609)
        break
    wid = next((int(r['record_id'][1:].split('@')[0]) for r in on(sources)), 0)
    out.append((a, z, 'is_link' in v, f, max(-5, min(5, lv)), sp if 0 < sp < 255 else 0, name, ref, wid))
  return out


SEG_COLS = ['subtype', 'class', 'subclass', 'names', 'road_flags', 'rail_flags', 'level_rules', 'access_restrictions',
            'speed_limits', 'routes', 'sources', 'geometry', 'bbox']


def _in_box(tb, box):
  b = tb['bbox'].combine_chunks()
  w, s, e, n = box
  return pc.and_(pc.and_(pc.less_equal(b.field('xmin'), e), pc.greater_equal(b.field('xmax'), w)),
                 pc.and_(pc.less_equal(b.field('ymin'), n), pc.greater_equal(b.field('ymax'), s)))


def read_segments(fs, path, g, box):
  """一個 row group → (道路 [(點數, cls, flags, layer, speed, name, ref, OSM 道路編號)], 道路點 lat, lon, 鐵路點 key)"""
  f = pq.ParquetFile(path, filesystem=fs, pre_buffer=True)
  tb = f.read_row_group(g, columns=SEG_COLS)
  tb = tb.filter(_in_box(tb, box))
  sub, cls = tb['subtype'].combine_chunks(), tb['class'].combine_chunks()
  rail_t = tb.filter(pc.and_(pc.equal(sub, 'rail'), pc.is_in(cls, value_set=pc.cast(list(RAIL_CLASSES), 'string'))))
  rails = np.zeros(0, np.int64)
  if len(rail_t):
    ok = np.array([not any(set(r['values'] or ()) & {'is_abandoned', 'is_disused', 'is_under_construction'} for r in x or ())
                   for x in rail_t['rail_flags'].to_pylist()], bool)
    n, la, lo = pts_e7(rail_t['geometry'])
    m = np.repeat(ok, n)
    rails = np.unique(key_of(la[m], lo[m]))
  tb = tb.filter(pc.and_(pc.equal(sub, 'road'), pc.is_in(cls, value_set=pc.cast(ROAD_CLASSES, 'string'))))
  if not len(tb):
    return [], np.zeros(0, np.int64), np.zeros(0, np.int64), rails
  n, la, lo = pts_e7(tb['geometry'])
  cols = [tb[c].to_pylist() for c in ('class', 'subclass', 'road_flags', 'level_rules', 'access_restrictions', 'speed_limits',
                                      'routes', 'names', 'sources')]
  first = np.concatenate([[0], np.cumsum(n)])
  ways, keep = [], []
  for i, (c, sc, fl, lv, ac, sp, rt, nm, so) in enumerate(zip(*cols)):
    a, z = int(first[i]), int(first[i + 1])
    if z - a < 2:
      continue
    parts = attrs(fl, lv, ac, sp, rt, nm, so)
    if len(parts) > 1:
      kx = kx_at(la[a] / 1e7)
      d = np.hypot(np.diff(lo[a:z]) * kx, np.diff(la[a:z]) * KY)
      acc = np.concatenate([[0], np.cumsum(d)])
      acc /= acc[-1] or 1
    for p in parts:
      if p is None:
        continue
      s, e = a, z
      if len(parts) > 1:                                  # 切點一定是原本 OSM 道路的端點 → 取最近的點
        s, e = a + int(np.argmin(np.abs(acc - p[0]))), a + int(np.argmin(np.abs(acc - p[1]))) + 1
        if e - s < 2:
          continue
      k = CLASS_OF[c]
      if p[2] or sc == 'link':
        k = LINK_OF.get(k, k)
      fg = p[3]
      if k in (0, 8) and not fg & (W_ONEWAY | W_ONEWAY_REV):
        fg |= W_ONEWAY                                    # 高速公路沒標單行一律當單行（同 build_tw_roads.py）
      ways.append((e - s, k, fg, p[4], p[5], p[6], p[7], p[8]))
      keep.append((s, e))
  if not ways:
    return [], np.zeros(0, np.int64), np.zeros(0, np.int64), rails
  sel = np.concatenate([np.arange(s, e) for s, e in keep])
  return ways, la[sel], lo[sel], rails


def signal_flag(tags):
  hw, cr = tags.get('highway'), tags.get('crossing')
  if hw == 'traffic_signals':
    k = K_CROSSING if cr == 'traffic_signals' else K_SIGNAL
  elif hw == 'crossing' and (cr == 'traffic_signals' or tags.get('crossing:signals') == 'yes'):
    k = K_CROSSING
  else:
    return 0
  d = tags.get('traffic_signals:direction') or tags.get('direction')
  return k | (F_FWD if d == 'forward' else F_BWD if d == 'backward' else 0)


def read_signals(fs, path, g, box):
  """一個 row group → (key, 旗標)"""
  tb = pq.ParquetFile(path, filesystem=fs, pre_buffer=True).read_row_group(g, columns=['class', 'source_tags', 'geometry', 'bbox'])
  tb = tb.filter(pc.and_(_in_box(tb, box), pc.is_in(tb['class'].combine_chunks(), value_set=pc.cast(['traffic_signals', 'crossing'], 'string'))))
  fl = np.array([signal_flag(dict(x or ())) for x in tb['source_tags'].to_pylist()], np.uint8)
  n, la, lo = pts_e7(tb['geometry'])
  m = (n == 1) & (fl > 0)
  at = (np.cumsum(n) - 1)[m]
  return key_of(la[at], lo[at]), fl[m]


def key_of(la, lo):
  """同一個 OSM 節點 = 同一個坐標（e7）"""
  return ((la + 900000000) << 32) | (lo + 1800000000)


# ---------------------------------------------------------------- 1. 讀取，依區塊分開存
_G = {}


def _fetch_one(job):
  kind, path, g, i = job
  fs, box, blocks, work = _G['fs'], _G['box'], _G['blocks'], _G['work']
  for t in range(5):
    try:
      r = read_segments(fs, path, g, box) if kind == 'seg' else read_signals(fs, path, g, box)
      break
    except OSError as e:
      if t == 4:
        raise
      log(f'重試 {path.rsplit("/", 1)[-1]}#{g}：{e}')
      time.sleep(5 * (t + 1))
  out = collections.defaultdict(dict)
  my = BLOCK_MARGIN_M / KY

  def hit(la, lo):
    """點落在哪些區塊（含四周多讀的範圍）→ {區塊: mask}"""
    if not len(la):
      return {}
    y, x = la / 1e7, lo / 1e7
    mx = my / math.cos(math.radians(min(70, float(np.abs(y).max()) + .1)))
    res = {}
    for by in range(math.floor((y.min() - my) / BLOCK), math.floor((y.max() + my) / BLOCK) + 1):
      for bx in range(math.floor((x.min() - mx) / BLOCK), math.floor((x.max() + mx) / BLOCK) + 1):
        if (by, bx) in blocks:
          m = (y >= by * BLOCK - my) & (y < (by + 1) * BLOCK + my) & (x >= bx * BLOCK - mx) & (x < (bx + 1) * BLOCK + mx)
          if m.any():
            res[by, bx] = m
    return res
  if kind == 'seg':
    ways, la, lo, rails = r
    if ways:
      n = np.array([w[0] for w in ways])
      wi = np.repeat(np.arange(len(ways)), n)
      for b, m in hit(la, lo).items():
        w = np.zeros(len(ways), bool)
        w[wi[m]] = True                                   # 有任何一點在範圍內就整條收
        out[b]['ways'] = [x for x, y in zip(ways, w) if y]
        out[b]['la'], out[b]['lo'] = la[w[wi]], lo[w[wi]]
    if len(rails):
      for b, m in hit((rails >> 32) - 900000000, (rails & 0xFFFFFFFF) - 1800000000).items():
        out[b]['rail'] = rails[m]
  else:
    k, fl = r
    for b, m in hit((k >> 32) - 900000000, (k & 0xFFFFFFFF) - 1800000000).items():
      out[b]['sig'], out[b]['sig_f'] = k[m], fl[m]
  for (by, bx), d in out.items():
    with open(f'{work}/{by}_{bx}/{i}.pkl', 'wb') as f:
      pickle.dump(d, f, protocol=5)
  return kind, len(r[0])


def _init(g):
  _G.update(g)
  _G['fs'] = s3()


def fetch(fs, release, blocks, box, work, jobs):
  for by, bx in blocks:
    os.makedirs(f'{work}/{by}_{bx}', exist_ok=True)
  t = time.time()
  todo = [('seg', p, g) for p, g in row_groups(fs, release, 'theme=transportation/type=segment', box)]
  todo += [('sig', p, g) for p, g in row_groups(fs, release, 'theme=base/type=infrastructure', box)]
  todo = [(*x, i) for i, x in enumerate(todo)]
  n = collections.Counter()
  with mp.get_context('spawn').Pool(jobs, _init, ({'box': box, 'blocks': blocks, 'work': work},)) as pool:
    for k, c in pool.imap_unordered(_fetch_one, todo, chunksize=2):
      n[k] += c
  log(f'讀取 {len(todo)} 段：道路 {n["seg"]} 條、號誌 {n["sig"]} 個（{time.time() - t:.0f} 秒）')


# ---------------------------------------------------------------- 2. 一個區塊 → 各格的 bytes
def merge_ways(first, n, key, attr):
  """接回 OSM 原本的一條路：同一個 OSM 道路編號、屬性相同、頭尾相接的線段合成一條（Overture 會把 OSM 的路切短；
  App 往前找時最多接 4 條路，切太短會提早停）。回傳 (點的索引, 每條點數, 用哪一條的屬性)"""
  last = first + n - 1
  start_at = {(a, int(key[f])): i for i, (a, f) in enumerate(zip(attr, first)) if a[-1]}
  nxt = np.full(len(first), -1, np.int64)
  prv = np.full(len(first), -1, np.int64)
  for i, a in enumerate(attr):
    j = start_at.get((a, int(key[last[i]])), -1)
    if j >= 0 and j != i and prv[j] < 0:
      nxt[i], prv[j] = j, i
  idx, cnt, src, done = [], [], [], np.zeros(len(first), bool)
  for i in np.concatenate([np.nonzero(prv < 0)[0], np.arange(len(first))]):      # 後半：頭尾相接的環
    if done[i]:
      continue
    parts, j, c = [np.arange(first[i], first[i] + n[i])], nxt[i], int(n[i])
    done[i] = True
    while j >= 0 and not done[j] and c + n[j] < 60000:
      parts.append(np.arange(first[j] + 1, first[j] + n[j]))
      c += int(n[j]) - 1
      done[j] = True
      j = nxt[j]
    idx.append(np.concatenate(parts) if len(parts) > 1 else parts[0])
    cnt.append(c)
    src.append(i)
  return np.concatenate(idx), np.array(cnt, np.int64), np.array(src, np.int64)


def build_block(d, by, bx, tiles, built, osm):
  """[d]：區塊的資料；[tiles]：要輸出的格子。回傳 {(iy, ix): (raw bytes, 統計)}"""
  ways = d['ways']
  if not ways:
    return {}
  la, lo = d['la'], d['lo']
  n = np.array([w[0] for w in ways], np.int64)
  first = np.concatenate([[0], np.cumsum(n)[:-1]])
  key = key_of(la, lo)
  sel, n, src = merge_ways(first, n, key, [w[1:] for w in ways])
  la, lo, key = la[sel], lo[sel], key[sel]
  first = np.concatenate([[0], np.cumsum(n)[:-1]])
  last = first + n - 1
  W = [ways[i] for i in src]
  wi = np.repeat(np.arange(len(W)), n)

  # 路口：同一個節點、不同的路（路名 → 編號 → 等級）、路臂 ≥ 3
  ids = {}
  ident = np.array([ids.setdefault(w[5] or w[6] or f'_{w[1]}', len(ids)) for w in W], np.int64)
  closed = key[first] == key[last]
  arms = np.full(len(key), 2, np.int64)
  arms[first[~closed]] = 1
  arms[last[~closed]] = 1
  use = np.ones(len(key), bool)
  use[last[closed]] = False                                # 環狀的路頭尾是同一點，只算一次
  ui = np.nonzero(use)[0]
  uk, inv = np.unique(key[ui], return_inverse=True)
  arm = np.bincount(inv, arms[ui])
  mn, mx = np.full(len(uk), 1 << 60), np.full(len(uk), -1)
  np.minimum.at(mn, inv, ident[wi[ui]])
  np.maximum.at(mx, inv, ident[wi[ui]])
  is_j = (mn != mx) & (arm >= 3)
  jk, ja = uk[is_j], arm[is_j].astype(np.int64)

  # 點旗標：號誌 > 路口；平交道另一個 bit
  flag = np.zeros(len(key), np.uint8)
  if len(d['sig']):
    o = np.argsort(d['sig'], kind='stable')
    sk, sf = d['sig'][o], d['sig_f'][o]
    p = np.minimum(np.searchsorted(sk, key), len(sk) - 1)
    m = sk[p] == key
    flag[m] = sf[p[m]]
  p = np.minimum(np.searchsorted(jk, key), max(len(jk) - 1, 0))
  if len(jk):
    flag[(jk[p] == key) & (flag & 3 == 0)] |= K_JUNCTION
  if len(d['rail']):
    flat = np.array([not w[2] & (W_BRIDGE | W_TUNNEL) for w in W], bool)
    flag[np.isin(key, d['rail']) & flat[wi]] |= F_RAIL

  # 路口中心（整個區塊一起算，相鄰格子才會得到同一個中心）
  lat0, lon0 = by * BLOCK - 1, bx * BLOCK - 1
  kx = kx_at(by * BLOCK + BLOCK / 2)

  def xy(a, b):
    return (b / 1e7 - lon0) * kx, (a / 1e7 - lat0) * KY
  jx, jy = xy((jk >> 32) - 900000000, (jk & 0xFFFFFFFF) - 1800000000)
  acc, grid = [], {}
  for x, y, a in zip(jx.tolist(), jy.tolist(), ja.tolist()):
    gx, gy = int(x // CENTER_MERGE_M), int(y // CENTER_MERGE_M)
    hit = None
    for dy in (-1, 0, 1):
      for dx in (-1, 0, 1):
        for i in grid.get((gx + dx, gy + dy), ()):
          c = acc[i]
          if math.hypot(x - c[0] / c[2], y - c[1] / c[2]) < CENTER_MERGE_M:
            hit = i
            break
        if hit is not None:
          break
      if hit is not None:
        break
    if hit is None:
      grid.setdefault((gx, gy), []).append(len(acc))
      acc.append([x, y, 1, a])
    else:
      c = acc[hit]
      c[0] += x; c[1] += y; c[2] += 1; c[3] += a
  kind = flag & 3
  kp = np.nonzero(kind)[0]
  link = np.full(len(key), -1, np.int64)
  A = np.array(acc, float).reshape(-1, 4)
  cx, cy = A[:, 0] / np.maximum(A[:, 2], 1), A[:, 1] / np.maximum(A[:, 2], 1)
  cflag = np.zeros(len(A), np.uint8)
  if len(A) and len(kp):
    from scipy.spatial import cKDTree
    px, py = xy(la[kp], lo[kp])
    dist, at = cKDTree(np.column_stack([cx, cy])).query(np.column_stack([px, py]))
    ok = dist <= np.where(kind[kp] == K_JUNCTION, LINK_JUNCTION_M, LINK_SIGNAL_M)
    link[kp[ok]] = at[ok]
    np.bitwise_or.at(cflag, at[ok & (kind[kp] == K_SIGNAL)], 1)
    np.bitwise_or.at(cflag, at[ok & (kind[kp] == K_CROSSING)], 2)
  cla = np.rint((lat0 + cy / KY) * 1e7).astype(np.int64)
  clo = np.rint((lon0 + cx / kx) * 1e7).astype(np.int64)

  out = {}
  seg = np.nonzero(wi[:-1] == wi[1:])[0]                   # 線段 i → i + 1
  s0, s1 = np.minimum(la[seg], la[seg + 1]), np.maximum(la[seg], la[seg + 1])
  t0, t1 = np.minimum(lo[seg], lo[seg + 1]), np.maximum(lo[seg], lo[seg + 1])
  for iy, ix in tiles:
    s, w = iy / PER_DEG, ix / PER_DEG
    my, mx_ = MARGIN_M / KY, MARGIN_M / kx_at(s + 1 / PER_DEG)
    m = ((s1 >= (s - my) * 1e7) & (s0 <= (s + 1 / PER_DEG + my) * 1e7) &
         (t1 >= (w - mx_) * 1e7) & (t0 <= (w + 1 / PER_DEG + mx_) * 1e7))
    keep = seg[m]
    if not len(keep):
      continue
    out[iy, ix] = encode(keep, W, wi, la, lo, flag, link, cla, clo, A, cflag, s - my, w - mx_, built, osm)
  return out


def encode(keep, W, wi, la, lo, flag, link, cla, clo, A, cflag, lat0, lon0, built, osm):
  """留下的線段 → 一格的內容。同一條路斷成幾段（離開格子又回來）就變成幾條"""
  brk = np.concatenate([[True], np.diff(keep) != 1])
  brk[1:] |= wi[keep[1:]] != wi[keep[:-1]]
  st = np.nonzero(brk)[0]
  n = np.diff(np.append(st, len(keep))) + 1
  first = np.concatenate([[0], np.cumsum(n)[:-1]])
  sel = np.repeat(keep[st] - first, n) + np.arange(n.sum())
  strings, sidx = [], {}

  def sid(x):
    if not x:
      return NO_STR
    i = sidx.get(x)
    if i is None:
      i = sidx[x] = len(strings)
      strings.append(x.encode('utf-8'))
    return i
  wa = np.zeros(len(st), WAY_T)
  wa['first'], wa['n'] = first, n
  src = [W[i] for i in wi[keep[st]]]
  for f, j in (('cls', 1), ('flags', 2), ('layer', 3), ('speed', 4)):
    wa[f] = [w[j] for w in src]
  wa['name'] = [sid(w[5]) for w in src]
  wa['ref'] = [sid(w[6]) for w in src]
  pt = np.zeros(len(sel), PT_T)
  pt['lat'], pt['lon'], pt['flag'] = la[sel], lo[sel], flag[sel]

  lk = link[sel]
  lp = np.nonzero(lk >= 0)[0]
  used, li = np.unique(lk[lp], return_inverse=True)
  ct = np.zeros(len(used), CTR_T)
  ct['lat'], ct['lon'] = cla[used], clo[used]
  ct['n'], ct['flags'], ct['arms'] = np.minimum(A[used, 2], 255), cflag[used], np.minimum(A[used, 3], 255)
  lks = np.column_stack([lp, li]).astype('<u4')

  # 100 m 空間索引
  oy, ox = round(lat0 * 1e7), round(lon0 * 1e7)
  kx = kx_at(oy / 1e7)
  x, y = (pt['lon'].astype(np.int64) - ox) / 1e7 * kx, (pt['lat'].astype(np.int64) - oy) / 1e7 * KY
  s = np.setdiff1d(np.arange(len(sel) - 1), first[1:] - 1)
  steps = np.maximum(1, (np.hypot(x[s + 1] - x[s], y[s + 1] - y[s]) / (CELL_M / 2)).astype(np.int64)) + 1
  r = np.repeat(np.arange(len(s)), steps)
  a = (np.arange(steps.sum()) - np.repeat(np.cumsum(steps) - steps, steps)) / np.repeat(steps - 1, steps)
  gx = np.floor((x[s[r]] + (x[s[r] + 1] - x[s[r]]) * a) / CELL_M).astype(np.int64)
  gy = np.floor((y[s[r]] + (y[s[r] + 1] - y[s[r]]) * a) / CELL_M).astype(np.int64)
  ok = (gx >= 0) & (gx < 8192) & (gy >= 0) & (gy < 8192)   # 很長的線段會伸出格子外，外面的不用索引
  g = np.unique(((gy * 8192 + gx) << 32 | s[r])[ok])
  gr = np.column_stack([g >> 32, g & 0xFFFFFFFF]).astype('<u4')

  off = np.concatenate([[0], np.cumsum([len(b) for b in strings])]).astype('<u4')
  sb = b''.join(strings)
  raw = b''.join([HEADER.pack(b'TWRD', 2, 0, len(wa), len(pt), len(strings), len(sb), len(gr), len(ct), len(lks), built, osm, oy, ox),
                  wa.tobytes(), pt.tobytes(), off.tobytes(), sb, gr.tobytes(), ct.tobytes(), lks.tobytes()])
  return raw


def _block_job(job):
  (by, bx), tiles, work, built, osm = job
  d = {'ways': [], 'la': [], 'lo': [], 'rail': [], 'sig': [], 'sig_f': []}
  p = f'{work}/{by}_{bx}'
  for f in sorted(os.listdir(p), key=lambda x: int(x.split('.')[0])):
    with open(f'{p}/{f}', 'rb') as h:
      for k, v in pickle.load(h).items():
        d[k].extend(v) if k == 'ways' else d[k].append(v)
  for k in ('la', 'lo', 'rail', 'sig', 'sig_f'):
    d[k] = np.concatenate(d[k]) if d[k] else np.zeros(0, np.uint8 if k == 'sig_f' else np.int64)
  out = {}
  for t, raw in build_block(d, by, bx, tiles, built, osm).items():
    fn = f'{work}/tiles/{t[0]}_{t[1]}.gz'
    with open(fn, 'wb') as h:
      h.write(gzip.compress(raw, 9, mtime=0))
    out[t] = tile_stats(raw, t)
  return out


def tile_stats(raw, t):
  """只算格子本身範圍內的（四周多留的不算），省的加總才不會重複"""
  h = HEADER.unpack_from(raw)
  o = HEADER.size
  wa = np.frombuffer(raw, WAY_T, h[3], o)
  o += wa.nbytes
  pt = np.frombuffer(raw, PT_T, h[4], o)
  o += pt.nbytes + (h[5] + 1) * 4 + h[6] + h[7] * 8
  ct = np.frombuffer(raw, CTR_T, h[8], o)
  u = 10 ** 7 // PER_DEG

  def own(a):
    return (a['lat'] // u == t[0]) & (a['lon'] // u == t[1])
  p, c = pt[own(pt)], ct[own(ct)]
  k = p['flag'] & 3
  return {'raw': len(raw), 'ways': int(own(pt[wa['first']]).sum()), 'points': len(p), 'signals': int((k == 1).sum()),
          'crossings': int((k == 2).sum()), 'rail': int(((p['flag'] & F_RAIL) > 0).sum()), 'centers': len(c),
          'signal_centers': int((c['flags'] & 1).sum()),
          'crc': zlib.crc32(raw)}


# ---------------------------------------------------------------- 3. 每個省一個檔
def pack(path, tiles, stats, work, built, osm):
  tiles = sorted(t for t in tiles if t in stats)
  at = PACK_HEADER.size + PACK_INDEX.size * len(tiles)
  index, blobs = [], []
  for t in tiles:
    b = open(f'{work}/tiles/{t[0]}_{t[1]}.gz', 'rb').read()
    index.append(PACK_INDEX.pack(t[0], t[1], at, len(b), stats[t]['raw'], stats[t]['crc']))
    blobs.append(b)
    at += len(b)
  with open(path, 'wb') as f:
    f.write(PACK_HEADER.pack(b'OPJR', 1, PER_DEG, len(tiles), built, osm, 0))
    f.write(b''.join(index))
    for b in blobs:
      f.write(b)
  return at


def rings(poly, tol=.01):
  """省界簡化（App 只拿來建議要下載哪個省）→ [[經度, 緯度, …], …]；太小的島不列"""
  g = shapely.simplify(poly, tol)
  parts = [p for p in shapely.get_parts(g) if p.geom_type == 'Polygon' and not p.is_empty]
  big = max(p.area for p in parts)
  return [[round(v, 3) for xy in p.exterior.coords for v in xy] for p in parts if p.area > max(big * .0005, .0005)]


def sha_of(path):
  h = hashlib.sha256()
  with open(path, 'rb') as f:
    for b in iter(lambda: f.read(1 << 20), b''):
      h.update(b)
  return h.hexdigest()


def run(polys, a, names):
  """[polys] {id: shapely}"""
  fs = s3()
  release = a.release or latest_release(fs)
  osm = int(datetime.datetime.fromisoformat(release.split('.')[0] + 'T00:00:00+00:00').timestamp())
  built = int(time.time())
  shutil.rmtree(a.work, ignore_errors=True)
  os.makedirs(f'{a.work}/tiles')
  want = {k: tiles_of(p) for k, p in polys.items()}
  every = set().union(*want.values())
  blocks = collections.defaultdict(list)
  for t in every:
    blocks[block_of(*t)].append(t)
  log(f'Overture {release}：{len(polys)} 個地區、{len(every)} 格、{len(blocks)} 個區塊')
  xs, ys = [b[1] for b in blocks], [b[0] for b in blocks]
  box = (min(xs) * BLOCK - .2, min(ys) * BLOCK - .1, (max(xs) + 1) * BLOCK + .2, (max(ys) + 1) * BLOCK + .1)
  fetch(fs, release, set(blocks), box, a.work, a.jobs)
  t = time.time()
  stats = {}
  jobs = [(b, v, a.work, built, osm) for b, v in blocks.items()]
  with mp.get_context('spawn').Pool(a.jobs) as pool:
    for r in pool.imap_unordered(_block_job, jobs):
      stats.update(r)
  log(f'產生 {len(stats)} 格（{time.time() - t:.0f} 秒），最大一格解壓後 {max(s["raw"] for s in stats.values()) / 1e6:.1f} MB')
  out = []
  for rid, p in polys.items():
    tmp = f'{a.out}/{rid}.tmp'
    pack(tmp, want[rid], stats, a.work, built, osm)
    sha = sha_of(tmp)
    ver = datetime.datetime.fromtimestamp(osm, datetime.timezone.utc).strftime('%Y%m%d')
    fn = f'{rid}-{ver}-{sha[:8]}.opj'
    os.replace(tmp, f'{a.out}/{fn}')
    tot = {k: sum(stats[x][k] for x in want[rid] if x in stats) for k in ('ways', 'points', 'signals', 'crossings', 'rail', 'centers', 'signal_centers')}
    e = {'id': rid, **names[rid], 'version': ver, 'file': fn, 'size': os.path.getsize(f'{a.out}/{fn}'), 'sha256': sha,
         'poly': rings(p), 'stats': {'tiles': sum(x in stats for x in want[rid]), **tot}}
    out.append(e)
    log(f'{rid}：{e["size"] / 1e6:.1f} MB、{e["stats"]}')
  whole = {k: sum(s[k] for s in stats.values()) for k in next(iter(stats.values())) if k not in ('raw', 'crc')}
  log(f'合計（不重複）：{whole}；檔案 {sum(e["size"] for e in out) / 1e6:.0f} MB')
  return {'format': 1, 'source': f'Overture Maps {release}', 'license': 'ODbL 1.0, © OpenStreetMap contributors, Overture Maps Foundation',
          'totals': whole, 'maps': out}


# ---------------------------------------------------------------- 讀回（檢查、測試用）
def read_pack(path):
  """.opj → {(iy, ix): raw bytes}（一格一格解）"""
  with open(path, 'rb') as f:
    b = f.read()
  m, v, per, n, built, osm, _ = PACK_HEADER.unpack_from(b)
  assert (m, v, per) == (b'OPJR', 1, PER_DEG), '檔頭不對'
  for i in range(n):
    iy, ix, at, size, rawn, crc = PACK_INDEX.unpack_from(b, PACK_HEADER.size + i * PACK_INDEX.size)
    raw = gzip.decompress(b[at:at + size])
    assert len(raw) == rawn and zlib.crc32(raw) == crc, f'格子 {iy},{ix} 損壞'
    yield (iy, ix), raw


def check(out):
  """發佈前：檔案和清單一致、每格讀得回來、筆數合理（避免讀取失敗產生的空資料蓋掉好的）"""
  j = json.load(open(f'{out}/roads.json', encoding='utf-8'))
  regions = {r['id']: r for r in load_regions()}
  bad = []
  for e in j['maps']:
    p = f'{out}/{e["file"]}'
    if os.path.getsize(p) != e['size'] or sha_of(p) != e['sha256']:
      bad.append(f'{e["id"]}：檔案和清單不一致')
      continue
    n = sum(1 for _ in read_pack(p))
    s = e['stats']
    if n != s['tiles'] or s['ways'] < 5000 or s['centers'] < 1000 or s['signals'] < 50:
      bad.append(f'{e["id"]}：筆數太少 {s}')
    if e['size'] >= 2 * 1024 ** 3:
      bad.append(f'{e["id"]}：超過 GitHub Releases 單檔 2 GiB')
    if e['id'] not in regions:
      bad.append(f'{e["id"]}：不在 cn_regions.json')
  if bad:
    sys.exit('\n'.join(bad))
  log(f'OK，{len(j["maps"])} 個地區')


def load_regions():
  return json.load(open(os.path.join(HERE, 'cn_regions.json'), encoding='utf-8'))


def main():
  ap = argparse.ArgumentParser()
  ap.add_argument('cmd', choices=['regions', 'latest', 'build', 'check', 'bbox'])
  ap.add_argument('args', nargs='*')
  ap.add_argument('--out', default='out')
  ap.add_argument('--work', default='work')
  ap.add_argument('--jobs', type=int, default=os.cpu_count())
  ap.add_argument('--release', help='Overture 版本，例如 2026-12-16.0（不給 = 最新）')
  a = ap.parse_args()
  if a.cmd == 'latest':
    return print(latest_release(s3()))
  if a.cmd == 'check':
    return check(a.args[0] if a.args else a.out)
  if a.cmd == 'bbox':
    w, s, e, n = map(float, a.args)
    dst, a.out = a.out, os.path.dirname(a.out) or '.'
    os.makedirs(a.out, exist_ok=True)
    r = run({'bbox': shapely.box(w, s, e, n)}, a, {'bbox': {}})
    return os.replace(f'{a.out}/{r["maps"][0]["file"]}', dst)
  regions = load_regions()
  if a.cmd == 'regions':
    return print('\n'.join(r['id'] for r in regions))
  if a.args:
    unknown = set(a.args) - {r['id'] for r in regions}
    if unknown:
      sys.exit(f'cn_regions.json 沒有：{sorted(unknown)}')
    regions = [r for r in regions if r['id'] in a.args]
  os.makedirs(a.out, exist_ok=True)
  fs = s3()
  a.release = a.release or latest_release(fs)
  polys = provinces(fs, a.release, regions)
  names = {r['id']: {'zh': r['zh'], 'en': r['en']} for r in regions}
  j = run({r['id']: polys[r['id']] for r in regions}, a, names)
  with open(f'{a.out}/roads.json', 'w', encoding='utf-8') as f:
    json.dump(j, f, ensure_ascii=False)


if __name__ == '__main__':
  main()
