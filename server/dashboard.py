"""Smart Coaster - dashboard server.

Serves a live web dashboard and a small JSON REST API on top of coaster.db.
Uses only the Python standard library, so there is nothing extra to install.

    python3 dashboard.py

Then open http://localhost:8000 (or http://<this machine's IP>:8000 from a phone
on the same network).

Endpoints
    GET    /api/devices                                   devices seen and when they last reported
    GET    /api/latest?device=coaster-01                  most recent reading
    GET    /api/readings?minutes=60                       time series (or &start=&end= in Unix seconds)
    GET    /api/stats?minutes=60                          count / min / max / mean (same window options)
    GET    /api/experiments                               cooling experiments with computed results
    GET    /api/experiments.csv                           the same table as CSV
    GET    /api/experiments/<id>                          one experiment with every reading in it
    GET    /api/experiments/<id>/readings.csv             those readings as CSV
    GET    /api/experiment-settings                       current set-up applied to new experiments
    PUT    /api/experiment-settings                       {"volume_ml": 250, "lid": false, "cup": "Glass", "notes": "", "auto": true}
    POST   /api/experiments                               start one by hand (the Start button; needed for cold drinks)
    POST   /api/experiments/<id>/stop                     stop a running experiment early
    DELETE /api/experiments/<id>                          remove an experiment record (readings are kept)
    GET    /api/weather?minutes=60                        outdoor weather logged from Open-Meteo, latest + series
    GET    /api/events?since=<unix s>                     drink / refill / emptied / ready events after that time
    POST   /api/cmd                                       {"cmd": "t"} sends a command to the coaster over MQTT
                                                          (t tare, e empty cup, r reset intake, s smiley,
                                                          d <30-80> drinkable C, b <1-80> brightness,
                                                          m <8 digits 0-8> <0|1> <0-9> music from the app:
                                                          band levels, beat, how intense the song is)

    GET    /api/songs                                     audio files in server/music, the app's playlist
    GET    /music/<file>                                  one of those files (supports Range, so seeking works)
    GET    /voice/<name>.mp3                              a recorded line for the app to speak, from server/voice
    POST   /api/songs?name=<file name>                    add a song from the app; the body is the audio file

Phone app: http://<this machine's IP>:8000/app  (needs paho-mqtt for the control buttons)
Music: put .mp3 / .m4a / .wav files in server/music; the app plays them and the matrix follows the beat.

Automatic experiments
    While "auto" is on, a background check runs every few seconds. A pour is a rise of at least
    POUR_RISE_C within POUR_WINDOW_S that ends above POUR_MIN_C; it starts a new experiment with the
    current set-up. An experiment ends when the water falls to END_BELOW_C, when no readings arrive
    for NO_DATA_S, after MAX_DURATION_S, or when the next pour is detected.
"""
import csv
import io
import json
import re
import sqlite3
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

HERE = Path(__file__).resolve().parent
DB_PATH = HERE / "coaster.db"
INDEX_HTML = HERE / "static" / "index.html"
EXPERIMENT_HTML = HERE / "static" / "experiment.html"
APP_HTML = HERE / "static" / "app.html"
BROKER = "localhost"
MUSIC_DIR = HERE / "music"
VOICE_DIR = HERE / "voice"   # optional recordings of the app's spoken lines; without one the phone's own voice is used
MAX_SONG_BYTES = 40 * 1024 * 1024
AUDIO_TYPES = {".mp3": "audio/mpeg", ".m4a": "audio/mp4", ".aac": "audio/aac", ".wav": "audio/wav", ".ogg": "audio/ogg", ".flac": "audio/flac"}
HOST, PORT = "0.0.0.0", 8000
MAX_POINTS = 1200          # longer ranges are averaged down to about this many points
ONLINE_AFTER_S = 10        # a device counts as online if it reported within this window
MAX_MINUTES = 60 * 24 * 14
PEAK_WINDOW_S = 180        # the starting temperature is the highest reading in the first 3 minutes
THRESHOLDS_C = (60, 45)    # report how long the water took to cool to these temperatures

