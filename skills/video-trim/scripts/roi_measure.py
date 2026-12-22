#!/usr/bin/env python3
"""Measure named regions of interest (ROIs) in frames, so a rendering check reads numbers, not pictures.

Each input is a still (png, jpg, webp, bmp) or a video. Videos are sampled like frame_strip.py
(--count, --every or --times); a still is one frame. Every frame is decoded once by ffmpeg at
--analysis-width and each ROI is cut out of it. Per (frame, ROI) the script reports:

  mean_luma   mean brightness 0-255 (Rec. 709 luma)
  std_luma    brightness spread; near 0 = a flat fill
  black_frac  share of pixels with luma < --black (default 16)
  white_frac  share of pixels with luma > --white (default 235)
  colorful    Hasler-Suesstrunk colorfulness; near 0 = gray or black, high = saturated or garbage
  change      mean abs luma change from the previous frame of the same input and ROI (flicker)
  ref_diff    mean abs luma difference from --ref (a known-good still), when given

ROIs are normalized X,Y,W,H (0-1 of the frame), from --roi NAME=X,Y,W,H (repeatable) or a --profile
TSV (`name<TAB>x<TAB>y<TAB>w<TAB>h`, # comments). Without either, one ROI `full` covers the frame.
Project ROIs belong in a profile kept by the project, not in this script.

--flag ROI.METRIC>VALUE (or METRIC>VALUE for every ROI; ops > < >= <=) marks rows. stdout carries
the summary and only the flagged rows, so a long run stays small; --out FILE (.tsv or .json) keeps
every row. --sheet PNG tiles the ROI crops (flagged rows only with --sheet-flagged): a contact sheet
of the part that matters at a fraction of a full frame's size. --preview PNG draws every ROI on the
first frame: check it once per new screen or device before trusting the numbers.

Examples (SKILL = the skill folder):
  python3 SKILL/scripts/roi_measure.py shots/*.png --roi card=0,0.1,1,0.43 --flag 'card.black_frac>0.5'
  python3 SKILL/scripts/roi_measure.py run.mp4 --every 2 --profile profile.tsv --preview roi.png \\
      --flag 'card.white_frac>0.3' --sheet sheet.png --sheet-roi card --sheet-flagged --out rows.tsv
  python3 SKILL/scripts/roi_measure.py after.png --ref before.png --roi face=0.5,0.12,0.2,0.08 --json

Never touches the inputs; refuses to replace an output unless --force.
A frame that will not decode (a truncated download) is skipped and listed under `skipped`; the
rest are still measured and the run exits 1.
Exit codes: 0 ok, 1 ffmpeg or processing failed or frames skipped, 2 bad input,
3 a flag fired and --fail-on-flag.
"""
import argparse
import json
import math
import operator
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

try:
    import numpy as np
except ImportError:
    np = None

STILL_EXT = {".png", ".jpg", ".jpeg", ".webp", ".bmp"}
METRICS = ("mean_luma", "std_luma", "black_frac", "white_frac", "colorful", "change", "ref_diff")
OPS = {">=": operator.ge, "<=": operator.le, ">": operator.gt, "<": operator.lt}
BOX_COLORS = ("red", "lime", "cyan", "yellow", "magenta", "orange", "white", "blue")


class BadInput(Exception):
    pass


def log(msg):
    print(msg, file=sys.stderr, flush=True)


def need_tools():
    missing = [t for t in ("ffmpeg", "ffprobe") if not shutil.which(t)]
    if missing:
        raise BadInput("required tool(s) not on PATH: " + ", ".join(missing))


def probe(path):
    res = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                          "stream=width,height:format=duration", "-of", "json", str(path)],
                         capture_output=True, text=True)
    try:
        info = json.loads(res.stdout)
        s = info["streams"][0]
        dur = info.get("format", {}).get("duration")
        return int(s["width"]), int(s["height"]), float(dur) if dur not in (None, "N/A") else None
    except (ValueError, KeyError, IndexError):
        raise BadInput("ffprobe could not read a picture from %s" % path)


