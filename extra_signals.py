#!/usr/bin/env python3
"""政府資料補充號誌（2026-12-22）：OSM 沒標、但縣市政府資料有的三色號誌

extra_signals.csv（UTF-8）：lat, lon, city, name, source, ref
  lat / lon 是路口中心（OSM 路口節點 25 m 內合併後的位置），不是號誌桿位置。
  只收確定是三色（會變換紅綠燈）的路口；閃光號誌不收。要拿掉某一批，刪掉該 source 的列即可。

建置時：
  1. filter_extras()：60 m 內 OSM 已有號誌（含行人穿越號誌）的不加 —— OSM 之後補標了就自動略過，不會重複；
     補充點彼此 40 m 內只留一個。
  2. tw_signals.bin：加成 kind 0（不限方向），40 m 內「沒有號誌標記的路口」（kind 2）拿掉。
  3. tw_roads.bin.gz：mark_points() 把路口中心 25 m 內的路口節點改標成路口號誌。
     國道、匝道、橋、隧道、layer != 0 的道路不當作標記依據，避免把高架上的節點標成號誌。
檔案格式不變，App 不用改。
"""
import csv
import math
import os

EXTRA_CSV = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'extra_signals.csv')
OSM_NEAR_M = 60.          # 這個距離內 OSM 已有號誌就不補
SELF_NEAR_M = 40.         # 補充點彼此這個距離內只留一個
MARK_M = 25.              # 路口中心到路口節點（同 build_tw_roads.CENTER_MERGE_M）
KY = 110540.
KX = 111320. * math.cos(math.radians(23.5))


class Near:
  """格子索引：找半徑內的點（半徑不可大於 cell_m）"""

  def __init__(self, cell_m):
    self.c, self.g = cell_m, {}

  def _k(self, la, lo):
    return int(lo * KX // self.c), int(la * KY // self.c)

  def add(self, la, lo, v=None):
    self.g.setdefault(self._k(la, lo), []).append((la, lo, v))

  def find(self, la, lo, r):
    kx, ky = self._k(la, lo)
    cos = 111320. * math.cos(math.radians(la))
    for dx in (-1, 0, 1):
      for dy in (-1, 0, 1):
        for a, b, v in self.g.get((kx + dx, ky + dy), ()):
          if math.hypot((b - lo) * cos, (a - la) * KY) <= r:
            yield a, b, v


def load_extras(path=EXTRA_CSV):
  """[(lat, lon, city, name, source)]；檔案不存在回傳空的。有壞列就直接報錯，不要默默少資料"""
  if not os.path.exists(path):
    return []
  out = []
  with open(path, encoding='utf-8-sig', newline='') as f:
    for i, r in enumerate(csv.DictReader(f), 2):
      try:
        la, lo = float(r['lat']), float(r['lon'])
      except (TypeError, ValueError, KeyError) as e:
        raise SystemExit(f'extra_signals.csv 第 {i} 行座標錯誤：{r}') from e
      if not (21.5 < la < 26.5 and 118.0 < lo < 122.5):
        raise SystemExit(f'extra_signals.csv 第 {i} 行座標超出台灣：{r}')
      out.append((la, lo, r.get('city') or '', r.get('name') or '', r.get('source') or ''))
  return out


def filter_extras(extras, osm_signals):
  """拿掉 OSM 已有的與彼此重複的。osm_signals：[(lat, lon)] → (留下的, OSM 已有數, 重複數)"""
  sig, own = Near(OSM_NEAR_M + 5), Near(SELF_NEAR_M + 5)
  for la, lo in osm_signals:
    sig.add(la, lo)
  keep, n_osm, n_dup = [], 0, 0
  for e in extras:
    if next(sig.find(e[0], e[1], OSM_NEAR_M), None):
      n_osm += 1
    elif next(own.find(e[0], e[1], SELF_NEAR_M), None):
      n_dup += 1
    else:
      own.add(e[0], e[1])
      keep.append(e)
  return keep, n_osm, n_dup


def mark_points(ways, pts, extras, k_signal, k_junction, skip_class, skip_flags):
  """把補充點附近的路口節點改標成路口號誌（直接改 pts）。
  ways：(first, n, class, flags, layer, …)；pts：[(lat, lon, flag)] → (有標到的補充點數, 沒標到的補充點)"""
  if not extras:
    return 0, []
  idx = Near(MARK_M + 5)
  for i, e in enumerate(extras):
    idx.add(e[0], e[1], i)
  hit, nodes = set(), set()
  for w in ways:
    first, n, cls, fl, layer = w[:5]
    if cls in skip_class or fl & skip_flags or layer:
      continue
    for p in range(first, first + n):
      la, lo, k = pts[p]
      if k & 3 != k_junction:
        continue
      for _a, _b, i in idx.find(la, lo, MARK_M):
        hit.add(i)
        nodes.add((la, lo))
  if nodes:                                    # 同一個節點會出現在好幾條路上，每條都要標
    for p, (la, lo, k) in enumerate(pts):
      if k & 3 == k_junction and (la, lo) in nodes:
        pts[p] = (la, lo, (k & ~3) | k_signal)
  return len(hit), [e for i, e in enumerate(extras) if i not in hit]
