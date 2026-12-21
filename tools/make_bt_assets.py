"""Cuts BT Jones out of the After Effects artwork (btNew.psd) into the pieces the overlay animates.

    python tools/make_bt_assets.py "<...>/(Footage)/btNew Layers/btNew.psd"

Writes companion/audience_ui/bt/{body,head,jaw,fill}.png and bt.json (where each piece sits). The overlay does what the
After Effects file does: the jaw layer ("Layer 2") drops with the loudness of the voice. Needs: pip install psd-tools
"""
import json, os, sys
from psd_tools import PSDImage

S = 0.6                                              # overlay size relative to the 1920x1080 artwork
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "companion", "audience_ui", "bt")

psd = PSDImage.open(sys.argv[1])
L = {l.name: l for l in psd}
body, jaw, head = L["28b542780971c5522d32a6733e074c94"], L["Layer 2"], L["bthead"]
x0, y0 = min(l.bbox[0] for l in (body, jaw, head)), min(l.bbox[1] for l in (body, jaw, head))
x1, y1 = max(l.bbox[2] for l in (body, jaw, head)), max(l.bbox[3] for l in (body, jaw, head))
os.makedirs(OUT, exist_ok=True)


def save(name, im):
    im = im.convert("RGBA")
    im.resize((max(1, round(im.width * S)), max(1, round(im.height * S)))).save(os.path.join(OUT, name + ".png"), optimize=True)


def place(l):
    return {"x": round((l.bbox[0] - x0) * S, 1), "y": round((l.bbox[1] - y0) * S, 1),
            "w": round((l.bbox[2] - l.bbox[0]) * S, 1), "h": round((l.bbox[3] - l.bbox[1]) * S, 1)}


hi = head.composite().convert("RGBA")
save("body", body.composite()); save("head", hi); save("jaw", jaw.composite())
# the gap that opens when the jaw drops: skin colour taken from the face's bottom edge and the chin's top edge,
# smoothed sideways so stretching it down doesn't leave streaks (the dark mouth is drawn over its middle)
import numpy as np
FX0, FX1 = 832, 1049                                       # canvas columns that are face on both pieces
h = np.array(hi, dtype=float); j = np.array(jaw.composite().convert("RGBA"), dtype=float)
hx, jx = head.bbox[0], jaw.bbox[0]
top = h[-4:-1, FX0 - hx:FX1 - hx, :3].mean(axis=0)
bot = j[1:3, FX0 - jx:FX1 - jx, :3].mean(axis=0)
row = (top + bot) / 2
k = 15
pad = np.pad(row, ((k, k), (0, 0)), mode="edge")
row = np.stack([np.convolve(pad[:, c], np.ones(2 * k + 1) / (2 * k + 1), mode="valid") for c in range(3)], axis=1)
fill = np.concatenate([row, np.full((len(row), 1), 255.0)], axis=1).astype("uint8")[None, :, :]
from PIL import Image
Image.fromarray(fill, "RGBA").resize((round((FX1 - FX0) * S), 1)).save(os.path.join(OUT, "fill.png"))
meta = {"w": round((x1 - x0) * S, 1), "h": round((y1 - y0) * S, 1),
        "body": place(body), "head": place(head), "jaw": place(jaw),
        "fill": {"x": round((FX0 - x0) * S, 1), "w": round((FX1 - FX0) * S, 1)},
        "mouth": {"cx": round((945 - x0) * S, 1), "w": round(95 * S, 1)},      # centre/width of the mouth opening
        "drop": round(30 * S, 1)}                                              # how far the jaw drops when loudest
json.dump(meta, open(os.path.join(OUT, "bt.json"), "w"), indent=1)
print("rig", meta["w"], "x", meta["h"], "->", os.path.abspath(OUT))
