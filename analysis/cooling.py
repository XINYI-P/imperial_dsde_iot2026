"""Cooling-run analysis for the report.

Reads data/cooling/run<N>_<volume>ml.csv (exported from the dashboard), fits Newton's law of
cooling per run, trains a soft sensor for water temperature (leave-one-run-out), scores it on two
runs outside the main set (another glass, cold water) and writes the figures to report/figs/.

    python3 analysis/cooling.py
"""
import csv, glob, itertools, os, re
import numpy as np
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FIGS = os.path.join(ROOT, "report", "figs")
SETTLE_S = 60          # skip the first minute after the peak: probe and wall are still catching up
SLOPE_WINDOW_S = 120   # window for the IR slope feature
OFF_POSITION = {5}     # cup was not in its usual place
NOT_TRAINED = OFF_POSITION | {10}   # tested on, never trained on; run 10 is a volume the model has not seen
DRINKABLE_C = 60
PREDICT_AT_S = 180     # the countdown is judged 3 min after the peak
COLOURS = {200: "#0072B2", 300: "#D55E00", 350: "#CC79A7", 400: "#009E73"}

def load(path, run=None, vol=None):
    rows = list(csv.DictReader(open(path)))
    col = lambda k: np.array([float(r[k]) if r[k] not in ("", "None") else np.nan for r in rows])
    t, water, ir, amb, weight = (col(k) for k in ("elapsed_s", "water_c", "ir_object_c", "ir_ambient_c", "weight_g"))
    ok = water > 0                                   # the probe can give one invalid reading as it goes in
    t, water, ir, amb, weight = t[ok], water[ok], ir[ok], amb[ok], weight[ok]
    if run is None:
        run, vol = map(int, re.match(r"run(\d+)_(\d+)ml", os.path.basename(path)).groups())
    peak = int(np.argmax(water))
    # a hot run is scored from a minute after its peak; cold water has no peak, so from 3 minutes after the start
    keep = t > (t[peak] + SETTLE_S if water[peak] > DRINKABLE_C else 3 * SETTLE_S)
    slope = np.array([np.polyfit(t[(t > x - SLOPE_WINDOW_S) & (t <= x)], ir[(t > x - SLOPE_WINDOW_S) & (t <= x)], 1)[0] * 60
                      for x in t[keep]])            # degC per minute
    return dict(run=run, vol=vol, t_all=t, water_all=water, ir_all=ir,
                t=t[keep] - t[peak], water=water[keep], ir=ir[keep], amb=amb[keep], slope=slope, peak=water[peak])

def newton(r):
    ta = np.median(r["amb"])
    k, b = np.polyfit(r["t"], np.log(r["water"] - ta), 1)
    rmse = np.sqrt(np.mean((np.exp(b + k * r["t"]) + ta - r["water"]) ** 2))
    return -k * 60, rmse

def features(r, dynamic):
    cols = [r["ir"], r["amb"], np.full(len(r["ir"]), r["vol"] / 100.0), np.ones(len(r["ir"]))]
    if dynamic:
        cols.insert(0, r["slope"])
    return np.vstack(cols).T

def rmse(a, b):
    return float(np.sqrt(np.mean((a - b) ** 2)))

def seen_fraction(r):
    """Median share of the water-to-room difference the IR sensor sees, 15 to 40 minutes after the peak."""
    m = (r["t"] > 900) & (r["t"] < 2400)
    return float(np.median((r["ir"][m] - r["amb"][m]) / (r["water"][m] - r["amb"][m])))

def leave_one_run_out(runs, dynamic):
    out = {}
    for held in runs:
        train = [r for r in runs if r is not held and r["run"] not in NOT_TRAINED]
        coef, *_ = np.linalg.lstsq(np.vstack([features(r, dynamic) for r in train]),
                                   np.concatenate([r["water"] for r in train]), rcond=None)
        out[held["run"]] = features(held, dynamic) @ coef
    return out

