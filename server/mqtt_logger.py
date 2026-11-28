"""Smart Coaster – MQTT logger.

Subscribes to every coaster topic and stores each reading in SQLite.
Runs on the laptop next to the broker.

    pip3 install paho-mqtt
    python3 mqtt_logger.py
"""
import json
import sqlite3
import time
from pathlib import Path

import paho.mqtt.client as mqtt

BROKER = "localhost"
PORT = 1883
TOPICS = ["coaster/+/sensors", "coaster/+/events"]
DB_PATH = Path(__file__).resolve().parent / "coaster.db"

# A sensor missing from a message (the probe when it is unplugged) is stored as NULL.
SENSOR_FIELDS = ["water_c", "weight_g", "ir_object_c", "ir_ambient_c"]

db = sqlite3.connect(DB_PATH, check_same_thread=False)
db.execute(
    """
    CREATE TABLE IF NOT EXISTS readings (
        id           INTEGER PRIMARY KEY AUTOINCREMENT,
        server_ts    REAL NOT NULL,   -- laptop/Pi clock, Unix seconds
        device       TEXT,
        device_ts    INTEGER,         -- ESP32 clock (NTP), Unix seconds
        water_c      REAL,
        weight_g     REAL,
        ir_object_c  REAL,
        ir_ambient_c REAL,
        raw          TEXT             -- full JSON, in case new fields appear
    )
    """
)
db.execute("CREATE INDEX IF NOT EXISTS idx_device_time ON readings (device, server_ts)")
db.execute(
    """
    CREATE TABLE IF NOT EXISTS events (
        id        INTEGER PRIMARY KEY AUTOINCREMENT,
        server_ts REAL NOT NULL,
        device    TEXT,
        device_ts INTEGER,
        type      TEXT,               -- drink, emptied, refill, ready
        ml        REAL,
        before_g  REAL,
        after_g   REAL,
        raw       TEXT
    )
    """
)
db.commit()


def on_connect(client, userdata, flags, reason_code, properties):
    print(f"Connected to broker ({reason_code}); subscribing to {TOPICS}")
    for topic in TOPICS:
        client.subscribe(topic)


def on_message(client, userdata, msg):
    raw = msg.payload.decode("utf-8", errors="replace")
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        print(f"Skipped non-JSON message on {msg.topic}: {raw}")
        return

    if msg.topic.endswith("/events"):
        db.execute(
            "INSERT INTO events (server_ts, device, device_ts, type, ml, before_g, after_g, raw) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [time.time(), data.get("device"), data.get("ts"), data.get("type"),
             data.get("ml"), data.get("before_g"), data.get("after_g"), raw],
        )
        db.commit()
        print(f"{time.strftime('%H:%M:%S')}  EVENT  {raw}")
        return

    row = [time.time(), data.get("device"), data.get("ts")]
    row += [data.get(f) for f in SENSOR_FIELDS]
    row.append(raw)
    db.execute(
        "INSERT INTO readings (server_ts, device, device_ts, "
        + ", ".join(SENSOR_FIELDS)
        + ", raw) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        row,
    )
    db.commit()
    print(f"{time.strftime('%H:%M:%S')}  {msg.topic}  {raw}")


client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="coaster-logger")
client.on_connect = on_connect
client.on_message = on_message
client.connect(BROKER, PORT, keepalive=60)
print(f"Logging to {DB_PATH} – press Ctrl+C to stop")
try:
    client.loop_forever()
except KeyboardInterrupt:
    print("\nStopped.")
finally:
    db.close()
