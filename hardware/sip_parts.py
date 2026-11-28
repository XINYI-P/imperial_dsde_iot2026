"""Sip coaster enclosure, version 1. All sizes in mm; z = 0 is the table.

Parts: base (fixed), tray + spacer (screwed to the load cell's free end),
top plate (sits on the tray's ring, holds the cup).
Run: python3 sip_parts.py  ->  writes one STL per part into ./stl
"""
import sys
from pathlib import Path
import numpy as np
from sdfcad import Grid, U, D, I, box, cyl, ycyl, prism, rrect2, circle2, wedge, zrange, surface_nets, check, save_stl

# ---- measured parts ----
BOARD = 82.0            # expansion board, square
BOARD_HOLES = 76.5      # mounting-hole spacing
BOARD_TOP = 43.0        # highest wire above the table, board resting on the floor
USB_FROM_LEFT = 51.5    # USB port centre from the board's left edge
CELL_L, CELL_W = 80.0, 12.0
CELL_HOLES = (4.5, 20.0)    # hole centres from each end (measured: 40 mm between the two middle holes, 15.5 mm pitch)
CUP_BASE = 75.0
MATRIX = 70.0
MATRIX_STACK = 3.2      # PCB + LEDs

# ---- layout ----
# round base; board and load cell side by side, centred so the board's far corners just clear the wall
BASE_R, WALL, FLOOR, GAP = 71.5, 3.5, 3.0, 2.5   # GAP: tray to wall, all round
IN = BASE_R - WALL                        # 68
BX0, BY0 = -51.5, -BOARD / 2              # board left edge, front (USB) edge
BCX, BCY = BX0 + BOARD / 2, 0.0           # board centre
CELL_X = 43.0                             # load cell axis
CELL_Y0, CELL_Y1 = -CELL_L / 2 - 5, CELL_L / 2 - 5   # M4 (free) end at -y, M5 (fixed, wired) end at +y; inner M5 hole stays at y = 15
M5_Y = [CELL_Y1 - h for h in CELL_HOLES]
M4_Y = [CELL_Y0 + h for h in CELL_HOLES]

TRAY_BOT = BOARD_TOP + 5.0                # 48: 5 mm above the wires
TRAY_T = 3.0
TRAY_TOP = TRAY_BOT + TRAY_T              # 51
SPACER_T = 4.0
CELL_TOP = TRAY_BOT - SPACER_T            # 44
CELL_BOT = CELL_TOP - CELL_W              # 32: top of the fixed column
STOP_GAP = 0.6                            # overload stop below the free end
WALL_TOP = TRAY_TOP + 1.0                 # 52

POST_H = 4.0                              # room for the matrix wires underneath
MATRIX_BOT = TRAY_TOP + POST_H            # 55
PLATE_BOT = MATRIX_BOT + MATRIX_STACK + 0.2   # 58.4
PLATE_T, PLATE_R = 3.0, 50.0
RING_IN, RING_OUT, LIP_IN, LIP_TOP = 46.5, 51.6, PLATE_R + 0.4, PLATE_BOT + 1.6
NOTCH = (-44.0, -8.0)                     # gap in the ring over the two M4 screw heads



def outline(g, inset=0.0):
    return circle2(g, 0, 0, BASE_R - inset)