POUR_RISE_C = 15           # automatic start: water temperature rises at least this much ...
POUR_WINDOW_S = 90         # ... within this many seconds ...
POUR_MIN_C = 50            # ... and ends above this temperature
END_BELOW_C = 35           # automatic end: water has cooled to this temperature
NO_DATA_S = 120            # automatic end: no readings for this long (probe or device off)
MAX_DURATION_S = 2 * 3600  # automatic end: experiment has run this long
MIN_GAP_S = 300            # a new pour within this time of the last start is the same pour
DETECT_EVERY_S = 5

# Outdoor weather, second data source. Open-Meteo needs no key; set the coordinates to where the coaster is.
LATITUDE, LONGITUDE = 51.4988, -0.1749
WEATHER_FIELDS = ["temperature_2m", "relative_humidity_2m", "apparent_temperature", "precipitation", "wind_speed_10m", "weather_code"]
WEATHER_URL = (f"https://api.open-meteo.com/v1/forecast?latitude={LATITUDE}&longitude={LONGITUDE}"
               "&current=" + ",".join(WEATHER_FIELDS))
WEATHER_EVERY_S = 600      # the service updates every 15 minutes

FIELDS = ["water_c", "weight_g", "ir_object_c", "ir_ambient_c"]
EXTRA_FIELDS = ["intake_ml", "eta_min", "drink_c", "water_est_c"]   # only in the raw JSON, not columns


class ApiError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


def connect(readonly=True):
    if readonly:
        if not DB_PATH.exists():
            raise ApiError(503, f"Database not found at {DB_PATH}. Start mqtt_logger.py first.")
        con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=5)
    else:
        con = sqlite3.connect(DB_PATH, timeout=5)
    con.row_factory = sqlite3.Row
    return con


def query(sql, params=()):
    con = connect()
    try:
        return [dict(r) for r in con.execute(sql, params).fetchall()]
    finally:
        con.close()


def execute(sql, params=()):
    con = connect(readonly=False)
    try:
        cur = con.execute(sql, params)
        con.commit()
        return cur
    finally:
        con.close()


def init_db():
    con = connect(readonly=False)
    con.executescript(
        """
        CREATE TABLE IF NOT EXISTS readings (
            id INTEGER PRIMARY KEY AUTOINCREMENT, server_ts REAL NOT NULL, device TEXT, device_ts INTEGER,
            water_c REAL, weight_g REAL, ir_object_c REAL, ir_ambient_c REAL, raw TEXT
        );
        CREATE TABLE IF NOT EXISTS experiment_settings (
            id        INTEGER PRIMARY KEY CHECK (id = 1),
            volume_ml REAL,
            lid       INTEGER NOT NULL DEFAULT 0,
            cup       TEXT DEFAULT 'Glass',
            notes     TEXT DEFAULT '',
            auto      INTEGER NOT NULL DEFAULT 1
        );
        INSERT OR IGNORE INTO experiment_settings (id) VALUES (1);
        CREATE TABLE IF NOT EXISTS experiments (
            id        INTEGER PRIMARY KEY AUTOINCREMENT,
            device    TEXT NOT NULL,
            start_ts  REAL NOT NULL,
            end_ts    REAL,
            volume_ml REAL,
            lid       INTEGER NOT NULL DEFAULT 0,
            cup       TEXT,
            notes     TEXT
        );
        CREATE TABLE IF NOT EXISTS weather (
            server_ts REAL NOT NULL, temperature_2m REAL, relative_humidity_2m REAL,
            apparent_temperature REAL, precipitation REAL, wind_speed_10m REAL, weather_code REAL
        );
        """
    )
    if "weather_code" not in [r["name"] for r in con.execute("PRAGMA table_info(weather)")]:   # database made before this column
        con.execute("ALTER TABLE weather ADD COLUMN weather_code REAL")
    con.commit()
    con.close()


