"""用真實格式的 RINEX 2 / 3 / 4 片段檢查解析與 UBX 編碼（逐欄解回來比對）。python -m unittest discover tests"""
import math
import struct
import sys
import unittest
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import build_agps as A

VALUES = [-3.482731990516e-04, -7.844391802792e-12, 0.0,
          45.0, -88.5625, 4.386254134041e-09, 1.234567890123,
          -4.516914486885e-06, 1.234567890123e-02, 8.268281817436e-06, 5153.654321098,
          230400.0, 1.341104507446e-07, -2.012345678901, -8.754432201385e-08,
          9.654321098765e-01, 215.34375, 8.123456789012e-01, -7.987118403935e-09,
          -2.142946405187e-10, 1.0, 2451.0, 0.0,
          2.0, 0.0, 4.656612873077e-09, 45.0,
          223218.0, 4.0, 0.0, 0.0]


def record(version: int, prn: int = 5, exp: str = "D") -> str:
  t = A.GPS_EPOCH + A.timedelta(seconds=2451 * A.WEEK_S + 230400)
  num = [f"{v:19.12E}".replace("E", exp) for v in VALUES]
  if version == 2:
    head, pad = f"{prn:2d} {t:%y} {t.month:2d} {t.day:2d} {t.hour:2d} {t.minute:2d}{0.0:5.1f}", "   "
  else:
    head, pad = f"G{prn:02d} {t:%Y %m %d %H %M %S}", "    "
  rows = [head + "".join(num[:3])] + [pad + "".join(num[3 + 4 * i:7 + 4 * i]) for i in range(7)]
  if version == 4:
    rows.insert(0, f"> EPH G{prn:02d} LNAV")
  return "\n".join(rows) + "\n"


def rinex(version: int, body: str) -> str:
  return f"{version + 0.04:9.2f}{'':11}NAVIGATION DATA".ljust(60) + "RINEX VERSION / TYPE\n" + " " * 60 + "END OF HEADER\n" + body


NOW = 2451 * A.WEEK_S + 230400 - 1800


class TestAgps(unittest.TestCase):
  def test_all_versions_give_the_same_message(self):
    msgs = set()
    for v in (2, 3, 4):
      best = A.pick(A.parse_rinex(rinex(v, record(v, exp="D" if v == 2 else "E"))), NOW)
      self.assertEqual(list(best), [5], v)
      msgs.add(A.mga_gps_eph(best[5]))
    self.assertEqual(len(msgs), 1)

  def test_other_records_are_skipped(self):
    glo = "R01 2026 12 29 15 15 00" + " 1.0E-04".rjust(19) * 3 + "\n" + ("    " + " 1.0E+00".rjust(19) * 4 + "\n") * 3
    self.assertEqual(len(A.parse_rinex(rinex(3, glo + record(3, 7) + glo + record(3, 8)))), 2)
    cnav = record(4, 9).replace("LNAV", "CNAV")
    self.assertEqual([e["prn"] for e in A.parse_rinex(rinex(4, cnav + record(4, 10)))], [10])

  def test_pick(self):
    e = A.parse_rinex(rinex(3, record(3)))[0]
    self.assertEqual(A.pick([e], NOW + 3 * 3600), {})                                     # 過期
    newer = {**e, "toe_abs": e["toe_abs"] + 3600, "toe": e["toe"] + 3600}
    self.assertEqual(A.pick([newer, e], NOW)[5]["toe"], newer["toe"])                      # 取最新
    self.assertEqual(A.pick([e, {**newer, "health": 63.0}], NOW), {})                      # 最新一筆不健康：整顆不用

  def test_decode(self):
    m = A.mga_gps_eph(A.parse_rinex(rinex(3, record(3)))[0])
    self.assertEqual((len(m), m[:6]), (76, b"\xb5\x62\x13\x00\x44\x00"))
    p = m[6:-2]
    v = dict(zip(A.FIELDS, VALUES, strict=False))
    for name, off, fmt, exp, angle in (("tgd", 7, "b", -31, 0), ("af1", 14, "h", -43, 0), ("af0", 16, "i", -31, 0), ("crs", 20, "h", -5, 0),
                                       ("dn", 22, "h", -43, 1), ("m0", 24, "i", -31, 1), ("cuc", 28, "h", -29, 0), ("cus", 30, "h", -29, 0),
                                       ("e", 32, "I", -33, 0), ("sqrta", 36, "I", -19, 0), ("toe", 40, "H", 4, 0), ("cic", 42, "h", -29, 0),
                                       ("omega0", 44, "i", -31, 1), ("cis", 48, "h", -29, 0), ("crc", 50, "h", -5, 0), ("i0", 52, "i", -31, 1),
                                       ("omega", 56, "i", -31, 1), ("omegadot", 60, "i", -43, 1), ("idot", 64, "h", -43, 1)):
      lsb = 2.0 ** exp * (math.pi if angle else 1)
      self.assertAlmostEqual(struct.unpack_from("<" + fmt, p, off)[0] * lsb, v[name], delta=lsb * 0.51, msg=name)
    self.assertEqual((p[2], p[4], p[5], p[6]), (5, 0, 0, 0))

  def test_urls(self):
    u = A.urls(datetime(2027, 1, 1, 0, 30, tzinfo=UTC))
    self.assertIn("/2027/001/BRDC00WRD_S_20270010000_01D_MN.rnx.gz", u[0])
    self.assertIn("/2026/365/BRDC00WRD_S_20263650000_01D_MN.rnx.gz", u[2])


if __name__ == "__main__":
  unittest.main()