def base(h):
    g = Grid((-BASE_R - 9, -BASE_R - 9, -1), (BASE_R + 9, BASE_R + 9, WALL_TOP + 1), h)
    body = prism(g, outline(g), 0, WALL_TOP)
    f = D(body, prism(g, outline(g, WALL), FLOOR, WALL_TOP + 2))

    # fixed column under the M5 end, merged into the right-hand wall for stiffness
    # (the top pad stops short of the load cell's flexing middle; the body below is wider for the screw pockets)
    f = U(f, I(box(g, CELL_X - 8, 80, M5_Y[1] - 4, CELL_Y1 + 2, 0, CELL_BOT), body))
    f = U(f, I(box(g, CELL_X - 8, 80, M5_Y[1] - 9, CELL_Y1 + 2, 0, CELL_BOT - 3), body))
    for y in M5_Y:   # M5 clearance hole, screw head sits in a deep pocket reached from below
        f = D(f, cyl(g, CELL_X, y, 2.7, -1, CELL_BOT + 1))
        f = D(f, cyl(g, CELL_X, y, 6.0, -1, CELL_BOT - 6))   # room for pan or socket heads

    # overload stop under the free end's tip
    f = U(f, box(g, CELL_X - 4, CELL_X + 4, CELL_Y0 + 0.5, CELL_Y0 + 6.5, 0, CELL_BOT - STOP_GAP))

    # divider keeping the board's wires off the load cell
    f = U(f, box(g, CELL_X - 10, CELL_X - 7, CELL_Y0 - 2, M5_Y[1] - 3, 0, CELL_BOT - 4))

    # pegs for the expansion board's mounting holes
    for sx in (-1, 1):
        for sy in (-1, 1):
            f = U(f, cyl(g, BCX + sx * BOARD_HOLES / 2, BCY + sy * BOARD_HOLES / 2, 1.3, 0, FLOOR + 9))   # 2.6 mm: fits a 3.2 mm board hole

    # USB cable notch, open at the top
    usb_x = BX0 + USB_FROM_LEFT
    usb_z = 21.5
    f = D(f, U(box(g, usb_x - 6.5, usb_x + 6.5, -90, -IN + 1, usb_z, WALL_TOP + 1),
               ycyl(g, usb_x, usb_z, 6.5, -90, -IN + 1)))

    # wire notches for the IR sensor and the fairy lights,
    # deep enough that the wires come in about 1 cm below the floating tray and never touch it
    for a in (IR_ANGLE, LIGHTS_ANGLE):
        ar = np.radians(a)
        rr = g.x * np.cos(ar) + g.y * np.sin(ar)
        tt = -g.x * np.sin(ar) + g.y * np.cos(ar)
        f = D(f, np.maximum(np.maximum(np.abs(tt) - 5.5, IN - 1 - rr), WALL_TOP - 14 - g.z))
    return g, petal_lugs(g, f)


def tray(h):
    g = Grid((-IN, -IN, TRAY_BOT - 1), (IN, IN, LIP_TOP + 1), h)
    f = prism(g, outline(g, WALL + GAP), TRAY_BOT, TRAY_TOP)

    ring = prism(g, circle2(g, 0, 0, RING_OUT), TRAY_TOP - 0.5, LIP_TOP)
    ring = D(ring, prism(g, circle2(g, 0, 0, LIP_IN), PLATE_BOT, LIP_TOP + 1))
    ring = D(ring, prism(g, U(circle2(g, 0, 0, RING_IN), rrect2(g, 0, 0, MATRIX / 2 + 0.5, MATRIX / 2 + 0.5, 0)),
                         TRAY_TOP, PLATE_BOT))
    ring = D(ring, I(wedge(g, *NOTCH), zrange(g, TRAY_TOP, LIP_TOP + 2)))
    f = U(f, ring)

    # posts under the matrix and fins that keep it centred
    for ang in range(0, 360, 90):
        c, s = round(np.cos(np.radians(ang))), round(np.sin(np.radians(ang)))
        f = U(f, box(g, 27 * c - 3, 27 * c + 3, 27 * s - 3, 27 * s + 3, TRAY_TOP - 0.5, MATRIX_BOT))
        a0, a1 = MATRIX / 2 + 0.6, MATRIX / 2 + 2.6
        if c:
            x0, x1 = sorted((a0 * c, a1 * c)); f = U(f, box(g, x0, x1, -5, 5, TRAY_TOP - 0.5, MATRIX_BOT + 2))
        else:
            y0, y1 = sorted((a0 * s, a1 * s)); f = U(f, box(g, -5, 5, y0, y1, TRAY_TOP - 0.5, MATRIX_BOT + 2))

    # matrix wires go down here
    f = D(f, box(g, -8, 8, -45, -39, TRAY_BOT - 1, TRAY_TOP + 1))
    for y in M4_Y:
        f = D(f, cyl(g, CELL_X, y, 2.2, TRAY_BOT - 1, TRAY_TOP + 1))
    return g, f