def param(params, name, default=None):
    return params.get(name, [default])[0]


def window(params):
    """Return (start, end) in Unix seconds from either start/end or minutes."""
    now = time.time()
    if "start" in params:
        try:
            start = float(param(params, "start"))
            end = float(param(params, "end", now))
        except ValueError:
            raise ApiError(400, "start and end must be Unix seconds")
        if end <= start:
            raise ApiError(400, "end must be after start")
        return start, end
    try:
        m = float(param(params, "minutes", 60))
    except ValueError:
        raise ApiError(400, "minutes must be a number")
    if not 0 < m <= MAX_MINUTES:
        raise ApiError(400, f"minutes must be between 0 and {MAX_MINUTES}")
    return now - m * 60, now


def api_devices(params):
    rows = query(
        "SELECT device, MAX(server_ts) AS last_ts, COUNT(*) AS readings "
        "FROM readings GROUP BY device ORDER BY device"
    )
    now = time.time()
    for r in rows:
        r["online"] = now - r["last_ts"] < ONLINE_AFTER_S
    return rows


def api_latest(params):
    device = param(params, "device", "coaster-01")
    rows = query(
        "SELECT server_ts AS t, " + ", ".join(FIELDS) + ", raw FROM readings "
        "WHERE device = ? ORDER BY server_ts DESC LIMIT 1",
        (device,),
    )
    if not rows:
        raise ApiError(404, f"No readings yet for {device}")
    row = rows[0]
    try:
        raw = json.loads(row.pop("raw") or "{}")
    except json.JSONDecodeError:
        raw = {}
    for f in EXTRA_FIELDS:
        row[f] = raw.get(f)
    row["age_s"] = round(time.time() - row["t"], 1)
    row["online"] = row["age_s"] < ONLINE_AFTER_S
    return row


def api_readings(params):
    device = param(params, "device", "coaster-01")
    start, end = window(params)
    bucket = max(1.0, (end - start) / MAX_POINTS)
    avg_cols = ", ".join(f"ROUND(AVG({f}), 2) AS {f}" for f in FIELDS)
    rows = query(
        f"SELECT MIN(server_ts) AS t, {avg_cols} FROM readings "
        "WHERE device = ? AND server_ts >= ? AND server_ts <= ? "
        "GROUP BY CAST(server_ts / ? AS INTEGER) ORDER BY t",
        (device, start, end, bucket),
    )
    return {"device": device, "start": start, "end": end, "bucket_s": round(bucket, 1), "points": rows}


def api_stats(params):
    device = param(params, "device", "coaster-01")
    start, end = window(params)
    parts = ["COUNT(*) AS count"]
    for f in FIELDS:
        parts += [f"MIN({f}) AS {f}_min", f"MAX({f}) AS {f}_max", f"ROUND(AVG({f}), 2) AS {f}_mean"]
    return query(
        f"SELECT {', '.join(parts)} FROM readings WHERE device = ? AND server_ts >= ? AND server_ts <= ?",
        (device, start, end),
    )[0]


def experiment_results(exp):
    """Add start temperature, end temperature and cooling times to one experiment row."""
    end = exp["end_ts"] or time.time()
    rows = query(
        "SELECT server_ts AS t, water_c FROM readings "
        "WHERE device = ? AND server_ts >= ? AND server_ts <= ? AND water_c IS NOT NULL ORDER BY server_ts",
        (exp["device"], exp["start_ts"], end),
    )
    exp["running"] = exp["end_ts"] is None
    exp["lid"] = bool(exp["lid"])
    exp["duration_min"] = round((end - exp["start_ts"]) / 60, 1)
    exp["samples"] = len(rows)
    exp["start_c"] = exp["end_c"] = None
    for th in THRESHOLDS_C:
        exp[f"to_{th}_min"] = None
    if not rows:
        return exp
    early = [r for r in rows if r["t"] <= exp["start_ts"] + PEAK_WINDOW_S] or rows[:1]
    peak = max(early, key=lambda r: r["water_c"])
    exp["start_c"] = round(peak["water_c"], 2)
    exp["end_c"] = round(rows[-1]["water_c"], 2)
    after = [r for r in rows if r["t"] >= peak["t"]]
    for th in THRESHOLDS_C:
        if peak["water_c"] > th:
            hit = next((r for r in after if r["water_c"] <= th), None)
            if hit:
                exp[f"to_{th}_min"] = round((hit["t"] - peak["t"]) / 60, 1)
    return exp


