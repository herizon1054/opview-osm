#!/usr/bin/env python3
"""DTM 本機下載 → 上傳到 opview-osm Release（2026-12-16，一年做一次）

為什麼：tgos.tw 擋 GitHub Actions（每個檔都 403），所以改成在台灣的電腦下載，傳到 Release（tag dtm-2026），
workflow 再從 Release 取。Release 檔名的中文會被 GitHub 換掉，所以這支程式一律改成 ASCII 檔名
dtm_<縣市>.zip（例如 dtm_tainan.zip、dtm_penghu.zip），build_tw_ground.py 也是用這套名字找檔、判斷 TM2 分帶。

只用 Python 標準函式庫，Windows 11 直接跑：
  1) 下載（讀 repo 的 dtm_sources.csv；已經下載過的會跳過）
       python dtm_fetch_local.py --dir D:\\dtm
     程式下載不了（例如網站要求在瀏覽器下載）：用瀏覽器把各縣市 zip 存到同一個資料夾，再改名：
       python dtm_fetch_local.py --dir D:\\dtm --rename-only
  2) 上傳（要先裝 GitHub CLI：winget install GitHub.cli，然後 gh auth login）
       python dtm_fetch_local.py --dir D:\\dtm --upload --repo herizon1054/opview-osm --tag dtm-2026
     Release 建成「不是 latest」，不會影響 App 讀 releases/latest/download/tw_signals.json。

預設只處理 21 個縣市「分幅」檔（澎湖、金門用 119 分帶，分開的檔才判斷得出來）；
--whole 改成只處理「不分幅」全台單檔（單檔超過 2 GB 傳不上 Release）。
"""
from __future__ import annotations

import argparse
import csv
import os
import shutil
import ssl
import subprocess
import sys
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
SOURCES_CSV = os.path.join(HERE, "dtm_sources.csv")
GH_LIMIT = 2 * 1024 ** 3  # GitHub Release 單檔上限 2 GiB

# 與 build_tw_ground.COUNTY_ASCII 相同（這支程式不依賴 numpy，所以不直接 import）
COUNTY_ASCII = {
  "臺北市": "taipei", "台北市": "taipei", "新北市": "newtaipei", "基隆市": "keelung", "桃園市": "taoyuan",
  "新竹市": "hsinchucity", "新竹縣": "hsinchu", "苗栗縣": "miaoli", "臺中市": "taichung", "台中市": "taichung",
  "彰化縣": "changhua", "南投縣": "nantou", "雲林縣": "yunlin", "嘉義市": "chiayicity", "嘉義縣": "chiayi",
  "臺南市": "tainan", "台南市": "tainan", "高雄市": "kaohsiung", "屏東縣": "pingtung", "宜蘭縣": "yilan",
  "花蓮縣": "hualien", "臺東縣": "taitung", "台東縣": "taitung", "澎湖縣": "penghu", "金門縣": "kinmen",
  "連江縣": "lienchiang",
}


def ssl_context() -> ssl.SSLContext:
  """憑證照常驗證（簽發鏈、主機名稱、到期都檢查），只關掉 Python 3.13 起預設的 X509 嚴格模式：
  tgos.tw 的政府憑證（GRCA 體系）缺 Subject Key Identifier 延伸欄位，嚴格模式會報
  CERTIFICATE_VERIFY_FAILED: Missing Subject Key Identifier。"""
  ctx = ssl.create_default_context()
  if hasattr(ssl, "VERIFY_X509_STRICT"):
    ctx.verify_flags &= ~ssl.VERIFY_X509_STRICT
  return ctx


def asset_name(name: str) -> str | None:
  if "schema" in name.lower():
    return None
  if "不分幅" in name or "全台" in name:
    return "dtm_taiwan_all.zip"
  for k, v in COUNTY_ASCII.items():
    if k in name:
      return f"dtm_{v}.zip"
  return None


def quote_url(url: str) -> str:
  u = urllib.parse.urlsplit(url)
  return urllib.parse.urlunsplit((u.scheme, u.netloc, urllib.parse.quote(u.path, safe="/%"),
                                  urllib.parse.quote(u.query, safe="=&%"), u.fragment))


def rows(whole: bool):
  with open(SOURCES_CSV, encoding="utf-8-sig", newline="") as f:
    for r in csv.DictReader(f):
      name, url = (r.get("圖資名稱") or "").strip(), (r.get("連結網址") or "").strip()
      a = asset_name(name)
      if a and url and (a == "dtm_taiwan_all.zip") == whole:
        yield name, url, a