def spacer(h):
    g = Grid((CELL_X - 8, M4_Y[0] - 13, CELL_TOP - 1), (CELL_X + 8, M4_Y[1] + 6, TRAY_BOT + 1), h)
    f = box(g, CELL_X - CELL_W / 2, CELL_X + CELL_W / 2, CELL_Y0 - 1, M4_Y[1] + 4, CELL_TOP, TRAY_BOT)
    for y in M4_Y:
        f = D(f, cyl(g, CELL_X, y, 2.2, CELL_TOP - 1, TRAY_BOT + 1))
    return g, f


PLATE_OUT_R = IN - 0.5           # 67.5: reaches the wall line but sits 6 mm above the wall top, so no gap shows from above


def plate(h):
    g = Grid((-PLATE_OUT_R - 2, -PLATE_OUT_R - 2, PLATE_BOT - 1), (PLATE_OUT_R + 2, PLATE_OUT_R + 2, PLATE_BOT + PLATE_T + 1), h)
    top = PLATE_BOT + PLATE_T
    f = cyl(g, 0, 0, PLATE_OUT_R, PLATE_BOT, top)
    # groove underneath drops over the tray ring's lip, so the plate stays centred
    f = D(f, prism(g, np.maximum(circle2(g, 0, 0, RING_OUT + 0.3), -circle2(g, 0, 0, LIP_IN - 0.3)), PLATE_BOT - 1, LIP_TOP + 0.2))
    f = D(f, cyl(g, 0, 0, CUP_BASE / 2 + 1.0, top - 1.5, top + 1))     # seat for the cup
    f = D(f, cyl(g, 0, 0, 32.5, PLATE_BOT - 1, top + 1))               # open window; two sheets of paper over it diffuse the LEDs
    return g, f


# ---- wire petals: each petal is one loop of aluminium wire, both ends in a lug on the outside of the wall ----
# (printed on the base, but the fairy lights they were meant to carry were left out of the final build)
PETAL_COUNT = 10
PETAL_ANGLES = tuple(k * 360.0 / PETAL_COUNT for k in range(PETAL_COUNT))   # 270 (USB) falls between two lugs
PETAL_BASE = 14.0            # distance between a petal's two wire ends
WIRE_HOLE = 1.1              # radius, for 1.5-2 mm wire
IR_ANGLE = 162.0             # IR wire notch, between two lugs
LIGHTS_ANGLE = 198.0         # fairy-light feed (5 V, GND, data to IO10), between two lugs
LIGHT_HOLES = []
for a in PETAL_ANGLES:
    ar = np.radians(a)
    for s_ in (-1, 1):
        LIGHT_HOLES.append(((BASE_R + 2.5) * np.cos(ar) - s_ * PETAL_BASE / 2 * np.sin(ar),
                            (BASE_R + 2.5) * np.sin(ar) + s_ * PETAL_BASE / 2 * np.cos(ar)))


def petal_lugs(g, f):
    for a in PETAL_ANGLES:
        ar = np.radians(a)
        rr = g.x * np.cos(ar) + g.y * np.sin(ar)
        tt = -g.x * np.sin(ar) + g.y * np.cos(ar)
        lug = np.maximum(np.maximum(np.abs(tt) - (PETAL_BASE / 2 + 4), rr - (BASE_R + 5.5)), np.maximum(g.z - WALL_TOP, BASE_R - 2 - rr))
        lug = np.maximum(lug, ((WALL_TOP - 14) + (rr - BASE_R) - g.z) / np.sqrt(2))   # 45-degree underside, no support needed
        f = U(f, lug)
    for hx, hy in LIGHT_HOLES:
        f = D(f, cyl(g, hx, hy, WIRE_HOLE, WALL_TOP - 8, WALL_TOP + 1))
    return f