FEATURES = ["IR slope", "IR object", "ambient", "volume"]

def held_out_rmse(usual, make_model, cols=range(4), n_train=None):
    """RMSE on each held-out run, for every choice of n_train training runs (default: all the others)."""
    xy = lambda rs: (np.vstack([features(r, True)[:, list(cols)] for r in rs]), np.concatenate([r["water"] for r in rs]))
    errs = []
    for held in usual:
        rest = [r for r in usual if r is not held]
        for train in itertools.combinations(rest, n_train or len(rest)):
            x, y = xy(train)
            errs.append(rmse(make_model().fit(x, y).predict(xy([held])[0]), held["water"]))
    return np.array(errs)

def compare_models(usual):
    """Is the linear model the right choice, which inputs matter, and are there enough runs?"""
    from sklearn.ensemble import GradientBoostingRegressor, RandomForestRegressor
    from sklearn.linear_model import LinearRegression
    from sklearn.neural_network import MLPRegressor
    from sklearn.pipeline import make_pipeline
    from sklearn.preprocessing import StandardScaler
    models = {"linear regression": LinearRegression,
              "random forest": lambda: RandomForestRegressor(100, min_samples_leaf=20, random_state=0),
              "gradient boosting": lambda: GradientBoostingRegressor(random_state=0),
              "neural network (16-16)": lambda: make_pipeline(StandardScaler(), MLPRegressor(hidden_layer_sizes=(16, 16), max_iter=5000, random_state=0))}
    print("\nmodel comparison, leave-one-run-out RMSE (degC): mean, worst run")
    for name, make in models.items():
        e = held_out_rmse(usual, make)
        print(f"  {name:24s} {e.mean():.2f}  {e.max():.2f}")
    print("linear model with one input removed")
    for i, name in enumerate(FEATURES):
        print(f"  without {name:10s} {held_out_rmse(usual, LinearRegression, [j for j in range(4) if j != i]).mean():.2f}")
    print("linear model against number of training runs: mean, worst")
    curve = []
    for n in range(1, len(usual)):
        e = held_out_rmse(usual, LinearRegression, range(4) if n > 1 else range(3), n)   # one run has a single volume
        curve.append((n, e.mean(), e.max()))
        print(f"  {n} runs  {e.mean():.2f}  {e.max():.2f}")
    return curve

def hot_k(r):
    """Cooling constant (1/min) that takes the water from PREDICT_AT_S down to DRINKABLE_C."""
    i = int(np.searchsorted(r["t"], PREDICT_AT_S))
    minutes = (r["t"][r["water"] <= DRINKABLE_C][0] - r["t"][i]) / 60
    return np.log((r["water"][i] - r["amb"][i]) / (DRINKABLE_C - r["amb"][i])) / minutes, minutes

def countdown(runs, estimate):
    """Minutes until drinkable, predicted without the probe; returns {run: (true, online, newton, learned)}."""
    out = {}
    for held in runs:
        train = [r for r in runs if r is not held and r["run"] not in NOT_TRAINED]
        vols = [r["vol"] for r in train]
        i = int(np.searchsorted(held["t"], PREDICT_AT_S))
        ta, t0 = held["amb"][i], estimate[held["run"]][i]
        eta = lambda k: float(np.log((t0 - ta) / (DRINKABLE_C - ta)) / k)
        last = (held["t"] <= held["t"][i]) & (held["t"] > held["t"][i] - 120)
        k_online = -np.polyfit(held["t"][last] / 60, np.log(estimate[held["run"]][last] - ta), 1)[0]
        k_newton = np.polyval(np.polyfit(vols, [r["k"] for r in train], 1), held["vol"])
        k_learned = np.polyval(np.polyfit(vols, [hot_k(r)[0] for r in train], 1), held["vol"])
        out[held["run"]] = (hot_k(held)[1], eta(k_online), eta(k_newton), eta(k_learned))
    return out

