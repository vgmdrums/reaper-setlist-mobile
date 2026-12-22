"""Cuts BT Jones (in his Lame Genie t-shirt) out of the After Effects render into the pieces the overlay animates.

    python tools/make_bt_assets.py "<...>/btjones-animation-2025_AME/BTJONES-deltaruneTobyKeith.mov" [seconds]

The render has a see-through background, so one still with the mouth shut (32 s by default) is all that is needed. It writes
companion/audience_ui/bt/{body,lid}.png and bt.json. Like the South Park Canadians, the top of his head is a lid: it is cut
along the mouth and hinged at his left mouth corner; the overlay swings it open with the loudness of the voice.
  lid  = everything above the mouth line (hair, glasses, eyes, upper teeth)
  body = everything from the mouth line down (lower lip, chin, shirt)
Needs ffmpeg on the PATH and: pip install pillow numpy
"""
import json, os, subprocess, sys, tempfile
import numpy as np
from PIL import Image

S = 0.75                                             # overlay size relative to the 1920x1080 render
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "companion", "audience_ui", "bt")
CUT = 339                                            # the row between the upper teeth and the lower lip
HINGE_X = 934                                        # his left mouth corner (the right end of the mouth in the picture)

video = sys.argv[1]
t = sys.argv[2] if len(sys.argv) > 2 else "32"
os.makedirs(OUT, exist_ok=True)
frame = os.path.join(tempfile.gettempdir(), "bt_frame.png")
subprocess.run(["ffmpeg", "-v", "error", "-y", "-ss", t, "-i", video, "-frames:v", "1", "-pix_fmt", "rgba", frame], check=True)
im = Image.open(frame).convert("RGBA")
a = np.array(im)
ys, xs = np.where(a[:, :, 3] > 8)
x0, y0, x1, y1 = xs.min(), ys.min(), xs.max() + 1, ys.max() + 1

def save(name, arr, box):
    img = Image.fromarray(arr, "RGBA").crop(box)
    img.resize((max(1, round(img.width * S)), max(1, round(img.height * S))), Image.LANCZOS).save(os.path.join(OUT, name + ".png"), optimize=True)


lid, body = a.copy(), a.copy()
lid[CUT + 1:, :, 3] = 0                              # (one row of overlap so the seam never shows)
body[:CUT, :, 3] = 0
save("lid", lid, (x0, y0, x1, CUT + 1))
save("body", body, (x0, CUT, x1, y1))
for old in ("jaw.png", "fill.png", "head.png"):
    try:
        os.remove(os.path.join(OUT, old))
    except OSError:
        pass

meta = {"w": round((x1 - x0) * S, 1), "h": round((y1 - y0) * S, 1),
        "lid": {"x": 0, "y": 0, "w": round((x1 - x0) * S, 1), "h": round((CUT + 1 - y0) * S, 1)},
        "body": {"x": 0, "y": round((CUT - y0) * S, 1), "w": round((x1 - x0) * S, 1), "h": round((y1 - CUT) * S, 1)},
        "cut": round((CUT - y0) * S, 1),                                     # the mouth line
        "face": {"x0": round((781 - x0) * S, 1), "x1": round((1008 - x0) * S, 1)},   # the face's width at the mouth line
        "hinge": {"x": round((HINGE_X - x0) * S, 1), "y": round((CUT - y0) * S, 1)},  # his left mouth corner: the lid swings from here
        "angle": 24}                                                         # degrees open when loudest
json.dump(meta, open(os.path.join(OUT, "bt.json"), "w"), indent=1)
print("rig", meta["w"], "x", meta["h"], "->", os.path.abspath(OUT))