# ---- IR sensor clip: sits on the wall over the IR notch, keyed into the notch so it always goes back the same way ----
# (printed but not used: the jumper-wire plugs did not fit, so the sensor is fixed straight onto the wall)
IR_W = 18.0                  # clip width along the wall
IR_MODULE = (11.4, 17.4)     # GY-906 board, width x height, with clearance
IR_CENTRE_Z = 69.0           # sensor height: looks at the cup wall about 1 cm above the cup's base
CUP_Z0 = PLATE_BOT + PLATE_T - 1.5


def ir_clip_local(g):
    """Clip in its own frame: x = outward from the coaster centre, y = up, z = along the wall (print on z = 0)."""
    u, v, w = g.x, g.y, g.z - IR_W / 2
    r_in, r_out = IN, BASE_R
    slab = lambda u0, u1, v0, v1, w0, w1: np.maximum(np.maximum(np.maximum(u0 - u, u - u1), np.maximum(v0 - v, v - v1)), np.maximum(w0 - w, w - w1))
    # The post sits over the wall so the centre of mass stays between the wall's two top edges;
    # there is no inner leg because the floating tray is only 2.5 mm inside the wall.
    p_in = r_in + 0.5                    # 1 mm clear of the floating top plate's edge
    saddle = slab(r_in - 1.5, r_out + 1.8, WALL_TOP, WALL_TOP + 4, -IR_W / 2, IR_W / 2)          # stays above the tray edge
    outer_leg = slab(r_out + 0.2, r_out + 1.8, WALL_TOP - 8, WALL_TOP + 1, -IR_W / 2, IR_W / 2)
    tongue = slab(r_in + 0.2, r_out - 0.2, WALL_TOP - 8, WALL_TOP + 1, -5.35, 5.35)              # 0.15 mm a side in the 11 mm notch: friction holds it
    post = slab(p_in, p_in + 3.5, WALL_TOP + 3, IR_CENTRE_Z + IR_MODULE[1] / 2 + 2, -IR_W / 2, IR_W / 2)
    f = np.minimum(np.minimum(saddle, outer_leg), np.minimum(tongue, post))
    mw, mh = IR_MODULE
    pocket = slab(p_in - 1, p_in + 1.8, IR_CENTRE_Z - mh / 2, IR_CENTRE_Z + mh / 2 + 5, -mw / 2, mw / 2)   # board slides in from the top
    channel = slab(p_in - 1, p_in + 1.8, WALL_TOP - 9, IR_CENTRE_Z, -mw / 2 + 1.5, mw / 2 - 1.5)           # wires down into the notch
    return np.maximum(f, -np.minimum(pocket, channel))


def ir_clip(h):
    g = Grid((IN - 3, WALL_TOP - 10, -1), (BASE_R + 4, IR_CENTRE_Z + IR_MODULE[1] / 2 + 4, IR_W + 1), h)
    return g, ir_clip_local(g)


PARTS = {"base": (base, 0.4), "tray": (tray, 0.3), "spacer": (spacer, 0.25), "plate": (plate, 0.2), "ir_clip": (ir_clip, 0.2)}

if __name__ == "__main__":
    out = Path(__file__).resolve().parent / "stl"
    out.mkdir(exist_ok=True)
    for name in sys.argv[1:] or PARTS:
        fn, h = PARTS[name]
        g, f = fn(h)
        v, t = surface_nets(f, g)
        closed, vol = check(v, t)
        assert closed and vol > 0, name
        v[:, 2] -= v[:, 2].min()          # print orientation: flat face on the bed
        save_stl(out / f"sip_{name}.stl", v, t, name.encode())
        print(f"{name:7s} {len(t):8d} triangles  {vol / 1000:6.1f} cm3  closed={closed}")
