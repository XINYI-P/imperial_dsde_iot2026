"""Tiny SDF modeller: primitives, booleans, surface-nets meshing, binary STL export."""
import numpy as np
import struct

class Grid:
    def __init__(self, lo, hi, h):
        self.h = h
        self.ax = [np.arange(l, u + h / 2, h, dtype=np.float32) for l, u in zip(lo, hi)]
        self.x = self.ax[0][:, None, None]
        self.y = self.ax[1][None, :, None]
        self.z = self.ax[2][None, None, :]

def _combine(d2, dz):
    return np.sqrt(np.maximum(d2, 0) ** 2 + np.maximum(dz, 0) ** 2) + np.minimum(np.maximum(d2, dz), 0)

def zrange(g, z0, z1):
    return np.maximum(z0 - g.z, g.z - z1)

def rrect2(g, cx, cy, hx, hy, r):
    qx = np.abs(g.x - cx) - (hx - r)
    qy = np.abs(g.y - cy) - (hy - r)
    return np.sqrt(np.maximum(qx, 0) ** 2 + np.maximum(qy, 0) ** 2) + np.minimum(np.maximum(qx, qy), 0) - r

def prism(g, d2, z0, z1):
    return _combine(d2, zrange(g, z0, z1))

def box(g, x0, x1, y0, y1, z0, z1):
    return prism(g, rrect2(g, (x0 + x1) / 2, (y0 + y1) / 2, (x1 - x0) / 2, (y1 - y0) / 2, 0), z0, z1)

def circle2(g, cx, cy, r):
    return np.sqrt((g.x - cx) ** 2 + (g.y - cy) ** 2) - r

def cyl(g, cx, cy, r, z0, z1):
    return prism(g, circle2(g, cx, cy, r), z0, z1)

def ycyl(g, cx, cz, r, y0, y1):
    d2 = np.sqrt((g.x - cx) ** 2 + (g.z - cz) ** 2) - r
    return _combine(d2, np.maximum(y0 - g.y, g.y - y1))

def wedge(g, a0, a1):
    """Region between angles a0 < a1 (degrees, span < 180) around the z axis."""
    u0 = np.radians(a0); u1 = np.radians(a1)
    c0 = np.cos(u0) * g.y - np.sin(u0) * g.x
    c1 = g.x * np.sin(u1) - g.y * np.cos(u1)
    return np.maximum(-c0, -c1)

U = np.minimum
def D(a, b): return np.maximum(a, -b)
def I(a, b): return np.maximum(a, b)

def surface_nets(f, g):
    f = np.asarray(f, dtype=np.float32)
    inside = f < 0
    nx, ny, nz = f.shape
    ncell = (nx - 1, ny - 1, nz - 1)
    vsum = np.zeros(ncell + (3,), np.float64)
    vcnt = np.zeros(ncell, np.int32)
    axes = g.ax
    edges = []
    for a in range(3):
        sl0 = [slice(None)] * 3; sl1 = [slice(None)] * 3
        sl0[a] = slice(0, -1); sl1[a] = slice(1, None)
        f0 = f[tuple(sl0)]; f1 = f[tuple(sl1)]
        cross = inside[tuple(sl0)] != inside[tuple(sl1)]
        idx = np.nonzero(cross)
        t = f0[idx] / (f0[idx] - f1[idx])
        p = np.stack([axes[0][idx[0]], axes[1][idx[1]], axes[2][idx[2]]], 1).astype(np.float64)
        p[:, a] += t * g.h
        edges.append((a, idx, inside[tuple(sl0)][idx]))
        o = [(a + 1) % 3, (a + 2) % 3]
        for d1 in (0, 1):
            for d2 in (0, 1):
                c = [idx[0].copy(), idx[1].copy(), idx[2].copy()]
                c[o[0]] = c[o[0]] - d1
                c[o[1]] = c[o[1]] - d2
                ok = (c[o[0]] >= 0) & (c[o[1]] >= 0) & (c[o[0]] < ncell[o[0]]) & (c[o[1]] < ncell[o[1]])
                cc = tuple(ci[ok] for ci in c)
                np.add.at(vsum, cc, p[ok])
                np.add.at(vcnt, cc, 1)
    active = vcnt > 0
    vid = -np.ones(ncell, np.int64)
    vid[active] = np.arange(active.sum())
    verts = vsum[active] / vcnt[active][:, None]
    quads = []
    for a, idx, inner_low in edges:
        o = [(a + 1) % 3, (a + 2) % 3]
        corners = []
        for d1, d2 in ((1, 1), (0, 1), (0, 0), (1, 0)):
            c = [idx[0].copy(), idx[1].copy(), idx[2].copy()]
            c[o[0]] -= d1; c[o[1]] -= d2
            corners.append(c)
        ok = np.ones(len(idx[0]), bool)
        for c in corners:
            ok &= (c[o[0]] >= 0) & (c[o[1]] >= 0) & (c[o[0]] < ncell[o[0]]) & (c[o[1]] < ncell[o[1]])
        q = np.stack([vid[tuple(ci[ok] for ci in c)] for c in corners], 1)
        flip = ~inner_low[ok]
        q[flip] = q[flip][:, ::-1]
        quads.append(q)
    q = np.concatenate(quads)
    tris = np.concatenate([q[:, [0, 1, 2]], q[:, [0, 2, 3]]])
    return verts, tris

def check(verts, tris):
    e = np.sort(np.concatenate([tris[:, [0, 1]], tris[:, [1, 2]], tris[:, [2, 0]]]), 1)
    _, counts = np.unique(e, axis=0, return_counts=True)
    a, b, c = verts[tris[:, 0]], verts[tris[:, 1]], verts[tris[:, 2]]
    vol = np.einsum('ij,ij->i', a, np.cross(b, c)).sum() / 6
    return bool((counts == 2).all()), vol

def save_stl(path, verts, tris, name=b"sip"):
    a, b, c = verts[tris[:, 0]], verts[tris[:, 1]], verts[tris[:, 2]]
    n = np.cross(b - a, c - a)
    n /= np.maximum(np.linalg.norm(n, axis=1, keepdims=True), 1e-12)
    rec = np.zeros(len(tris), dtype=[('n', '<f4', 3), ('v', '<f4', (3, 3)), ('a', '<u2')])
    rec['n'] = n; rec['v'] = np.stack([a, b, c], 1)
    with open(path, 'wb') as fh:
        fh.write(name.ljust(80, b' ')); fh.write(struct.pack('<I', len(tris))); fh.write(rec.tobytes())

def SU(a, b, k):
    """Union with a fillet of about k mm where the two shapes meet."""
    hh = np.maximum(k - np.abs(a - b), 0) / k
    return np.minimum(a, b) - hh * hh * k / 4

def obox(g, c, ax, half):
    """Box centred at c with orthonormal axes ax = (a0, a1, a2) and half-sizes half."""
    px, py, pz = g.x - c[0], g.y - c[1], g.z - c[2]
    q = [np.abs(px * a[0] + py * a[1] + pz * a[2]) - h for a, h in zip(ax, half)]
    out = np.sqrt(sum(np.maximum(qi, 0) ** 2 for qi in q))
    return out + np.minimum(np.maximum(np.maximum(q[0], q[1]), q[2]), 0)
