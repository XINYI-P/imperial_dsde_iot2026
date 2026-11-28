#!/usr/bin/env python3
"""Send a moving colour wave to the coaster's matrix over DDP, to check that it accepts network pixels.

    python3 server/ddp_demo.py 192.168.1.50        (the coaster's IP: send p in the serial monitor)

This is what LedFx does when the coaster is added there as a DDP device with 64 pixels.
"""
import colorsys
import math
import socket
import sys
import time

PORT = 4048


def frame(t):
    """64 RGB pixels, row by row from the top left: rings of colour moving out from the centre."""
    data = bytearray()
    for i in range(64):
        x, y = i % 8 - 3.5, i // 8 - 3.5
        dist = math.hypot(x, y)
        r, g, b = colorsys.hsv_to_rgb((0.55 + 0.12 * math.sin(dist * 0.9 - t * 3)) % 1, 1, 0.5 + 0.5 * math.sin(dist * 1.6 - t * 5))
        data += bytes(int(255 * c) for c in (r, g, b))
    return data


def packet(data):
    # version 1 + push, no sequence, 8-bit RGB, default output, offset 0, length
    return bytes([0x41, 0, 0x0B, 1, 0, 0, 0, 0]) + len(data).to_bytes(2, "big") + bytes(data)


def main():
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    print(f"Sending to {sys.argv[1]}:{PORT} for 15 s (Ctrl+C to stop)")
    start = time.time()
    while time.time() - start < 15:
        sock.sendto(packet(frame(time.time() - start)), (sys.argv[1], PORT))
        time.sleep(1 / 30)
    print("Done. The matrix goes back to its normal display after 1.5 s.")


if __name__ == "__main__":
    main()
