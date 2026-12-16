#!/usr/bin/env python3
"""Pack the Ame 4-layer emote sprites into `ame_assets.bin` + C++ metadata header.

The pack embeds every layer as RGB565/RGB565A8 pixels so the firmware needs
no PNG decoder and no CJK font at runtime.  The status bar background and all
Chinese labels are rasterized with the same font/size as the design check
images (`check_320x240/`), so the on-device output can match the approved
mock-ups pixel for pixel.

Usage:
    python3 scripts/build_ame_pack.py
    python3 scripts/build_ame_pack.py --source main/assets/ame/src \
        --out-bin main/assets/ame/ame_assets.bin \
        --out-header main/display/ame_assets_generated.h
"""
from __future__ import annotations

import argparse
import json
import struct
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont

ROOT = Path(__file__).resolve().parents[1]
SCREEN_W, SCREEN_H = 320, 240
BAR_Y = 210
BAR_H = SCREEN_H - BAR_Y
BG_TOP = (10, 18, 38)
BG_BOTTOM = (15, 28, 56)

# Same stack as build_ame_assets.py in 形象/阿美四层资源-v1.0
FONT_CANDIDATES = [
    "/System/Library/Fonts/Hiragino Sans GB.ttc",
    "/System/Library/Fonts/STHeiti Medium.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
]
TEXT_COLOR_LEFT = (158, 184, 222)
TEXT_COLOR_RIGHT = (110, 195, 255)
BAR_BG = (6, 12, 24)
BAR_LINE = (26, 44, 78)

STATE_LABELS = [
    ("idle", "待机"),
    ("listening", "聆听中"),
    ("speaking", "说话中"),
    ("connecting", "连接中"),
    ("error", "错误"),
    ("wifi", "连 WiFi"),
    ("config", "待配网"),
    ("retry", "重连中"),
    ("setup", "初始化"),
]

PACK_MAGIC = b"AME1"
PACK_VERSION = 1
HEADER_FMT = "<4sHHHHHH"
HEADER_SIZE = struct.calcsize(HEADER_FMT)
RECORD_FMT = "<IIHHHH"
RECORD_SIZE = struct.calcsize(RECORD_FMT)
FORMAT_RGB565 = 0
FORMAT_RGB565A8 = 1


def find_font() -> str:
    for path in FONT_CANDIDATES:
        if Path(path).exists():
            return path
    raise SystemExit("No suitable CJK font found for label rendering")


def make_bg() -> Image.Image:
    bg = Image.new("RGB", (SCREEN_W, SCREEN_H), BG_TOP)
    px = bg.load()
    for y in range(SCREEN_H):
        t = y / (SCREEN_H - 1)
        c = tuple(round(BG_TOP[i] * (1 - t) + BG_BOTTOM[i] * t) for i in range(3))
        for x in range(SCREEN_W):
            px[x, y] = c
    glow = Image.new("RGBA", (SCREEN_W, SCREEN_H), (0, 0, 0, 0))
    dg = ImageDraw.Draw(glow)
    dg.ellipse((44, -12, 276, 224), fill=(44, 74, 132, 28))
    glow = glow.filter(ImageFilter.GaussianBlur(26))
    bg = Image.alpha_composite(bg.convert("RGBA"), glow).convert("RGB")
    return bg


def make_bg_with_bar() -> Image.Image:
    bg = make_bg()
    d = ImageDraw.Draw(bg)
    d.rectangle((0, BAR_Y, SCREEN_W, SCREEN_H), fill=BAR_BG)
    d.line((0, BAR_Y, SCREEN_W, BAR_Y), fill=BAR_LINE, width=1)
    return bg


def rgb888_to_565(r: int, g: int, b: int) -> int:
    return ((r >> 3) << 11) | ((g >> 2) << 5) | (b >> 3)


def encode_rgb565(im: Image.Image) -> bytes:
    im = im.convert("RGB")
    w, h = im.size
    px = im.load()
    buf = bytearray(w * h * 2)
    i = 0
    for y in range(h):
        for x in range(w):
            v = rgb888_to_565(*px[x, y])
            buf[i * 2] = v & 0xFF
            buf[i * 2 + 1] = (v >> 8) & 0xFF
            i += 1
    return bytes(buf)


def encode_rgb565a8(im: Image.Image) -> bytes:
    im = im.convert("RGBA")
    w, h = im.size
    px = im.load()
    rgb = bytearray(w * h * 2)
    alpha = bytearray(w * h)
    i = 0
    for y in range(h):
        for x in range(w):
            r, g, b, a = px[x, y]
            v = rgb888_to_565(r, g, b)
            rgb[i * 2] = v & 0xFF
            rgb[i * 2 + 1] = (v >> 8) & 0xFF
            alpha[i] = a
            i += 1
    return bytes(rgb) + bytes(alpha)