def parse_box(text, what):
    try:
        x, y, w, h = [float(p) for p in text.split(",")]
    except ValueError:
        raise BadInput("bad %s %r (want X,Y,W,H, each 0-1)" % (what, text))
    if not (0 <= x < 1 and 0 <= y < 1 and 0 < w <= 1 and 0 < h <= 1
            and x + w <= 1.0001 and y + h <= 1.0001):
        raise BadInput("%s %r must stay inside the frame, values 0-1" % (what, text))
    return (x, y, w, h)


def load_rois(args):
    rois = {}
    if args.profile:
        p = Path(args.profile)
        if not p.is_file():
            raise BadInput("profile not found: %s" % p)
        for n, line in enumerate(p.read_text().splitlines(), 1):
            line = line.split("#", 1)[0].strip()
            if not line:
                continue
            parts = line.split("\t") if "\t" in line else line.split()
            if len(parts) != 5:
                raise BadInput("%s:%d: want name x y w h" % (p, n))
            rois[parts[0]] = parse_box(",".join(parts[1:]), "%s:%d" % (p, n))
    for spec in args.roi or []:
        name, sep, box = spec.partition("=")
        if not sep or not re.fullmatch(r"[A-Za-z0-9_\-]+", name):
            raise BadInput("bad --roi %r (want NAME=X,Y,W,H)" % spec)
        rois[name] = parse_box(box, "--roi " + name)
    return rois or {"full": (0.0, 0.0, 1.0, 1.0)}


def parse_flags(specs, rois):
    flags = []
    for spec in specs or []:
        m = re.fullmatch(r"\s*(?:([A-Za-z0-9_\-]+)\.)?([a-z_]+)\s*(>=|<=|>|<)\s*(-?[0-9.]+)\s*", spec)
        if not m:
            raise BadInput("bad --flag %r (want ROI.METRIC>VALUE or METRIC>VALUE)" % spec)
        roi, metric, op, value = m.groups()
        if metric not in METRICS:
            raise BadInput("--flag %r: unknown metric %r (one of %s)" % (spec, metric, ", ".join(METRICS)))
        if roi and roi not in rois:
            raise BadInput("--flag %r: no ROI named %r" % (spec, roi))
        flags.append({"text": spec.strip(), "roi": roi, "metric": metric, "op": OPS[op], "value": float(value)})
    return flags


def pick_times(args, duration):
    if duration is None:
        raise BadInput("video has no duration; pass --times")
    last = max(0.0, duration - 0.05)
    if args.times:
        try:
            times = [float(t) for t in args.times.split(",") if t.strip()]
        except ValueError:
            raise BadInput("bad --times %r (want comma separated seconds)" % args.times)
        if not times or any(t < 0 for t in times):
            raise BadInput("--times needs one or more seconds >= 0")
    elif args.every:
        if args.every <= 0:
            raise BadInput("--every must be > 0")
        times = [i * args.every for i in range(int(last / args.every) + 1)]
    else:
        if args.count < 1:
            raise BadInput("--count must be >= 1")
        times = [(i + 0.5) * duration / args.count for i in range(args.count)]
    return [round(min(t, last), 3) for t in times]


def even(v):
    return max(2, int(round(v / 2.0)) * 2)


def decode(path, t, aw, ah):
    cmd = ["ffmpeg", "-hide_banner", "-v", "error"]
    if t is not None:
        cmd += ["-ss", str(t)]
    cmd += ["-i", str(path), "-an", "-frames:v", "1", "-vf", "scale=%d:%d" % (aw, ah),
            "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1"]
    res = subprocess.run(cmd, capture_output=True)
    if res.returncode != 0 or len(res.stdout) != aw * ah * 3:
        raise RuntimeError("no frame from %s at %s: %s" % (path, t, res.stderr.decode(errors="replace").strip()))
    return res.stdout


def roi_box(roi, aw, ah):
    x, y, w, h = roi
    x0, y0 = int(math.floor(x * aw)), int(math.floor(y * ah))
    x1, y1 = min(aw, int(math.ceil((x + w) * aw))), min(ah, int(math.ceil((y + h) * ah)))
    return x0, y0, max(x0 + 1, x1), max(y0 + 1, y1)