def api_experiments(params):
    device = param(params, "device", "coaster-01")
    rows = query("SELECT * FROM experiments WHERE device = ? ORDER BY start_ts DESC", (device,))
    return [experiment_results(r) for r in rows]


def experiment_detail(exp_id):
    rows = query("SELECT * FROM experiments WHERE id = ?", (exp_id,))
    if not rows:
        raise ApiError(404, f"No experiment with id {exp_id}")
    exp = experiment_results(rows[0])
    end = exp["end_ts"] or time.time()
    exp["readings"] = query(
        "SELECT server_ts AS t, " + ", ".join(FIELDS) + " FROM readings "
        "WHERE device = ? AND server_ts >= ? AND server_ts <= ? ORDER BY server_ts",
        (exp["device"], exp["start_ts"], end),
    )
    return exp


def experiment_readings_csv(exp_id):
    exp = experiment_detail(exp_id)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["time", "elapsed_s"] + FIELDS)
    for r in exp["readings"]:
        w.writerow([time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(r["t"])), round(r["t"] - exp["start_ts"], 1)]
                   + [r[f] for f in FIELDS])
    return buf.getvalue()


def experiments_csv(params):
    rows = api_experiments(params)
    cols = ["id", "start_ts", "end_ts", "duration_min", "volume_ml", "lid", "cup", "start_c", "end_c"]
    cols += [f"to_{th}_min" for th in THRESHOLDS_C] + ["samples", "notes"]
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=cols, extrasaction="ignore")
    w.writeheader()
    for r in reversed(rows):
        r = dict(r)
        for k in ("start_ts", "end_ts"):
            if r[k]:
                r[k] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(r[k]))
        w.writerow(r)
    return buf.getvalue()


def clean_setup(body):
    try:
        volume = float(body["volume_ml"]) if body.get("volume_ml") not in (None, "") else None
    except (TypeError, ValueError):
        raise ApiError(400, "volume_ml must be a number")
    if volume is not None and volume <= 0:
        raise ApiError(400, "volume_ml must be positive")
    return {
        "volume_ml": volume,
        "lid": 1 if body.get("lid") else 0,
        "cup": str(body.get("cup") or "")[:60],
        "notes": str(body.get("notes") or "")[:300],
    }


def get_settings(params=None):
    row = query("SELECT volume_ml, lid, cup, notes, auto FROM experiment_settings WHERE id = 1")[0]
    row["lid"], row["auto"] = bool(row["lid"]), bool(row["auto"])
    return row


def put_settings(body):
    merged = {**get_settings(), **body}
    setup = clean_setup(merged)
    auto = 1 if merged.get("auto") else 0
    execute(
        "UPDATE experiment_settings SET volume_ml = ?, lid = ?, cup = ?, notes = ?, auto = ? WHERE id = 1",
        (setup["volume_ml"], setup["lid"], setup["cup"], setup["notes"], auto),
    )
    execute(
        "UPDATE experiments SET volume_ml = ?, lid = ?, cup = ?, notes = ? WHERE end_ts IS NULL",
        (setup["volume_ml"], setup["lid"], setup["cup"], setup["notes"]),
    )
    return get_settings()


