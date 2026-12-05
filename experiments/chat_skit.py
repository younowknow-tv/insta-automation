#!/usr/bin/env python3
"""A skit told as a phone chat. No actors, no camera, no shooting.

    python experiments/chat_skit.py

The whole reel is one screen recording that never happened: a WhatsApp-style
thread where the joke lands in the messages. Popular format in India, costs
nothing to make, and one of these can be written and rendered in an hour.

Everything is drawn by libass — the bubbles are ASS vector shapes (\\p1 drawing
mode, rounded with beziers) and the text is Noto Sans Devanagari, so conjuncts
shape correctly. No image library needed, which matters because this box has
no Pillow.

The one real photo in the thread is a frame of Gaurav's own footage — the
licked-clean plate at 12:07 of IMG_8003. It is the punchline, so it should be
real.
"""
import subprocess, sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from pipeline import config as C

W, H, FPS = C.W, C.H, C.FPS
OUT = C.OUTPUT / "experiments"
PHOTO_SRC = Path.home() / "Downloads" / "IMG_8003.MOV"
PHOTO_AT = 729.0          # the plate, wiped clean

FONT = "Noto Sans Devanagari"
SIZE = 52
PAD = 30                  # inside the bubble
GAP = 22                  # between bubbles
MAXW = 760
TOP = 300                 # below the header
DUR = 16.0

# ASS colours are &HBBGGRR
BG       = "&H001A140B"   # #0b141a
HEADER   = "&H00342C1F"   # #1f2c34
IN_BUB   = "&H00332C20"   # #202c33
OUT_BUB  = "&H004B5C00"   # #005c4b
TEXT     = "&H00FFFFFF"
MUTED    = "&H00ABA8A0"
AVATAR   = "&H00665C54"   # visible against the header, which IN_BUB was not

# side, text, appears at (seconds). "photo" is the plate.
THREAD = [
    ("out", "आज मैंने बर्तन धोने को बोल दिया", 0.8),
    ("in",  "तू? क्यों??",                      2.4),
    ("out", "तू नहीं समझेगा",                    3.8),
    ("in",  "भाभी ठीक हैं?",                     5.2),
    ("out", "एकदम ठीक। बहुत खुश हैं।",            6.6),
    ("out", "photo",                            8.4),
    ("in",  "तू genius है",                      10.6),
    ("out", "नल चालू था। आवाज़ नहीं आई।",         12.4),
]
PHOTO_H = 380
CONTACT = "विक्की"


def _ts(t):
    h, rem = divmod(max(0.0, t), 3600)
    m, s = divmod(rem, 60)
    return f"{int(h)}:{int(m):02d}:{s:05.2f}"


def _rrect(x1, y1, x2, y2, r):
    """A rounded rectangle as an ASS drawing. Beziers with the control points
    sitting on the corner give a clean enough quarter-round at this size."""
    return (f"m {x1 + r} {y1} l {x2 - r} {y1} b {x2} {y1} {x2} {y1} {x2} {y1 + r} "
            f"l {x2} {y2 - r} b {x2} {y2} {x2} {y2} {x2 - r} {y2} "
            f"l {x1 + r} {y2} b {x1} {y2} {x1} {y2} {x1} {y2 - r} "
            f"l {x1} {y1 + r} b {x1} {y1} {x1} {y1} {x1 + r} {y1}")


def _textw(s):
    """No text-measuring library here, so estimate. Devanagari at this weight
    carries most of its width in the base glyphs — the matras above and below
    add almost no advance — so the per-character figure is far smaller than it
    looks. Too wide reads as a normal chat bubble; too narrow clips. Err wide."""
    return min(MAXW, int(len(s) * SIZE * 0.34) + 2 * PAD)