def roi_pixels(raw, aw, box):
    """(R, G, B, luma) for the ROI, as numpy arrays or flat lists."""
    x0, y0, x1, y1 = box
    if np is not None:
        a = np.frombuffer(raw, dtype=np.uint8).reshape(-1, aw, 3)[y0:y1, x0:x1].astype(np.float32)
        r, g, b = a[..., 0].ravel(), a[..., 1].ravel(), a[..., 2].ravel()
        return r, g, b, 0.2126 * r + 0.7152 * g + 0.0722 * b
    r, g, b = [], [], []
    for yy in range(y0, y1):
        row = raw[(yy * aw + x0) * 3:(yy * aw + x1) * 3]
        r.extend(row[0::3])
        g.extend(row[1::3])
        b.extend(row[2::3])
    return r, g, b, [0.2126 * rr + 0.7152 * gg + 0.0722 * bb for rr, gg, bb in zip(r, g, b)]


def mean_std(v):
    if np is not None:
        return float(v.mean()), float(v.std())
    n = len(v)
    m = sum(v) / n
    return m, math.sqrt(max(0.0, sum((x - m) ** 2 for x in v) / n))


def mean_abs_diff(a, b):
    if a is None or b is None or len(a) != len(b):
        return None
    if np is not None:
        return float(np.abs(a - b).mean())
    return sum(abs(x - y) for x, y in zip(a, b)) / len(a)


def measure(r, g, b, luma, args):
    n = len(luma)
    mean, std = mean_std(luma)
    if np is not None:
        black = float((luma < args.black).sum()) / n
        white = float((luma > args.white).sum()) / n
        rg, yb = r - g, 0.5 * (r + g) - b
    else:
        black = sum(1 for v in luma if v < args.black) / n
        white = sum(1 for v in luma if v > args.white) / n
        rg = [x - y for x, y in zip(r, g)]
        yb = [0.5 * (x + y) - z for x, y, z in zip(r, g, b)]
    mrg, srg = mean_std(rg)
    myb, syb = mean_std(yb)
    colorful = math.sqrt(srg ** 2 + syb ** 2) + 0.3 * math.sqrt(mrg ** 2 + myb ** 2)
    return {"mean_luma": mean, "std_luma": std, "black_frac": black, "white_frac": white, "colorful": colorful}


def check_flags(row, flags):
    hit = []
    for f in flags:
        if f["roi"] and f["roi"] != row["roi"]:
            continue
        v = row.get(f["metric"])
        if v is not None and f["op"](v, f["value"]):
            hit.append(f["text"])
    return hit


def fmt(v):
    if v is None:
        return ""
    if isinstance(v, float):
        return "%.4f" % v if abs(v) < 1 else "%.2f" % v
    return str(v)


COLUMNS = ("source", "time", "roi") + METRICS + ("flags",)


def to_tsv(rows):
    out = ["\t".join(COLUMNS)]
    for r in rows:
        out.append("\t".join(";".join(r[c]) if c == "flags" else fmt(r.get(c)) for c in COLUMNS))
    return "\n".join(out) + "\n"


def frame_vf(roi, tw, th):
    x, y, w, h = roi
    return ("crop=trunc(iw*%.6f/2)*2:trunc(ih*%.6f/2)*2:trunc(iw*%.6f):trunc(ih*%.6f),"
            "scale=%d:%d:force_original_aspect_ratio=decrease,pad=%d:%d:(ow-iw)/2:(oh-ih)/2:color=gray"
            % (w, h, x, y, tw, th, tw, th))


def write_sheet(rows, sources, roi_name, roi, dst, args):
    first = sources[rows[0]["source"]]
    tw = even(args.tile_width)
    th = even(tw * (roi[3] * first["h"]) / (roi[2] * first["w"]))
    cols = min(args.cols, len(rows))
    tmp = Path(tempfile.mkdtemp(prefix=".roi-", dir=str(dst.parent)))
    try:
        for i, r in enumerate(rows):
            cmd = ["ffmpeg", "-hide_banner", "-v", "error", "-y"]
            if r["time"] is not None:
                cmd += ["-ss", str(r["time"])]
            cmd += ["-i", r["source"], "-an", "-frames:v", "1", "-vf", frame_vf(roi, tw, th),
                    str(tmp / ("t%04d.png" % i))]
            res = subprocess.run(cmd, capture_output=True, text=True)
            if res.returncode != 0:
                raise RuntimeError("tile %d failed: %s" % (i, res.stderr.strip()))
        res = subprocess.run(["ffmpeg", "-hide_banner", "-v", "error", "-y", "-framerate", "1",
                              "-i", str(tmp / "t%04d.png"), "-vf",
                              "tile=%dx%d:padding=2:color=black" % (cols, math.ceil(len(rows) / cols)),
                              "-frames:v", "1", str(dst)], capture_output=True, text=True)
        if res.returncode != 0:
            raise RuntimeError("tiling failed: %s" % res.stderr.strip())
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return {"path": str(dst), "roi": roi_name, "tile": [tw, th], "cols": cols,
            "tiles": [{"source": r["source"], "time": r["time"], "flags": r["flags"]} for r in rows]}


