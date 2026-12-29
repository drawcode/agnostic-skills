"""Read a ride file and turn it into a timed list of positions to replay as simulated GPS.

Shared by `device location route` and `ios-sim-harness route`, so both read the same files and take
the same options. Positions are often somebody's real ride: nothing here puts a coordinate in a
message or a summary.
"""
import datetime
import json
import math
import os
import re
import subprocess
import time
from collections import namedtuple

OPTIONS = "[--speed M/S | --recorded] [--track ID] [--from T] [--to T] [--rate X] [--max-stop T] [--dry-run]"
DEFAULT_SPEED = 1.4
STILL_MPS = 0.3  # below this a simulator fix is sent without a speed
LEG_SECONDS = 10.0  # longest stretch one simulator command covers
LEG_TOLERANCE_MPS = 1.0
STOP_RADIUS_M = 8.0  # staying this close to where a stop began counts as standing still

Plan = namedtuple("Plan", "points label dry_run private")


def haversine(la1, lo1, la2, lo2):
    r = 6371000.0
    p1, p2 = math.radians(la1), math.radians(la2)
    a = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lo2 - lo1) / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def parse_seconds(text):
    """'90', '90s', '1.5m', '2m30s', '1h2m', '1:30' or '1:02:00' as seconds."""
    text = str(text).strip().lower()
    if re.match(r"^\d+(:\d+){1,2}(\.\d+)?$", text):
        total = 0.0
        for part in text.split(":"):
            total = total * 60 + float(part)
        return total
    m = re.match(r"^(?:(\d+(?:\.\d+)?)h)?(?:(\d+(?:\.\d+)?)m)?(?:(\d+(?:\.\d+)?)s?)?$", text)
    if not text or not m:
        raise ValueError(f"not a duration: {text!r} (90, 90s, 1.5m, 2m30s, 1:30)")
    hours, minutes, seconds = (float(g or 0) for g in m.groups())
    return hours * 3600 + minutes * 60 + seconds


def _timestamp(text):
    """ISO 8601 as epoch seconds; `fromisoformat` before 3.11 takes neither Z nor 7 decimals."""
    m = re.match(r"^\s*(\d{4})-(\d\d)-(\d\d)[T ](\d\d):(\d\d):(\d\d)(\.\d+)?\s*(Z|[+-]\d\d:?\d\d)?\s*$", text)
    if not m:
        raise ValueError(f"not an ISO 8601 time: {text!r}")
    zone = (m.group(8) or "Z").replace(":", "")
    offset = 0 if zone == "Z" else (1 if zone[0] == "+" else -1) * (int(zone[1:3]) * 3600 + int(zone[3:]) * 60)
    moment = datetime.datetime(*[int(m.group(i)) for i in range(1, 7)], tzinfo=datetime.timezone.utc)
    return moment.timestamp() + float(m.group(7) or 0) - offset


def _read_tracks(path, text, track):
    tracks = {str(t.get("id")): t for t in json.loads(text).get("tracks", [])}
    if not tracks:
        raise ValueError(f"{path}: no tracks[] in this JSON")
    if track is None and len(tracks) == 1:
        track = next(iter(tracks))
    if track not in tracks:
        raise ValueError(f"{path}: pick one with --track: {' '.join(sorted(tracks))}")
    return [(float(p["lat"]), float(p["long"]), _timestamp(p["timestamp"]) if p.get("timestamp") else None)
            for p in tracks[track].get("points", [])]


def _read_gpx(text):
    raw = []
    for m in re.finditer(r"<(trkpt|rtept|wpt)\b([^>]*?)(?:/>|>(.*?)</\1\s*>)", text, re.S):
        lat = re.search(r"""\blat=["']([-\d.]+)["']""", m.group(2))
        lng = re.search(r"""\blon=["']([-\d.]+)["']""", m.group(2))
        if lat and lng:
            at = re.search(r"<time>([^<]+)</time>", m.group(3) or "")
            raw.append((float(lat.group(1)), float(lng.group(1)), _timestamp(at.group(1)) if at else None))
    return raw