def insert_experiment(device, start_ts, setup):
    cur = execute(
        "INSERT INTO experiments (device, start_ts, volume_ml, lid, cup, notes) VALUES (?, ?, ?, ?, ?, ?)",
        (device, start_ts, setup["volume_ml"], setup["lid"], setup["cup"], setup["notes"]),
    )
    return cur.lastrowid


def start_experiment(body):
    device = body.get("device", "coaster-01")
    running = query("SELECT id FROM experiments WHERE device = ? AND end_ts IS NULL", (device,))
    if running:
        raise ApiError(409, f"Experiment {running[0]['id']} is still running; stop it first.")
    setup = clean_setup(body) if body else clean_setup(get_settings())
    return {"id": insert_experiment(device, time.time(), setup)}


def find_pour(rows):
    """Return the time a pour began in `rows` (oldest first), or None.

    A pour is a rise of POUR_RISE_C within POUR_WINDOW_S that ends above POUR_MIN_C.
    The returned time is the last reading before the rise, so the experiment starts
    just before the hot water arrived.
    """
    for i, peak in enumerate(rows):
        if peak["water_c"] < POUR_MIN_C:
            continue
        before = [r for r in rows[:i] if peak["t"] - r["t"] <= POUR_WINDOW_S]
        if not before:
            continue
        low = min(r["water_c"] for r in before)
        if peak["water_c"] - low >= POUR_RISE_C:
            return max(r["t"] for r in before if r["water_c"] <= low + 1)
    return None


def was_hot(device, start_ts):
    """True if the water has been above POUR_MIN_C since start_ts. A cold drink started by hand never is,
    so it is not ended by the cooled-down rule and runs until Stop, no data, or the time limit."""
    peak = query("SELECT MAX(water_c) AS c FROM readings WHERE device = ? AND server_ts >= ?", (device, start_ts))[0]["c"]
    return peak is not None and peak >= POUR_MIN_C


def detect_experiments(device="coaster-01", now=None):
    """Start and end experiments automatically. Safe to call repeatedly."""
    now = now or time.time()
    settings = get_settings()
    running = query("SELECT * FROM experiments WHERE device = ? AND end_ts IS NULL", (device,))
    recent = query(
        "SELECT server_ts AS t, water_c FROM readings WHERE device = ? AND server_ts >= ? "
        "AND water_c IS NOT NULL ORDER BY server_ts",
        (device, now - POUR_WINDOW_S - 60),
    )
    pour = find_pour(recent)

    if running:
        exp = running[0]
        last = query(
            "SELECT server_ts AS t, water_c FROM readings WHERE device = ? AND server_ts >= ? "
            "AND water_c IS NOT NULL ORDER BY server_ts DESC LIMIT 1",
            (device, exp["start_ts"]),
        )
        end_at = None
        if pour and pour > exp["start_ts"] + MIN_GAP_S:
            end_at = pour
        elif not last:
            if now - exp["start_ts"] > NO_DATA_S:
                end_at = exp["start_ts"]
        elif now - last[0]["t"] > NO_DATA_S:
            end_at = last[0]["t"]
        elif (last[0]["water_c"] <= END_BELOW_C and last[0]["t"] > exp["start_ts"] + PEAK_WINDOW_S
              and was_hot(device, exp["start_ts"])):
            end_at = last[0]["t"]
        elif now - exp["start_ts"] > MAX_DURATION_S:
            end_at = now
        if end_at is None:
            return
        execute("UPDATE experiments SET end_ts = ? WHERE id = ?", (end_at, exp["id"]))

    if not settings["auto"] or pour is None:
        return
    latest = query("SELECT start_ts FROM experiments WHERE device = ? ORDER BY start_ts DESC LIMIT 1", (device,))
    if latest and pour < latest[0]["start_ts"] + MIN_GAP_S:
        return
    insert_experiment(device, pour, clean_setup(settings))


def detector_loop():
    while True:
        try:
            detect_experiments()
        except Exception as e:
            print(f"experiment detection skipped: {e}")
        time.sleep(DETECT_EVERY_S)