def write_preview(src, t, rois, dst, width):
    boxes = []
    for i, (name, (x, y, w, h)) in enumerate(rois.items()):
        boxes.append("drawbox=x=iw*%.6f:y=ih*%.6f:w=iw*%.6f:h=ih*%.6f:color=%s@0.9:t=3"
                     % (x, y, w, h, BOX_COLORS[i % len(BOX_COLORS)]))
    cmd = ["ffmpeg", "-hide_banner", "-v", "error", "-y"]
    if t is not None:
        cmd += ["-ss", str(t)]
    cmd += ["-i", str(src), "-an", "-frames:v", "1", "-vf", ",".join(["scale=%d:-2" % width] + boxes), str(dst)]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError("preview failed: %s" % res.stderr.strip())
    return {"path": str(dst), "colors": {n: BOX_COLORS[i % len(BOX_COLORS)] for i, n in enumerate(rois)}}


def out_path(text, suffixes, what, force):
    if not text:
        return None
    p = Path(text)
    if p.suffix.lower() not in suffixes:
        raise BadInput("%s must end in %s" % (what, " or ".join(suffixes)))
    if p.exists() and not force:
        raise BadInput("%s exists (use --force to replace)" % p)
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("src", nargs="+", help="stills and/or videos (never modified)")
    ap.add_argument("--roi", action="append", metavar="NAME=X,Y,W,H", help="normalized region, repeatable")
    ap.add_argument("--profile", metavar="TSV", help="ROI profile: name x y w h per line")
    pick = ap.add_mutually_exclusive_group()
    pick.add_argument("--every", type=float, metavar="SECONDS", help="videos: one frame every SECONDS")
    pick.add_argument("--times", metavar="T1,T2,...", help="videos: explicit times in seconds")
    pick.add_argument("--count", type=int, default=12, help="videos: evenly spaced frames (default 12)")
    ap.add_argument("--analysis-width", type=int, default=240, help="decode width for measuring (default 240)")
    ap.add_argument("--black", type=float, default=16, help="luma below this is black (default 16)")
    ap.add_argument("--white", type=float, default=235, help="luma above this is white (default 235)")
    ap.add_argument("--ref", metavar="STILL", help="known-good still; adds ref_diff per ROI")
    ap.add_argument("--flag", action="append", metavar="ROI.METRIC>VALUE", help="mark rows, repeatable")
    ap.add_argument("--fail-on-flag", action="store_true", help="exit 3 when any flag fired")
    ap.add_argument("--all", action="store_true", help="print every row, not just flagged ones")
    ap.add_argument("--out", metavar="FILE", help="write every row (.tsv or .json)")
    ap.add_argument("--sheet", metavar="PNG", help="contact sheet of one ROI's crops")
    ap.add_argument("--sheet-roi", metavar="NAME", help="ROI for --sheet (default the first)")
    ap.add_argument("--sheet-flagged", action="store_true", help="--sheet holds flagged rows only")
    ap.add_argument("--cols", type=int, default=6, help="sheet tiles per row (default 6)")
    ap.add_argument("--tile-width", type=int, default=160, help="sheet tile width (default 160)")
    ap.add_argument("--preview", metavar="PNG", help="first frame with every ROI outlined")
    ap.add_argument("--preview-width", type=int, default=360, help="preview width (default 360)")
    ap.add_argument("--force", action="store_true", help="replace existing outputs")
    ap.add_argument("--json", action="store_true", help="print JSON instead of a summary + TSV")
    args = ap.parse_args()
    try:
        return run(args)
    except BadInput as e:
        log("error: %s" % e)
        return 2
    except RuntimeError as e:
        log("error: %s" % e)
        return 1