def build_ass(path):
    head = (f"[Script Info]\nScriptType: v4.00+\nPlayResX: {W}\nPlayResY: {H}\n"
            "WrapStyle: 2\nScaledBorderAndShadow: yes\n\n[V4+ Styles]\n"
            "Format: Name,Fontname,Fontsize,PrimaryColour,SecondaryColour,OutlineColour,"
            "BackColour,Bold,Italic,Underline,StrikeOut,ScaleX,ScaleY,Spacing,Angle,"
            "BorderStyle,Outline,Shadow,Alignment,MarginL,MarginR,MarginV,Encoding\n"
            # Spacing MUST stay 0 for Devanagari — positive tracking breaks
            # conjunct shaping (क्ष, त्र, ज्ञ come apart).
            f"Style: Msg,{FONT},{SIZE},{TEXT},{TEXT},&H00000000,&H00000000,"
            f"0,0,0,0,100,100,0,0,1,0,0,7,0,0,0,1\n"
            f"Style: Name,{FONT},56,{TEXT},{TEXT},&H00000000,&H00000000,"
            f"1,0,0,0,100,100,0,0,1,0,0,7,0,0,0,1\n"
            f"Style: Small,{FONT},34,{MUTED},{MUTED},&H00000000,&H00000000,"
            f"0,0,0,0,100,100,0,0,1,0,0,7,0,0,0,1\n"
            f"Style: ShIn,{FONT},40,{IN_BUB},{IN_BUB},&H00000000,&H00000000,"
            f"0,0,0,0,100,100,0,0,1,0,0,7,0,0,0,1\n"
            f"Style: ShOut,{FONT},40,{OUT_BUB},{OUT_BUB},&H00000000,&H00000000,"
            f"0,0,0,0,100,100,0,0,1,0,0,7,0,0,0,1\n"
            f"Style: ShHead,{FONT},40,{HEADER},{HEADER},&H00000000,&H00000000,"
            f"0,0,0,0,100,100,0,0,1,0,0,7,0,0,0,1\n"
            f"Style: ShAv,{FONT},40,{AVATAR},{AVATAR},&H00000000,&H00000000,"
            f"0,0,0,0,100,100,0,0,1,0,0,7,0,0,0,1\n\n[Events]\n"
            "Format: Layer,Start,End,Style,Name,MarginL,MarginR,MarginV,Effect,Text\n")

    ev = []

    def shape(style, d, start=0.0, layer=0):
        ev.append(f"Dialogue: {layer},{_ts(start)},{_ts(DUR)},{style},,0,0,0,,"
                  f"{{\\an7\\pos(0,0)\\p1}}{d}{{\\p0}}")

    def text(style, x, y, s, start=0.0, layer=1):
        ev.append(f"Dialogue: {layer},{_ts(start)},{_ts(DUR)},{style},,0,0,0,,"
                  f"{{\\an7\\pos({x},{y})}}{s}")

    # header bar, contact name, online line
    shape("ShHead", _rrect(0, 0, W, 230, 0))
    text("Name", 210, 96, CONTACT)
    text("Small", 210, 160, "online")
    shape("ShAv", _rrect(60, 78, 170, 188, 55))     # avatar circle

    y = TOP
    for side, body, at in THREAD:
        right = side == "out"
        bub = OUT_BUB if right else IN_BUB
        sh = "ShOut" if right else "ShIn"

        if body == "photo":
            bw = 520
            x1 = W - 60 - bw if right else 60
            shape(sh, _rrect(x1, y, x1 + bw, y + PHOTO_H + 70, 26), at)
            text("Small", x1 + bw - 130, y + PHOTO_H + 18, "11:48 ✓✓", at)
            photo_box = (x1 + 20, y + 20, bw - 40, PHOTO_H - 20)
            y += PHOTO_H + 70 + GAP
            continue

        bw = _textw(body)
        bh = SIZE + 2 * PAD + 26          # room for the timestamp line
        x1 = W - 60 - bw if right else 60
        shape(sh, _rrect(x1, y, x1 + bw, y + bh, 26), at)
        text("Msg", x1 + PAD, y + PAD - 6, body, at)
        text("Small", x1 + bw - 120, y + bh - 44, "11:48 ✓✓" if right else "11:48", at)
        y += bh + GAP

    Path(path).write_text(head + "\n".join(ev) + "\n", encoding="utf-8")
    return photo_box


def build():
    OUT.mkdir(parents=True, exist_ok=True)
    a = OUT / "chat.ass"
    px, py, pw, ph = build_ass(a)

    out = OUT / "chat-skit.mp4"
    # The plate photo is a real frame of the real food, scaled into the bubble.
    cmd = [C.FFMPEG, "-y", "-loglevel", "error",
           "-f", "lavfi", "-i", f"color=c=0x0b141a:s={W}x{H}:d={DUR}:r={FPS}",
           "-ss", str(PHOTO_AT), "-i", str(PHOTO_SRC),
           "-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=48000",
           "-filter_complex",
           # ass FIRST, photo second. libass draws the bubble as a filled
           # shape, so compositing the picture before it just hides it.
           # frame the plate before scaling, or the bubble gets a crop of bare
           # china rather than a photograph of an empty plate
           f"[1:v]crop=1040:780:20:520,scale={pw}:{ph},format=yuv420p[ph];"
           f"[0:v]ass={a}[bgp];"
           f"[bgp][ph]overlay={px}:{py}:enable='gte(t,8.4)'[v]",
           "-map", "[v]", "-map", "2:a", "-t", str(DUR), "-shortest",
           "-c:v", "libx264", "-preset", "medium", "-crf", "20",
           "-pix_fmt", "yuv420p", "-c:a", "aac", "-movflags", "+faststart", str(out)]
    subprocess.run(cmd, check=True)
    print(f"  -> {out}")
    return out


if __name__ == "__main__":
    build()