def read(path, track=None):
    """[(lat, lng, epoch seconds or None)] from a GPX, a tracks JSON or `lat,lng` CSV lines."""
    with open(path, encoding="utf-8-sig") as f:
        text = f.read()
    if path.lower().endswith(".json"):
        raw = _read_tracks(path, text, track)
    elif track is not None:
        raise ValueError("--track is for a tracks JSON file")
    elif path.lower().endswith(".gpx") or "<gpx" in text[:500]:
        raw = _read_gpx(text)
    else:
        raw = []
        for line in text.splitlines():
            parts = [p for p in re.split(r"[,;\s]+", line.strip()) if p]
            try:
                raw.append((float(parts[0]), float(parts[1]), None))
            except (ValueError, IndexError):
                continue  # a header line
    if len(raw) < 2:
        raise ValueError(f"{path}: need at least two points (GPX trkpt/rtept/wpt, tracks JSON, or `lat,lng` CSV)")
    return raw


def walk(raw, speed):
    """One point per second of travel at a constant `speed`, ignoring any times in the file."""
    points, t = [(raw[0][0], raw[0][1], 0.0)], 0.0
    for (la1, lo1, _), (la2, lo2, _) in zip(raw, raw[1:]):
        meters = haversine(la1, lo1, la2, lo2)
        steps = max(1, round(meters / speed))
        for i in range(1, steps + 1):
            t += meters / speed / steps
            points.append((la1 + (la2 - la1) * i / steps, lo1 + (lo2 - lo1) * i / steps, t))
    return points


def recorded(raw):
    """The file's own pace: [(lat, lng, seconds from the first point)]."""
    if any(t is None for _, _, t in raw):
        raise ValueError("--recorded needs a time on every point (GPX <time> or tracks JSON)")
    ordered = sorted(raw, key=lambda p: p[2])
    return [(la, lo, t - ordered[0][2]) for la, lo, t in ordered]


def at_time(points, t):
    """Position at `t` seconds, on the straight line between the neighbouring points."""
    lo, hi = 0, len(points) - 1
    if t <= points[0][2]:
        return points[0][:2]
    if t >= points[hi][2]:
        return points[hi][:2]
    while hi - lo > 1:
        mid = (lo + hi) // 2
        if points[mid][2] <= t:
            lo = mid
        else:
            hi = mid
    (la1, lo1, t1), (la2, lo2, t2) = points[lo], points[hi]
    share = (t - t1) / (t2 - t1) if t2 > t1 else 1.0
    return la1 + (la2 - la1) * share, lo1 + (lo2 - lo1) * share


def window(points, start=None, end=None):
    """The part between `start` and `end` seconds into the ride, re-timed from 0."""
    start = 0.0 if start is None else start
    end = points[-1][2] if end is None else min(end, points[-1][2])
    if start >= end:
        raise ValueError(f"empty window: the ride is {points[-1][2]:.0f}s long")
    inside = [p for p in points if start < p[2] < end]
    edges = [at_time(points, start) + (start,)] + inside + [at_time(points, end) + (end,)]
    return [(la, lo, t - start) for la, lo, t in edges]


def shorten_stops(points, max_stop):
    """Squeeze every stretch spent standing still to at most `max_stop` seconds."""
    out, i, cut = [points[0]], 0, 0.0
    while i < len(points) - 1:
        j = i
        while j + 1 < len(points) and haversine(*points[i][:2], *points[j + 1][:2]) <= STOP_RADIUS_M:
            j += 1
        span = points[j][2] - points[i][2]
        if j > i and span > max_stop:
            for k in range(i + 1, j + 1):
                into = (points[k][2] - points[i][2]) * max_stop / span
                out.append((points[k][0], points[k][1], points[i][2] - cut + into))
            cut += span - max_stop
            i = j
        else:
            i += 1
            out.append((points[i][0], points[i][1], points[i][2] - cut))
    return out


def every_second(points):
    """Resample to one point a second, keeping the last."""
    end = points[-1][2]
    times = [float(s) for s in range(int(end) + 1)]
    if end - times[-1] > 1e-6:
        times.append(end)
    return [at_time(points, t) + (t,) for t in times]


def speeds(points):
    """m/s over each step, as the replay moves."""
    return [haversine(*a[:2], *b[:2]) / (b[2] - a[2]) for a, b in zip(points, points[1:]) if b[2] - a[2] >= 0.5]


def summary(points):
    values = sorted(speeds(points)) or [0.0]
    half = len(values) // 2
    median = values[half] if len(values) % 2 else (values[half - 1] + values[half]) / 2
    meters = sum(haversine(*a[:2], *b[:2]) for a, b in zip(points, points[1:]))
    return (f"{len(points)} points, {points[-1][2]:.0f}s, {meters:.0f} m, speed m/s min {values[0]:.1f} "
            f"median {median:.1f} max {values[-1]:.1f}")


