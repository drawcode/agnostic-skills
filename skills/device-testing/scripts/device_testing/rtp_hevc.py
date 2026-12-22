#!/usr/bin/env python3
"""RTP/HEVC capture -> Annex-B .h265 plus the real time of every frame, then an mp4 at true speed.

usage: rtp_hevc.py IN.rtp OUT.mp4 [--keep] [--json]
Exit codes: 0 ok, 1 failed, 2 bad arguments.

Input is the capture `ios_stream_capture.py` (or pymobiledevice3's start-video-stream) writes:
[4-byte BE length][RTP or RTCP packet] ... Stdlib only; ffmpeg does the encode.

Why not pymobiledevice3's misc/rtp_dump.py + `ffmpeg -f hevc`: that keeps arrival order, drops
the RTP timestamps and leaves Apple's 14-byte slice trailer in, so ffmpeg plays the frames at a
made-up 25 fps. The device's RTP clock is 24 kHz (RTCP sender reports: 24000 ticks per NTP
second, measured 2026-12-13), frames come 400 ticks (1/60 s) apart while the screen changes,
and nothing comes while it is still. This orders packets by sequence number, cuts access units
by timestamp, and gives every frame its real time, so a still screen holds for as long as it
really did.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile

START = b"\x00\x00\x00\x01"
NAL_AP, NAL_FU = 48, 49
VCL_MAX = 31  # NAL types 0..31 are coded slices
# Apple's DisplayService appends this after the last fragment of each coded slice; pymobiledevice3's
# live viewer strips it too (screen_stream._DISPLAYSERVICE_NAL_TRAILER).
TRAILER = bytes.fromhex("04f00ac0000003000004ec0ab003")
DEFAULT_CLOCK = 24000


def read_packets(path):
    with open(path, "rb") as f:
        data = f.read()
    i, out = 0, []
    while i + 4 <= len(data):
        n = int.from_bytes(data[i:i + 4], "big")
        i += 4
        if i + n > len(data):
            break  # a packet cut off by the stop
        out.append(data[i:i + n])
        i += n
    return out


def clock_rate(rtcp):
    """Ticks per second from the first and last RTCP sender reports (PT 200), else the default."""
    srs = []
    for p in rtcp:
        if len(p) >= 20 and p[1] == 200:
            ntp = int.from_bytes(p[8:16], "big") / 2 ** 32
            srs.append((ntp, int.from_bytes(p[16:20], "big")))
    if len(srs) >= 2 and srs[-1][0] - srs[0][0] >= 1:
        rate = ((srs[-1][1] - srs[0][1]) & 0xFFFFFFFF) / (srs[-1][0] - srs[0][0])
        for known in (24000, 30000, 48000, 60000, 90000):
            if abs(rate - known) / known < 0.02:
                return known
        return rate
    return DEFAULT_CLOCK


def unwrap(values, bits):
    """Extend wrapping counters (16-bit sequence, 32-bit timestamp) to a monotonic integer."""
    span, half = 1 << bits, 1 << (bits - 1)
    out, base, prev = [], 0, None
    for v in values:
        if prev is not None:
            d = v - prev
            if d < -half:
                base += span
            elif d > half:
                base -= span
        prev = v
        out.append(v + base)
    return out


def payload(p):
    cc = p[0] & 0x0F
    h = 12 + cc * 4
    if p[0] & 0x10:
        h += 4 + int.from_bytes(p[h + 2:h + 4], "big") * 4
    end = len(p)
    if p[0] & 0x20 and end > h:  # padding: the last byte counts the pad bytes
        end -= p[-1]
    return p[h:end]


def depacketize(packets):
    """-> (annexb bytes, [frame ticks], stats). One frame per RTP timestamp that carries a slice."""
    rtp = [p for p in packets if len(p) >= 12 and not 64 <= (p[1] & 0x7F) <= 95]
    rtcp = [p for p in packets if len(p) >= 8 and 64 <= (p[1] & 0x7F) <= 95]
    if not rtp:
        raise RuntimeError("no RTP packets in the capture")
    ssrc = max(set(p[8:12] for p in rtp), key=lambda s: sum(1 for p in rtp if p[8:12] == s))
    rtp = [p for p in rtp if p[8:12] == ssrc]
    seqs = unwrap([int.from_bytes(p[2:4], "big") for p in rtp], 16)
    order = sorted(range(len(rtp)), key=lambda k: seqs[k])
    stats = {"rtp": len(rtp), "rtcp": len(rtcp), "reordered": sum(1 for a, b in zip(order, order[1:]) if b < a),
             "duplicates": 0, "lost": 0, "dropped_frames": 0}
    ts_all = unwrap([int.from_bytes(rtp[k][4:8], "big") for k in order], 32)

    frames, cur, cur_ts, fu, broken, last_seq = [], [], None, bytearray(), False, None
    has_vcl = False

    def flush():
        nonlocal cur, has_vcl, broken
        if cur and has_vcl and not broken:
            frames.append((cur_ts, b"".join(cur)))
        elif cur and has_vcl:
            stats["dropped_frames"] += 1
        cur, has_vcl, broken = [], False, False

    for idx, k in enumerate(order):
        seq = seqs[k]
        if last_seq is not None:
            if seq == last_seq:
                stats["duplicates"] += 1
                continue
            if seq != last_seq + 1:
                stats["lost"] += seq - last_seq - 1
                broken, fu = True, bytearray()
        last_seq = seq
        ts = ts_all[idx]
        if cur_ts is not None and ts != cur_ts:
            flush()
        cur_ts = ts
        pl = payload(rtp[k])
        if len(pl) < 3:
            continue
        typ = (pl[0] >> 1) & 0x3F
        if typ == NAL_AP:
            i = 2
            while i + 2 <= len(pl):
                n = int.from_bytes(pl[i:i + 2], "big")
                i += 2
                nal = pl[i:i + n]
                i += n
                if nal:
                    has_vcl |= ((nal[0] >> 1) & 0x3F) <= VCL_MAX
                    cur.append(START + nal)
        elif typ == NAL_FU:
            fh = pl[2]
            if fh & 0x80:
                fu = bytearray(bytes([(pl[0] & 0x81) | ((fh & 0x3F) << 1), pl[1]]) + pl[3:])
            elif fu:
                fu.extend(pl[3:])
            else:
                broken = True  # a middle fragment without its start
                continue
            if fh & 0x40:
                nal = bytes(fu)
                if nal.endswith(TRAILER):
                    nal = nal[:-len(TRAILER)]
                has_vcl |= (fh & 0x3F) <= VCL_MAX
                cur.append(START + nal)
                fu = bytearray()
        else:
            nal = pl[:-len(TRAILER)] if pl.endswith(TRAILER) else pl
            has_vcl |= typ <= VCL_MAX
            cur.append(START + nal)
    flush()
    if not frames:
        raise RuntimeError("no complete frames in the capture")
    stats["frames"] = len(frames)
    stats["clock"] = clock_rate(rtcp)
    # The device sends nothing while the screen is still, but its sender reports keep coming, so the
    # last report says how long the final still screen lasted.
    first = frames[0][0]
    end = frames[-1][0]
    for p in rtcp:
        if len(p) >= 20 and p[1] == 200:
            d = (int.from_bytes(p[16:20], "big") - first) & 0xFFFFFFFF
            if d < 0x80000000:
                end = max(end, first + d)
    stats["tail_seconds"] = round((end - frames[-1][0]) / stats["clock"], 2)
    return b"".join(f[1] for f in frames), [f[0] for f in frames], stats


def pts_expression(ticks, clock, fps=60):
    """setpts expression giving frame N its real time (seconds from the first frame): N/fps plus a
    step wherever the real time drifts more than half a frame from that (a pause in the stream)."""
    times = [(t - ticks[0]) / clock for t in ticks]
    terms, offset = [], 0.0
    for n, t in enumerate(times):
        if abs((n / fps + offset) - t) > 0.5 / fps:
            step = t - n / fps - offset
            terms.append(f"gte(N\\,{n})*{step:.6f}")
            offset += step
    return "(N/%d%s)/TB" % (fps, "".join("+" + x for x in terms)), times[-1], len(terms)


def encode(h265, ticks, clock, out, tail=0.0, fps_out=30):
    expr, length, steps = pts_expression(ticks, clock)
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("ffmpeg not found")
    vf = f"setpts={expr},scale=trunc(iw/2)*2:trunc(ih/2)*2"
    if tail > 0.05:
        vf += f",tpad=stop_mode=clone:stop_duration={tail:.3f}"
    with tempfile.NamedTemporaryFile("w", suffix=".vf", delete=False, encoding="utf-8") as f:
        f.write(vf)
        script = f.name
    try:
        cmd = [ffmpeg, "-y", "-loglevel", "error", "-f", "hevc", "-r", "60", "-i", h265,
               "-/vf", script, "-fps_mode", "cfr", "-r", str(fps_out),
               "-c:v", "libx264", "-pix_fmt", "yuv420p", "-movflags", "+faststart", out]
        res = subprocess.run(cmd, capture_output=True, text=True)
        if res.returncode != 0:
            raise RuntimeError("ffmpeg failed: " + res.stderr.strip()[-400:])
    finally:
        os.remove(script)
    return {"seconds": round(length + max(tail, 0.0), 2), "pause_steps": steps, "fps_out": fps_out}


def convert(rtp_path, out_mp4, keep=False):
    data, ticks, stats = depacketize(read_packets(rtp_path))
    h265 = os.path.splitext(out_mp4)[0] + ".h265"
    with open(h265, "wb") as f:
        f.write(data)
    try:
        stats.update(encode(h265, ticks, stats["clock"], out_mp4, stats["tail_seconds"]))
        with open(os.path.splitext(out_mp4)[0] + ".frames.json", "w", encoding="utf-8", newline="\n") as f:
            json.dump({"clock": stats["clock"], "frame_seconds":
                       [round((t - ticks[0]) / stats["clock"], 4) for t in ticks]}, f)
            f.write("\n")
    finally:
        if not keep:
            os.remove(h265)
    stats["mp4"] = out_mp4
    return stats


def main(argv):
    if not argv or argv[0] in ("-h", "--help"):
        print(__doc__)
        return 0 if argv else 2
    args = [a for a in argv if not a.startswith("--")]
    if len(args) != 2:
        print(__doc__, file=sys.stderr)
        return 2
    try:
        stats = convert(args[0], args[1], keep="--keep" in argv)
    except (OSError, RuntimeError) as e:
        print(json.dumps({"ok": False, "error": str(e)}) if "--json" in argv else f"error: {e}", file=sys.stderr)
        return 1
    print(json.dumps(dict(ok=True, **stats)) if "--json" in argv else
          f"{stats['mp4']}: {stats['frames']} frames, {stats['seconds']} s real time, "
          f"lost {stats['lost']} packets, dropped {stats['dropped_frames']} frames")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