def main():
    runs = sorted((load(p) for p in glob.glob(os.path.join(ROOT, "data", "cooling", "run*_*ml.csv"))), key=lambda r: r["run"])
    assert runs, "no runs found in data/cooling"
    os.makedirs(FIGS, exist_ok=True)
    plt.rcParams.update({"font.size": 8, "axes.spines.top": False, "axes.spines.right": False, "pdf.fonttype": 42})

    print("run  vol  peak_C  k_per_min  fit_rmse  min_to_60  min_to_50")
    for r in runs:
        r["k"], r["fit_rmse"] = newton(r)
        to = lambda th: r["t"][r["water"] <= th][0] / 60   # minutes after the peak
        print(f"{r['run']:>3}  {r['vol']:>3}  {r['peak']:6.1f}  {r['k']:9.4f}  {r['fit_rmse']:8.2f}  {to(60):9.1f}  {to(50):9.1f}")

    fig, ax = plt.subplots(figsize=(3.4, 2.1))
    for r in runs:
        c = COLOURS.get(r["vol"], "0.3")
        ax.plot(r["t_all"] / 60, r["water_all"], color=c, lw=1.0)
        ax.plot(r["t_all"] / 60, r["ir_all"], color=c, lw=0.8, ls="--")
    for vol in sorted({r["vol"] for r in runs}):
        ax.plot([], [], color=COLOURS.get(vol, "0.3"), label=f"{vol} ml")
    ax.plot([], [], color="0.3", label="probe (water)"); ax.plot([], [], color="0.3", ls="--", label="IR (cup wall)")
    ax.set(xlabel="Time since pour (min)", ylabel="Temperature (°C)", ylim=(30, 82)); ax.legend(frameon=False, ncol=2)
    fig.savefig(os.path.join(FIGS, "cooling.pdf"), bbox_inches="tight"); plt.close(fig)

    fig, ax = plt.subplots(figsize=(3.4, 1.6))
    for r in runs:
        ax.scatter(r["vol"], r["k"], color=COLOURS.get(r["vol"], "0.3"), s=18, zorder=3)
    ax.set(xlabel="Water volume (ml)", ylabel="Cooling constant k (1/min)", xlim=(150, 450), ylim=(0.02, 0.032)); ax.grid(alpha=0.3, lw=0.4)
    fig.savefig(os.path.join(FIGS, "k_vs_volume.pdf"), bbox_inches="tight"); plt.close(fig)

    static, dynamic = leave_one_run_out(runs, False), leave_one_run_out(runs, True)
    print("\nsoft sensor, leave-one-run-out RMSE (degC), and the fraction the IR sensor sees\nrun  raw_IR  static  with_IR_slope  fraction")
    for r in runs:
        print(f"{r['run']:>3}  {rmse(r['ir'], r['water']):6.2f}  {rmse(static[r['run']], r['water']):6.2f}  {rmse(dynamic[r['run']], r['water']):13.2f}  {seen_fraction(r):8.2f}")
    usual = [r for r in runs if r["run"] not in NOT_TRAINED]
    allw = np.concatenate([r["water"] for r in usual])
    for name, pred in (("raw IR", {r["run"]: r["ir"] for r in runs}), ("static", static), ("with IR slope", dynamic)):
        print(f"runs in the usual position, {name}: {rmse(np.concatenate([pred[r['run']] for r in usual]), allw):.2f}")

    print(f"\nminutes until {DRINKABLE_C} C, predicted {PREDICT_AT_S // 60} min after the peak from the soft sensor (error in min)")
    print("run  true  online_fit  whole_run_k(vol)  hot_phase_k(vol)")
    eta = countdown(runs, dynamic)
    for r in runs:
        true, *pred = eta[r["run"]]
        print(f"{r['run']:>3}  {true:4.1f}  {pred[0] - true:+10.1f}  {pred[1] - true:+16.1f}  {pred[2] - true:+16.1f}")
    err = np.array([[p - eta[r["run"]][0] for p in eta[r["run"]][1:]] for r in usual])
    print("mean absolute error, runs in the usual position:", "  ".join(f"{e:.1f}" for e in np.abs(err).mean(axis=0)))
    slope, intercept = np.polyfit([r["vol"] for r in usual], [hot_k(r)[0] for r in usual], 1)
    print(f"hot-phase k = {intercept:.4f} {slope:+.6f} * volume_ml  (1/min)")

    coef, *_ = np.linalg.lstsq(np.vstack([features(r, True) for r in usual]), allw, rcond=None)
    print("\nfinal soft sensor: water = " + " ".join(f"{c:+.4f}*{n}" for c, n in zip(coef, ["ir_slope_per_min", "ir_object", "ambient", "volume_100ml", "1"])))
    print("runs outside the main set, scored with it: raw IR RMSE, soft sensor RMSE, mean error, fraction")
    for name, vol in (("other_cup_run12.csv", 200), ("cold_run13.csv", 200)):
        r = load(os.path.join(ROOT, "data", "cooling", name), run=0, vol=vol)
        est = features(r, True) @ coef
        frac = "%.2f" % seen_fraction(r) if r["peak"] > DRINKABLE_C else "n/a"
        print(f"  {name:20s} {rmse(r['ir'], r['water']):6.2f}  {rmse(est, r['water']):6.2f}  {np.mean(est - r['water']):+6.2f}  {frac}")
    curve = compare_models(usual)

    show = usual[-1]                                  # held-out example: the model never saw this run
    fig, (a, b) = plt.subplots(1, 2, figsize=(7.0, 2.3))
    a.plot(show["t"] / 60, show["water"], color="0.1", lw=1.6, label="probe (truth)")
    a.plot(show["t"] / 60, dynamic[show["run"]], color="#D55E00", lw=1.0, label="soft sensor")
    a.plot(show["t"] / 60, show["ir"], color="#0072B2", lw=1.0, ls="--", label="raw IR")
    a.set(xlabel="Time since peak (min)", ylabel="Temperature (°C)", title=f"Held-out run {show['run']} ({show['vol']} ml)"); a.legend(frameon=False)
    n, mean, worst = zip(*curve)
    b.plot(n, mean, "o-", color="#D55E00", label="mean"); b.plot(n, worst, "o--", color="0.4", label="worst run")
    b.set(xlabel="Training runs", ylabel="Held-out RMSE (°C)", ylim=(0, None), xticks=n, title="Is the dataset large enough?"); b.legend(frameon=False)
    fig.savefig(os.path.join(FIGS, "learning.pdf"), bbox_inches="tight"); plt.close(fig)

    fig, ax = plt.subplots(figsize=(3.4, 2.2))
    for r in runs:
        c = COLOURS.get(r["vol"], "0.3")
        ax.plot(r["t"] / 60, r["ir"] - r["water"], color=c, lw=0.8, ls="--")
        ax.plot(r["t"] / 60, dynamic[r["run"]] - r["water"], color=c, lw=1.0)
        if r["run"] in OFF_POSITION:
            ax.annotate("cup off position", (r["t"][len(r["t"]) // 3] / 60, (dynamic[r["run"]] - r["water"])[len(r["t"]) // 3]),
                        textcoords="offset points", xytext=(6, -10), fontsize=6)
    ax.axhline(0, color="0.5", lw=0.5)
    ax.plot([], [], color="0.3", ls="--", label="raw IR"); ax.plot([], [], color="0.3", label="soft sensor (held-out run)")
    ax.set(xlabel="Time since peak (min)", ylabel="Error vs probe (°C)"); ax.legend(frameon=False)
    fig.savefig(os.path.join(FIGS, "soft_sensor.pdf"), bbox_inches="tight"); plt.close(fig)

if __name__ == "__main__":
    main()