def from_args(args):
    """Parse `<file> [OPTIONS]` into a Plan; ValueError (never naming a position) on a bad one."""
    args = list(args)
    values, flags = {}, set()
    rest = []
    while args:
        a = args.pop(0)
        if a in ("--speed", "--track", "--from", "--to", "--rate", "--max-stop"):
            if not args:
                raise ValueError(f"{a} needs a value")
            values[a] = args.pop(0)
        elif a in ("--recorded", "--dry-run"):
            flags.add(a)
        elif a.startswith("--"):
            raise ValueError(f"unknown option {a}")
        else:
            rest.append(a)
    if len(rest) != 1 or not os.path.isfile(rest[0]):
        raise ValueError(f"usage: route <gpx|csv|json> {OPTIONS}")
    pace = "--recorded" in flags
    if pace and "--speed" in values:
        raise ValueError("--speed and --recorded are two different paces; pick one")
    if not pace and ("--rate" in values or "--max-stop" in values):
        raise ValueError("--rate and --max-stop change recorded times: add --recorded")
    speed = float(values.get("--speed", DEFAULT_SPEED))
    rate = float(values.get("--rate", 1))
    if speed <= 0 or rate <= 0:
        raise ValueError("--speed and --rate must be above 0")
    start, end, max_stop = (parse_seconds(values[k]) if k in values else None
                            for k in ("--from", "--to", "--max-stop"))

    raw = read(rest[0], values.get("--track"))
    points = recorded(raw) if pace else walk(raw, speed)
    if start is not None or end is not None:
        points = window(points, start, end)
    if pace:
        if max_stop is not None:
            points = shorten_stops(points, max_stop)
        points = every_second([(la, lo, t / rate) for la, lo, t in points])
    label = f"recorded pace x{rate:g}" if pace else f"{speed} m/s"
    # A ride somebody recorded: its positions stay out of the output.
    private = pace or rest[0].lower().endswith(".json")
    return Plan(points, label, "--dry-run" in flags, private)


def legs(points, longest, tolerance=LEG_TOLERANCE_MPS):
    """Cut a route into [(first, last, m/s)] stretches steady enough to move at one speed: every step
    within `tolerance` of the stretch's own average and no longer than `longest` seconds. A stretch
    standing still has speed 0."""
    def step(i):
        (la1, lo1, t1), (la2, lo2, t2) = points[i], points[i + 1]
        meters = haversine(la1, lo1, la2, lo2)
        return meters, t2 - t1, meters / (t2 - t1) if t2 > t1 else 0.0

    out, i = [], 0
    while i < len(points) - 1:
        meters, seconds, first = step(i)
        still, j, seen = first < STILL_MPS, i + 1, [first]
        while j < len(points) - 1:
            more, span, speed = step(j)
            if still != (speed < STILL_MPS):
                break
            if not still:
                mean = (meters + more) / (seconds + span)
                if seconds + span > longest or any(abs(v - mean) > tolerance for v in seen + [speed]):
                    break
            meters, seconds, j = meters + more, seconds + span, j + 1
            seen.append(speed)
        out.append((i, j, 0.0 if still else meters / seconds))
        i = j
    return out


def simctl_play(udid, points, longest=LEG_SECONDS, run=subprocess.run, clock=time.time, sleep=time.sleep):
    """Replay `points` on an iOS simulator and `clear` it afterwards, however this ends.

    Seen on iOS 26.2: `set` delivers no speed or course, and one `start` holds one speed. So the
    route goes as one `start` per steady stretch (a fix a second, with speed and course), and standing
    still as a `set`. Every new `start` also makes the app's location manager fail once and MapKit's
    dot blink grey, so a shorter `longest` follows the speed closer and blinks more.
    """
    def location(*args, **kw):
        run(["xcrun", "simctl", "location", udid, *args], check=True, capture_output=True, **kw)

    def pair(p):
        return f"{p[0]:.7f},{p[1]:.7f}"

    begin = clock()

    def until(seconds):
        sleep(max(0, begin + seconds - clock()))

    try:
        for first, last, speed in legs(points, longest):
            until(points[first][2])
            if speed < STILL_MPS:
                location("set", pair(points[first]))
            else:
                location("start", f"--speed={speed:.2f}", "--interval=1", "-",
                         input="\n".join(pair(p) for p in points[first:last + 1]).encode())
        until(points[-1][2])
        location("set", pair(points[-1]))  # arrive, and read 0 while still being somewhere
        sleep(1)
    finally:
        location("clear")