def trim_alpha(im: Image.Image) -> tuple[Image.Image, int, int]:
    """Crop an RGBA label canvas to its alpha bbox, returning (img, x, y)."""
    bbox = im.getchannel("A").getbbox()
    if not bbox:
        raise SystemExit("Label rendered empty")
    return im.crop(bbox), bbox[0], bbox[1]


def render_label(text: str, fill: tuple[int, int, int], align_right: bool,
                 font: ImageFont.FreeTypeFont) -> tuple[Image.Image, int, int]:
    canvas = Image.new("RGBA", (SCREEN_W, BAR_H), (0, 0, 0, 0))
    d = ImageDraw.Draw(canvas)
    if align_right:
        tw = d.textlength(text, font=font)
        x = SCREEN_W - 10 - tw
    else:
        x = 10
    # Full-screen y=220 -> local y=10 inside the 30px bar
    d.text((x, 10), text, font=font, fill=fill + (255,))
    im, bx, by = trim_alpha(canvas)
    return im, bx, BAR_Y + by


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--source", default=str(ROOT / "main/assets/ame/src"))
    ap.add_argument("--out-bin", default=str(ROOT / "main/assets/ame/ame_assets.bin"))
    ap.add_argument("--out-header", default=str(ROOT / "main/display/ame_assets_generated.h"))
    args = ap.parse_args()

    src = Path(args.source)
    manifest = json.loads((src / "ame_emotions.json").read_text(encoding="utf-8"))
    char_x = manifest["character"]["x"]
    char_y = manifest["character"]["y"]
    layers = manifest["layers"]
    base_info = layers["base"]

    font_path = find_font()
    f_bar = ImageFont.truetype(font_path, 12)

    sprites: list[dict] = []  # name, group, image, format, x, y
    ids: dict[str, int] = {}

    def add_sprite(name: str, group: str, im: Image.Image, fmt: int, x: int, y: int) -> int:
        idx = len(sprites)
        sprites.append({"name": name, "group": group, "image": im, "format": fmt, "x": x, "y": y})
        ids[name] = idx
        return idx

    # 1. Background + status bar chrome (opaque, RGB565)
    add_sprite("bg", "chrome", make_bg_with_bar(), FORMAT_RGB565, 0, 0)

    # 2. Character base
    base_img = Image.open(src / base_info["file"]).convert("RGBA")
    add_sprite("base", "base", base_img, FORMAT_RGB565A8, char_x + base_info["x"], char_y + base_info.get("y", 0))

    # 3. Layer groups
    for group in ("eyes", "shades", "mouths", "symbols"):
        for name, info in layers[group].items():
            im = Image.open(src / info["file"]).convert("RGBA")
            add_sprite(f"{group}.{name}", group, im, FORMAT_RGB565A8,
                       char_x + info["x"], char_y + info["y"])

    # 4. Left label per emotion
    emotion_items = sorted(manifest["emotions"].items(), key=lambda kv: kv[1]["index"])
    for key, cfg in emotion_items:
        text = f"{cfg['index']:02d} {key} · {cfg['zh']}"
        im, lx, ly = render_label(text, TEXT_COLOR_LEFT, False, f_bar)
        add_sprite(f"label.{key}", "labels", im, FORMAT_RGB565A8, lx, ly)

    # 5. Right state labels
    for state, text in STATE_LABELS:
        im, lx, ly = render_label(text, TEXT_COLOR_RIGHT, True, f_bar)
        add_sprite(f"state.{state}", "states", im, FORMAT_RGB565A8, lx, ly)

    # ---- Build binary pack ----
    count = len(sprites)
    out = bytearray(struct.pack(HEADER_FMT, PACK_MAGIC, PACK_VERSION, count,
                                SCREEN_W, SCREEN_H, 0, 0))
    out.extend(b"\x00" * (RECORD_SIZE * count))
    records = []
    for sp in sprites:
        im = sp["image"]
        payload = encode_rgb565(im) if sp["format"] == FORMAT_RGB565 else encode_rgb565a8(im)
        while len(out) % 4:
            out.append(0)
        offset = len(out)
        out.extend(payload)
        records.append((offset, len(payload), im.width, im.height, sp["format"], 0))
    # Fill records
    pos = HEADER_SIZE
    for rec in records:
        struct.pack_into(RECORD_FMT, out, pos, *rec)
        pos += RECORD_SIZE
    for i, sp in enumerate(sprites):
        sp["offset"], sp["size"], sp["w"], sp["h"] = records[i][0], records[i][1], sp["image"].width, sp["image"].height

    out_bin = Path(args.out_bin)
    out_bin.parent.mkdir(parents=True, exist_ok=True)
    out_bin.write_bytes(bytes(out))

    # ---- Build generated C++ header ----
    def cstr(s: str) -> str:
        return json.dumps(s, ensure_ascii=False)

    lines = []
    lines.append("// Auto-generated by scripts/build_ame_pack.py. Do not edit by hand.")
    lines.append("#pragma once")
    lines.append("#include <cstdint>")
    lines.append("#include <cstddef>")
    lines.append("")
    lines.append("struct AmeSpriteInfo {")
    lines.append("    uint32_t offset;")
    lines.append("    uint32_t size;")
    lines.append("    uint16_t w;")
    lines.append("    uint16_t h;")
    lines.append("    uint16_t format;  // 0 = RGB565, 1 = RGB565A8")
    lines.append("    int16_t x;")
    lines.append("    int16_t y;")
    lines.append("};")
    lines.append("")
    lines.append("struct AmeEmotionSpec {")
    lines.append("    const char* key;")
    lines.append("    const char* zh;")
    lines.append("    uint8_t index;")
    lines.append("    int16_t eyes;    // -1 when this emotion has no eyes layer")
    lines.append("    int16_t shades;")
    lines.append("    int16_t mouth;")
    lines.append("    int16_t symbol;  // -1 when this emotion has no symbol")
    lines.append("    int16_t label;")
    lines.append("};")
    lines.append("")
    lines.append(f"constexpr uint16_t kAmePackVersion = {PACK_VERSION};")
    lines.append(f"constexpr int kAmeSpriteCount = {count};")
    lines.append(f"constexpr int kAmeEmotionCount = {len(emotion_items)};")
    lines.append("constexpr int16_t kAmeSpriteEmpty = -1;")
    lines.append("")
    # Friendly constants
    lines.append("// Sprite index constants")
    for name, idx in ids.items():
        const_name = "kAmeSprite" + "".join(part.capitalize() for part in name.replace(".", "_").split("_"))
        lines.append(f"constexpr int16_t {const_name} = {idx};")
    lines.append("")
    lines.append("constexpr AmeSpriteInfo kAmeSprites[kAmeSpriteCount] = {")
    for sp in sprites:
        lines.append(f"    {{{sp['offset']}u, {sp['size']}u, {sp['w']}u, {sp['h']}u, "
                     f"{sp['format']}u, {sp['x']}, {sp['y']}}},  // {sp['group']}: {sp['name']}")
    lines.append("};")
    lines.append("")
    lines.append("constexpr AmeEmotionSpec kAmeEmotions[kAmeEmotionCount] = {")
    for key, cfg in emotion_items:
        def sid(group: str, name: str | None) -> str:
            return "-1" if name is None else str(ids[f"{group}.{name}"])
        sym = cfg["symbols"][0] if cfg["symbols"] else None
        if len(cfg["symbols"]) > 1:
            raise SystemExit(f"Emotion {key} has more than one symbol; firmware supports one")
        lines.append(
            f"    {{{cstr(key)}, {cstr(cfg['zh'])}, {cfg['index']}u, "
            f"{sid('eyes', cfg['eyes'])}, {sid('shades', cfg['shades'])}, "
            f"{sid('mouths', cfg['mouth'])}, {sid('symbols', sym)}, {ids['label.' + key]}}},"
        )
    lines.append("};")
    lines.append("")
    lines.append("// State label sprites: 0=idle, 1=listening, 2=speaking, 3=connecting, 4=error")
    state_ids = ", ".join(str(ids[f"state.{s}"]) for s, _ in STATE_LABELS)
    lines.append(f"constexpr int16_t kAmeStateLabelSprite[{len(STATE_LABELS)}] = {{{state_ids}}};")
    lines.append("")
    lines.append("// One closed/small/medium/large mouth row per emotion.")
    lines.append("constexpr int16_t kAmeLipFrames[kAmeEmotionCount][4] = {")
    for key, cfg in emotion_items:
        frames = cfg.get("lip_frames", manifest["lip_sync"].get("frames", []))
        if len(frames) != 4:
            raise ValueError(f"{key}: expected exactly four lip frames")
        lip_ids = ", ".join(str(ids[f"mouths.{name}"]) for name in frames)
        lines.append(f"    {{{lip_ids}}},  // {key}")
    lines.append("};")
    lines.append("")
    lines.append("constexpr uint16_t kAmeScreenW = 320;")
    lines.append("constexpr uint16_t kAmeScreenH = 240;")
    lines.append("")

    out_hdr = Path(args.out_header)
    out_hdr.parent.mkdir(parents=True, exist_ok=True)
    out_hdr.write_text("\n".join(lines), encoding="utf-8")

    print(f"wrote {out_bin} ({len(out)} bytes, {count} sprites)")
    print(f"wrote {out_hdr}")


if __name__ == "__main__":
    main()