def fetch_weather():
    with urllib.request.urlopen(WEATHER_URL, timeout=10) as r:
        current = json.load(r)["current"]
    execute("INSERT INTO weather VALUES (" + ", ".join("?" * (1 + len(WEATHER_FIELDS))) + ")", [time.time()] + [current.get(f) for f in WEATHER_FIELDS])


def weather_loop():
    while True:
        try:
            fetch_weather()
        except Exception as e:           # offline or the service is down: try again next time
            print(f"weather skipped: {e}")
        time.sleep(WEATHER_EVERY_S)


def api_weather(params):
    start, end = window(params)
    cols = "server_ts AS t, " + ", ".join(WEATHER_FIELDS)
    latest = query(f"SELECT {cols} FROM weather ORDER BY server_ts DESC LIMIT 1")
    points = query(f"SELECT {cols} FROM weather WHERE server_ts >= ? AND server_ts <= ? ORDER BY t", (start, end))
    return {"latest": latest[0] if latest else None, "points": points}


def stop_experiment(exp_id):
    cur = execute("UPDATE experiments SET end_ts = ? WHERE id = ? AND end_ts IS NULL", (time.time(), exp_id))
    if cur.rowcount == 0:
        raise ApiError(404, f"No running experiment with id {exp_id}")
    return {"id": exp_id, "stopped": True}


def delete_experiment(exp_id):
    cur = execute("DELETE FROM experiments WHERE id = ?", (exp_id,))
    if cur.rowcount == 0:
        raise ApiError(404, f"No experiment with id {exp_id}")
    return {"id": exp_id, "deleted": True}


def api_events(params):
    device = param(params, "device", "coaster-01")
    try:
        since = float(param(params, "since", time.time() - 86400))
    except ValueError:
        raise ApiError(400, "since must be Unix seconds")
    try:
        return query(
            "SELECT id, server_ts AS t, type, ml, after_g FROM events "
            "WHERE device = ? AND server_ts > ? ORDER BY server_ts LIMIT 500",
            (device, since),
        )
    except sqlite3.OperationalError:
        return []   # logger has not created the events table yet


def api_songs(params=None):
    if not MUSIC_DIR.is_dir():
        return []
    return sorted((f.name for f in MUSIC_DIR.iterdir() if f.is_file() and f.suffix.lower() in AUDIO_TYPES), key=str.lower)


def save_song(name, data):
    """Store an uploaded song. The name is reduced to a plain file name with an audio extension."""
    name = Path(name.replace("\\", "/")).name.strip()
    if not name or name.startswith(".") or Path(name).suffix.lower() not in AUDIO_TYPES:
        raise ApiError(400, "name must end in " + ", ".join(sorted(AUDIO_TYPES)))
    if not data:
        raise ApiError(400, "the file is empty")
    MUSIC_DIR.mkdir(exist_ok=True)
    (MUSIC_DIR / name).write_bytes(data)
    return {"saved": name, "bytes": len(data)}


CMD_LIMITS = {"d": (30, 80), "b": (1, 80)}
_mqtt = None
_mqtt_lock = threading.Lock()


def mqtt_client():
    """One broker connection shared by every request; music bars arrive ~15 times a second."""
    global _mqtt
    with _mqtt_lock:
        if _mqtt is None:
            try:
                import paho.mqtt.client as mqtt
            except ImportError:
                raise ApiError(503, "Install paho-mqtt (pip3 install paho-mqtt) to send commands")
            client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="coaster-dashboard")
            try:
                client.connect(BROKER, 1883, keepalive=60)
            except OSError as e:
                raise ApiError(503, f"MQTT broker not reachable: {e}")
            client.loop_start()   # reconnects by itself if the broker restarts
            _mqtt = client
        return _mqtt