def download(d: str, whole: bool) -> int:
  bad = 0
  for name, url, a in rows(whole):
    path = os.path.join(d, a)
    if os.path.exists(path):
      print(f"已有 {a}（{name}）{os.path.getsize(path) / 1e6:.1f} MB")
      continue
    print(f"下載 {name} → {a}", flush=True)
    try:
      with urllib.request.urlopen(quote_url(url), timeout=900, context=ssl_context()) as resp, open(path + ".part", "wb") as f:
        shutil.copyfileobj(resp, f, 1 << 20)
      os.replace(path + ".part", path)
      print(f"  {os.path.getsize(path) / 1e6:.1f} MB")
    except Exception as e:  # noqa: BLE001
      bad += 1
      print(f"  失敗：{type(e).__name__}: {e}")
      if os.path.exists(path + ".part"):
        os.remove(path + ".part")
  return bad


def rename_only(d: str, whole: bool) -> int:
  """瀏覽器下載的中文檔名 → ASCII 檔名（比對檔名裡的縣市）"""
  want = {a for _, _, a in rows(whole)}
  for fn in sorted(os.listdir(d)):
    if not fn.lower().endswith(".zip") or fn.startswith("dtm_"):
      continue
    a = asset_name(fn)
    if a is None or a not in want:
      print(f"略過 {fn}")
      continue
    dst = os.path.join(d, a)
    if os.path.exists(dst):
      print(f"略過 {fn}（{a} 已經有了）")
      continue
    os.rename(os.path.join(d, fn), dst)
    print(f"{fn} → {a}")
  return 0


def check(d: str, whole: bool) -> list[str]:
  files, missing = [], []
  for name, _, a in rows(whole):
    p = os.path.join(d, a)
    if not os.path.exists(p):
      missing.append(f"{a}（{name}）")
      continue
    n = os.path.getsize(p)
    flag = "  ← 超過 2 GB，Release 傳不上去" if n >= GH_LIMIT else ""
    print(f"  {a}：{n / 1e6:.1f} MB{flag}")
    if not flag:
      files.append(p)
  if missing:
    print(f"缺 {len(missing)} 個：{'、'.join(missing)}")
  return files


def upload(files: list[str], repo: str, tag: str) -> int:
  gh = shutil.which("gh")
  if not gh:
    print("找不到 gh（GitHub CLI）：winget install GitHub.cli，再 gh auth login")
    return 1
  if subprocess.run([gh, "release", "view", tag, "-R", repo], capture_output=True).returncode != 0:
    subprocess.run([gh, "release", "create", tag, "-R", repo, "--title", f"DTM 20 m（{tag}）",
                    "--notes", "內政部地政司 20 m 數值地形模型（政府資料開放平臺 178729），依政府資料開放授權條款使用。"
                    "由 dtm_fetch_local.py 上傳，build workflow 從這裡取檔。", "--latest=false"], check=True)
  for p in files:
    print(f"上傳 {os.path.basename(p)}", flush=True)
    subprocess.run([gh, "release", "upload", tag, p, "-R", repo, "--clobber"], check=True)
  print("完成")
  return 0


def main() -> int:
  ap = argparse.ArgumentParser(description="DTM 本機下載 / 改名 / 上傳到 Release")
  ap.add_argument("--dir", required=True, help="存放 zip 的資料夾")
  ap.add_argument("--whole", action="store_true", help="只處理「不分幅」全台單檔")
  ap.add_argument("--rename-only", action="store_true", help="不下載，只把資料夾裡瀏覽器下載的檔改成 ASCII 檔名")
  ap.add_argument("--upload", action="store_true", help="用 gh 上傳到 Release")
  ap.add_argument("--repo", default="herizon1054/opview-osm")
  ap.add_argument("--tag", default="dtm-2026")
  a = ap.parse_args()
  os.makedirs(a.dir, exist_ok=True)
  if a.rename_only:
    rename_only(a.dir, a.whole)
  elif not a.upload:
    download(a.dir, a.whole)
  print("檢查：")
  files = check(a.dir, a.whole)
  if a.upload:
    if not files:
      print("沒有可以上傳的檔")
      return 1
    return upload(files, a.repo, a.tag)
  return 0


if __name__ == "__main__":
  sys.exit(main())
