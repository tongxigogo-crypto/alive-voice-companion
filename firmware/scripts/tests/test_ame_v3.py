import json
import re
import struct
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2] / "main"


class AmeV3(unittest.TestCase):
    def test_pack_and_positions(self):
        data = (ROOT / "assets/ame/ame_assets.bin").read_bytes()
        hdr = (ROOT / "display/ame_assets_generated.h").read_text()
        rows = re.findall(r"\{(\d+u, \d+u, \d+u, \d+u, \d+u, -?\d+, -?\d+)\}", hdr)
        self.assertEqual(struct.unpack_from("<4sHHHH", data), (b"AME1", 1, len(rows), 320, 240))
        last = 16 + 16 * len(rows)
        for i, row in enumerate(rows):
            off, length, w, h, fmt, x, y = map(int, row.replace("u", "").split(","))
            self.assertEqual(struct.unpack_from("<IIHHHH", data, 16 + 16*i), (off, length, w, h, fmt, 0))
            self.assertEqual(length, w*h*(2+fmt))
            self.assertTrue(last <= off and off % 4 == 0 and min(x,y) >= 0)
            self.assertTrue(x+w <= 320 and y+h <= 240)
            last = off + length
        self.assertEqual(last, len(data))

    def test_mouth_rows(self):
        doc = json.loads((ROOT / "assets/ame/src/ame_emotions.json").read_text())
        hdr = (ROOT / "display/ame_assets_generated.h").read_text()
        keys = sorted(doc["emotions"], key=lambda k: doc["emotions"][k]["index"])
        rows = re.findall(r"\{(\d+, \d+, \d+, \d+)\},  // (\w+)", hdr)
        self.assertEqual(len(keys), 12)
        self.assertEqual([k for _,k in rows], keys)
        sprites = re.findall(r"\},  // \w+: ([\w.]+)", hdr)
        for row,key in rows:
            expected = doc["emotions"][key]["lip_frames"]
            self.assertEqual([sprites[int(i)] for i in row.split(",")], ["mouths."+name for name in expected])
            self.assertEqual(len(set(expected)), 4)
            for name in expected + [doc["emotions"][key]["mouth"]]:
                lip = doc["layers"]["mouths"][name]
                self.assertLessEqual(abs(lip["x"] + lip["w"]/2 - 100), 2)
                self.assertLessEqual(abs(lip["y"] + lip["h"]/2 - 132), 3)