def send_command(body):
    """Validate a command from the app and publish it to the coaster's cmd topic."""
    cmd = str(body.get("cmd", "")).strip()
    device = str(body.get("device", "coaster-01"))
    parts = cmd.split()
    if parts and parts[0] == "m":
        bars = parts[1] if len(parts) > 1 else ""
        beat = parts[2] if len(parts) > 2 else "0"
        level = parts[3] if len(parts) > 3 else "5"
        if (len(parts) > 4 or len(bars) != 8 or any(ch not in "012345678" for ch in bars) or beat not in ("0", "1")
                or len(level) != 1 or level not in "0123456789"):
            raise ApiError(400, "m needs 8 digits 0-8, a beat flag 0 or 1 and an intensity 0-9")
        cmd = f"m {bars} {beat} {level}"
    elif not parts or parts[0] not in ("t", "e", "r", "s", "d", "b") or len(parts) > 2:
        raise ApiError(400, "cmd must be one of: t, e, r, s, d <C>, b <1-80>, m <bars> <beat>")
    elif parts[0] in CMD_LIMITS:
        lo, hi = CMD_LIMITS[parts[0]]
        try:
            value = float(parts[1])
        except (IndexError, ValueError):
            raise ApiError(400, f"{parts[0]} needs a number between {lo} and {hi}")
        if not lo <= value <= hi:
            raise ApiError(400, f"{parts[0]} needs a number between {lo} and {hi}")
        cmd = f"{parts[0]} {value:g}"
    elif len(parts) > 1:
        raise ApiError(400, f"{parts[0]} takes no value")
    if not device.replace("-", "").isalnum():
        raise ApiError(400, "bad device id")
    info = mqtt_client().publish(f"coaster/{device}/cmd", cmd)
    if info.rc != 0:
        raise ApiError(503, "MQTT broker not reachable right now; is mosquitto running?")
    return {"sent": cmd, "device": device}


GET_ROUTES = {
    "/api/songs": api_songs,
    "/api/events": api_events,
    "/api/weather": api_weather,
    "/api/devices": api_devices,
    "/api/latest": api_latest,
    "/api/readings": api_readings,
    "/api/stats": api_stats,
    "/api/experiments": api_experiments,
    "/api/experiment-settings": get_settings,
}