def run(args):
    need_tools()
    rois = load_rois(args)
    flags = parse_flags(args.flag, rois)
    if args.analysis_width < 8 or args.tile_width < 8 or args.cols < 1:
        raise BadInput("--analysis-width, --tile-width >= 8 and --cols >= 1 required")
    sheet_roi = args.sheet_roi or next(iter(rois))
    if sheet_roi not in rois:
        raise BadInput("--sheet-roi %r is not a ROI" % sheet_roi)
    out = out_path(args.out, (".tsv", ".json"), "--out", args.force)
    sheet = out_path(args.sheet, (".png",), "--sheet", args.force)
    preview = out_path(args.preview, (".png",), "--preview", args.force)

    sources, frames = {}, []
    for s in args.src:
        p = Path(s)
        if not p.is_file():
            raise BadInput("input not found: %s" % p)
        w, h, dur = probe(p)
        still = p.suffix.lower() in STILL_EXT
        sources[str(p)] = {"w": w, "h": h, "still": still}
        for t in ([None] if still else pick_times(args, dur)):
            frames.append((str(p), t))

    ref = {}
    if args.ref:
        rp = Path(args.ref)
        if not rp.is_file():
            raise BadInput("--ref not found: %s" % rp)
        rw, rh, _ = probe(rp)
        aw = even(args.analysis_width)
        ah = even(aw * rh / rw)
        raw = decode(rp, None, aw, ah)
        for name, roi in rois.items():
            ref[name] = roi_pixels(raw, aw, roi_box(roi, aw, ah))[3]

    rows, prev, skipped = [], {}, []
    for i, (src, t) in enumerate(frames):
        info = sources[src]
        aw = even(args.analysis_width)
        ah = even(aw * info["h"] / info["w"])
        log("frame %d/%d %s%s" % (i + 1, len(frames), Path(src).name, "" if t is None else " @%.2fs" % t))
        try:
            raw = decode(src, t, aw, ah)
        except RuntimeError as e:
            skipped.append({"source": src, "time": t, "error": str(e).splitlines()[-1][:200]})
            log("skip: %s" % skipped[-1]["error"])
            continue
        chain = src if not info["still"] else "<stills>"
        for name, roi in rois.items():
            r, g, b, luma = roi_pixels(raw, aw, roi_box(roi, aw, ah))
            row = {"source": src, "time": t, "roi": name}
            row.update(measure(r, g, b, luma, args))
            row["change"] = mean_abs_diff(luma, prev.get((chain, name)))
            row["ref_diff"] = mean_abs_diff(luma, ref.get(name)) if ref else None
            prev[(chain, name)] = luma
            row["flags"] = check_flags(row, flags)
            rows.append(row)

    if not rows:
        raise RuntimeError("no frame could be decoded (%d skipped)" % len(skipped))
    flagged = [r for r in rows if r["flags"]]
    result = {"ok": not skipped, "frames": len(frames), "rois": {n: list(b) for n, b in rois.items()},
              "rows": len(rows), "flagged": len(flagged), "skipped": skipped, "numpy": np is not None}
    if out:
        out.write_text(json.dumps(rows, indent=1) if out.suffix == ".json" else to_tsv(rows))
        result["out"] = str(out)
    if preview:
        result["preview"] = write_preview(frames[0][0], frames[0][1], rois, preview, args.preview_width)
    if sheet:
        pool = [r for r in rows if r["roi"] == sheet_roi and (r["flags"] or not args.sheet_flagged)]
        if pool:
            result["sheet"] = write_sheet(pool, sources, sheet_roi, rois[sheet_roi], sheet, args)
        else:
            result["sheet"] = None
            log("no rows for --sheet (nothing flagged?); no sheet written")

    shown = rows if args.all else flagged
    if args.json:
        result["shown"] = shown
        print(json.dumps(result))
    else:
        log("%d frames x %d ROIs = %d rows, %d flagged, %d frames skipped%s"
            % (len(frames), len(rois), len(rows), len(flagged), len(skipped),
               ", all rows in %s" % out if out else ""))
        for k in ("preview", "sheet"):
            if result.get(k):
                log("%s %s" % (k, result[k]["path"]))
        sys.stdout.write(to_tsv(shown))
    if flagged and args.fail_on_flag:
        return 3
    return 1 if skipped else 0


if __name__ == "__main__":
    sys.exit(main())
