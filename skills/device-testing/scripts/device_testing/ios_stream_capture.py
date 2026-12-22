#!/usr/bin/env python3
"""CoreDevice screen-stream capture for iOS 27+, run with pymobiledevice3's own Python by `record start`.

usage: ios_stream_capture.py OUTPUT.rtp [SECONDS]     (--help prints this; there is no --json mode)
Exit codes: 0 ok (stopped by SIGINT/SIGTERM or after SECONDS), 1 failed, 2 bad arguments.
The device comes from PYMOBILEDEVICE3_UDID, and the tunnel is resolved like any pymobiledevice3 command.

Same file format as `pymobiledevice3 developer core-device display start-video-stream`
([4-byte BE length][RTP/RTCP packet] ...), with one difference: this sends an RTCP Receiver Report
every second. The device's streamConfig sets RTCPTimeoutEnabled with a 20 s interval, and the stock
command sends none, so the device stops streaming about 20 s in (measured 2026-12-13: the file stops
growing at 20 s on a 45 s capture). The report format is the one pymobiledevice3's own live
viewer sends (ScreenStreamServer._build_rtcp_rr).
"""
import sys

if len(sys.argv) not in (2, 3) or sys.argv[1] in ("-h", "--help"):  # before the imports: plain python3 can print this
    print(__doc__)
    sys.exit(0 if sys.argv[1:2] in (["-h"], ["--help"]) else 2)

import asyncio  # noqa: E402
import contextlib  # noqa: E402
import logging  # noqa: E402
import signal  # noqa: E402
import struct  # noqa: E402
from pathlib import Path  # noqa: E402

from pymobiledevice3.remote.core_device import screen_stream  # noqa: E402
from pymobiledevice3.remote.core_device.display_service import DisplayService  # noqa: E402

logger = logging.getLogger("ios_stream_capture")


def receiver_report(ours, device, highest_seq):
    """RTCP RR (one report block) + empty-CNAME SDES, byte-for-byte what pymobiledevice3's viewer sends."""
    rr = struct.pack("!BBHII BBBB IIII", 0x81, 0xC9, 7, ours, device, 0, 0, 0, 0,
                     highest_seq & 0xFFFFFFFF, 0, 0, 0)
    sdes = struct.pack("!BBHI BBBB", 0x81, 0xCA, 2, ours, 0x01, 0x00, 0x00, 0x00)
    return rr + sdes


async def capture(rsd, output_path, *, display_id=1, duration=5.0, receiver_port=0):
    sender_ip = rsd.service.address[0]
    captured = 0
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    async with DisplayService(rsd) as service:
        transport, receiver_ip = screen_stream.open_media_receiver(
            service, (8 * 1024 * 1024, 4 * 1024 * 1024), bind_port=receiver_port)
        logger.info("Listening for RTP on [%s]:%s", receiver_ip, transport.port)
        try:
            answer = await service.start_video_stream(receiver_ip=receiver_ip, receiver_port=transport.port,
                                                      sender_ip=sender_ip, display_id=display_id)
            cfg = answer.get("connection", {}).get("streamConfig", {})
            source_port = int(cfg.get("SourcePort", 0))
            ours, device = int(cfg.get("RemoteSSRC", 0)), int(cfg.get("LocalSSRC", 0))  # device's perspective
            if not (source_port and ours and device):
                logger.warning("no RTCP fields in streamConfig (SourcePort=%s); the device will stop at ~20 s",
                               source_port)
            state = {"seq": 0, "cycles": 0, "last": None, "got": 0}

            async def reports():
                while not stop.is_set():
                    await asyncio.sleep(1.0)
                    if state["got"] and source_port and ours and device:
                        with contextlib.suppress(OSError):
                            await transport.sendto(receiver_report(ours, device, state["cycles"] | state["seq"]),
                                                   sender_ip, source_port)

            rr_task = asyncio.create_task(reports())
            logger.info("Stream started; recording up to %.0fs (SIGINT stops)", duration)
            with open(output_path, "wb") as fp:
                deadline = loop.time() + duration
                while not stop.is_set() and loop.time() < deadline:
                    recv = asyncio.ensure_future(transport.recv())
                    halt = asyncio.ensure_future(stop.wait())
                    done, _ = await asyncio.wait({recv, halt}, timeout=deadline - loop.time(),
                                                 return_when=asyncio.FIRST_COMPLETED)
                    halt.cancel()
                    if recv not in done:
                        recv.cancel()
                        break
                    data = recv.result()
                    fp.write(len(data).to_bytes(4, "big") + data)
                    fp.flush()
                    captured += 1
                    if len(data) >= 12 and not 64 <= (data[1] & 0x7F) <= 95:
                        seq = int.from_bytes(data[2:4], "big")
                        if state["last"] is not None and seq < state["last"] and state["last"] - seq > 0x8000:
                            state["cycles"] += 0x10000
                        state["last"] = seq
                        state["seq"] = seq
                        state["got"] += 1
            rr_task.cancel()
            logger.info("Captured %d packets to %s", captured, output_path)
            with contextlib.suppress(Exception):
                await service.stop_media_stream(stop_all=True)
        finally:
            transport.close()
    return captured


def main():
    out = Path(sys.argv[1]).resolve()
    seconds = sys.argv[2] if len(sys.argv) == 3 else "7200"
    # Run the stock CLI command so the device and tunnel resolve exactly as they do for every other
    # pymobiledevice3 call; only the capture function differs.
    from pymobiledevice3.cli.developer import core_device as cli_core_device
    cli_core_device.capture_rtp_to_file = capture
    from pymobiledevice3.__main__ import main as pmd3_main
    sys.argv = ["pymobiledevice3", "developer", "core-device", "display", "start-video-stream",
                str(out), "--duration", seconds]
    return pmd3_main()


if __name__ == "__main__":
    sys.exit(main())