def experiment_id(path, suffix=""):
    """Parse /api/experiments/<id><suffix> and return the id, or None."""
    prefix = "/api/experiments/"
    if not path.startswith(prefix) or not path.endswith(suffix):
        return None
    middle = path[len(prefix):len(path) - len(suffix)] if suffix else path[len(prefix):]
    return int(middle) if middle.isdigit() else None


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        url = urlparse(self.path)
        params = parse_qs(url.query)
        try:
            if url.path in ("/", "/index.html"):
                self.send(200, INDEX_HTML.read_bytes(), "text/html; charset=utf-8")
            elif url.path in ("/app", "/app.html"):
                self.send(200, APP_HTML.read_bytes(), "text/html; charset=utf-8")
            elif url.path.startswith("/music/"):
                self.send_song(unquote(url.path[len("/music/"):]))
            elif url.path in ("/experiment", "/experiment.html"):
                self.send(200, EXPERIMENT_HTML.read_bytes(), "text/html; charset=utf-8")
            elif experiment_id(url.path, "/readings.csv") is not None:
                exp_id = experiment_id(url.path, "/readings.csv")
                self.send(200, experiment_readings_csv(exp_id).encode(), "text/csv; charset=utf-8",
                          {"Content-Disposition": f'attachment; filename="experiment_{exp_id}.csv"'})
            elif experiment_id(url.path) is not None:
                self.send_json(200, experiment_detail(experiment_id(url.path)))
            elif url.path == "/api/experiments.csv":
                self.send(200, experiments_csv(params).encode(), "text/csv; charset=utf-8",
                          {"Content-Disposition": 'attachment; filename="experiments.csv"'})
            elif url.path.startswith("/voice/"):
                name = url.path[len("/voice/"):]
                if not re.fullmatch(r"[a-z0-9-]+\.mp3", name) or not (VOICE_DIR / name).is_file():   # plain names only, so no path can escape the folder
                    raise ApiError(404, "no such recording")
                self.send(200, (VOICE_DIR / name).read_bytes(), "audio/mpeg")
            elif url.path in GET_ROUTES:
                self.send_json(200, GET_ROUTES[url.path](params))
            else:
                self.send_json(404, {"error": "not found"})
        except ApiError as e:
            self.send_json(e.status, {"error": e.message})

    def do_POST(self):
        path = urlparse(self.path).path
        try:
            if path == "/api/experiments":
                self.send_json(201, start_experiment(self.read_body()))
            elif path == "/api/songs":
                # shortcut: anyone on the Wi-Fi can add songs; put a password on this before using it outside home
                length = int(self.headers.get("Content-Length") or 0)
                if length > MAX_SONG_BYTES:
                    raise ApiError(413, f"songs can be at most {MAX_SONG_BYTES // 1024 // 1024} MB")
                name = param(parse_qs(urlparse(self.path).query), "name", "")
                self.send_json(201, save_song(name, self.rfile.read(length)))
            elif path == "/api/cmd":
                self.send_json(200, send_command(self.read_body()))
            elif experiment_id(path, "/stop") is not None:
                self.send_json(200, stop_experiment(experiment_id(path, "/stop")))
            else:
                self.send_json(404, {"error": "not found"})
        except ApiError as e:
            self.send_json(e.status, {"error": e.message})

    def do_PUT(self):
        path = urlparse(self.path).path
        try:
            if path == "/api/experiment-settings":
                self.send_json(200, put_settings(self.read_body()))
            else:
                self.send_json(404, {"error": "not found"})
        except ApiError as e:
            self.send_json(e.status, {"error": e.message})

    def do_DELETE(self):
        path = urlparse(self.path).path
        try:
            exp_id = experiment_id(path)
            if exp_id is None:
                self.send_json(404, {"error": "not found"})
            else:
                self.send_json(200, delete_experiment(exp_id))
        except ApiError as e:
            self.send_json(e.status, {"error": e.message})

    def read_body(self):
        length = int(self.headers.get("Content-Length") or 0)
        if not length:
            return {}
        try:
            body = json.loads(self.rfile.read(length))
        except json.JSONDecodeError:
            raise ApiError(400, "body must be JSON")
        if not isinstance(body, dict):
            raise ApiError(400, "body must be a JSON object")
        return body

    def send_song(self, name):
        if name not in api_songs():   # only files listed from the music folder, so no path can escape it
            raise ApiError(404, "no such song")
        data = (MUSIC_DIR / name).read_bytes()
        ctype = AUDIO_TYPES[Path(name).suffix.lower()]
        m = re.fullmatch(r"bytes=(\d*)-(\d*)", self.headers.get("Range") or "")
        if not m or not (m.group(1) or m.group(2)):
            return self.send(200, data, ctype, {"Accept-Ranges": "bytes"})
        if m.group(1):
            start, end = int(m.group(1)), min(int(m.group(2) or len(data) - 1), len(data) - 1)
        else:                          # bytes=-N means the last N bytes
            start, end = max(0, len(data) - int(m.group(2))), len(data) - 1
        if start > end:
            return self.send(416, b"", ctype, {"Content-Range": f"bytes */{len(data)}"})
        self.send(206, data[start:end + 1], ctype, {"Accept-Ranges": "bytes", "Content-Range": f"bytes {start}-{end}/{len(data)}"})

    def send_json(self, status, obj):
        self.send(status, json.dumps(obj).encode(), "application/json")

    def send(self, status, body, content_type, extra_headers=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra_headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        pass


if __name__ == "__main__":
    init_db()
    threading.Thread(target=detector_loop, daemon=True).start()
    threading.Thread(target=weather_loop, daemon=True).start()
    print(f"Dashboard on http://localhost:{PORT}  (reading {DB_PATH})  - Ctrl+C to stop")
    try:
        ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
