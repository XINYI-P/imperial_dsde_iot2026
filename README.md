# Sip – Smart Hydration Coaster

Sensing and Internet of Things coursework, Dyson School of Design Engineering, Imperial College London.

A coaster that weighs the drink with a load cell and measures the outside of the glass with an infrared
thermometer. Cooling experiments with a probe in the water as ground truth train a soft sensor
(`analysis/cooling.py`); the firmware runs it to estimate the drink's temperature from outside and
count down until it is ready.
The coaster shows its state on an 8×8 LED matrix under the glass and in a phone web app, which also
speaks reminders and plays music with a matching light show.

## Architecture

```
load cell + HX711, MLX90614 IR thermometer, DS18B20 probe (experiments only)
        │
   ESP32-S3 ──Wi-Fi / MQTT──▶ Mosquitto ──▶ mqtt_logger.py ──▶ SQLite (server/coaster.db)
        ▲                                                            │
        └────────── commands (MQTT) ◀──── dashboard.py ◀─────────────┘
                                           │        ▲
              dashboard, REST API, phone app        Open-Meteo weather API
```

## Repository layout

| Path | What it is |
| --- | --- |
| `firmware/coaster/` | Main ESP32-S3 sketch: load cell, IR thermometer, optional probe, LED matrix, drink events, commands over MQTT, music light show, DDP pixel input |
| `firmware/coaster_mqtt_ds18b20/` | First pipeline test: DS18B20 probe only |
| `server/mosquitto.conf` | Development config for the Mosquitto MQTT broker (port 1883) |
| `server/mqtt_logger.py` | Subscribes to `coaster/+/sensors` and `coaster/+/events`; stores readings and events in `server/coaster.db` |
| `server/dashboard.py` | Standard-library web server: dashboard, phone app, REST API, automatic cooling experiments, weather logging |
| `server/static/` | `index.html` dashboard, `experiment.html` one experiment, `app.html` phone app |
| `server/ddp_demo.py` | Sends a moving colour wave to the matrix over DDP, to test network pixels |
| `analysis/cooling.py` | Cooling-run analysis: Newton's law fits, soft sensor for water temperature (leave-one-run-out), countdown, model comparison, figures |
| `analysis/replay_firmware.py` | Feeds the recorded runs through the firmware's own soft-sensor, countdown and ready code and checks that it says ready near 60 °C |
| `data/cooling/` | Recorded runs, one CSV each: `run<N>_<volume>ml.csv`, plus `other_cup_run12.csv` (a second glass) and `cold_run13.csv` (cold water) |
| `hardware/` | Enclosure as code: `python3 hardware/sip_parts.py` writes STL files for the base, tray, spacer, top plate and IR clip, using the small modeller in `sdfcad.py` (needs numpy) |

## Running it

1. Broker: `cd server && mosquitto -c mosquitto.conf -v`
2. Logger: `pip3 install paho-mqtt && python3 server/mqtt_logger.py`
3. Dashboard: `python3 server/dashboard.py`, then open <http://localhost:8000>. The phone app is at
   `http://<laptop IP>:8000/app` on the same network.
4. Firmware: copy `firmware/coaster/secrets.example.h` to `secrets.h`, fill in WiFi and broker IP, open
   `coaster.ino` in Arduino IDE (board: ESP32S3 Dev Module, Flash 16MB, PSRAM OPI), install PubSubClient,
   HX711 (Bogdan Necula), Adafruit MLX90614, OneWire, DallasTemperature and Adafruit NeoMatrix, then upload.
5. Scale calibration (Serial Monitor, 115200, newline): empty coaster → `t`; known mass on → `c <grams>`;
   empty cup on → `e`. Values are kept in flash across restarts. `p` prints status; the other commands
   are listed at the top of `coaster.ino`.
6. Analysis: `pip3 install numpy matplotlib scikit-learn && python3 analysis/cooling.py` prints the results
   and writes the figures to `report/figs/`. `python3 analysis/replay_firmware.py` replays the recorded runs
   through the firmware code (needs a C++ compiler).

The weather is fetched from Open-Meteo (no key needed) every ten minutes; set `LATITUDE` and `LONGITUDE`
at the top of `server/dashboard.py` to where the coaster is.

## Wiring

| Part | ESP32-S3 pins |
| --- | --- |
| DS18B20 probe (optional, used as ground truth in cooling runs) | IO4, 4.7 kΩ pull-up to 3.3 V |
| HX711 | DT → IO5, SCK → IO6, VCC 3.3 V |
| LED matrix 8×8 WS2812B | DIN → IO7, 5 V |
| MLX90614 | SDA → IO8, SCL → IO9, VIN 3.3 V |

## MQTT messages

`coaster/<id>/sensors`, once per second:
`{"device","ts","weight_g","ir_object_c","ir_ambient_c","water_c","water_est_c","intake_ml","eta_min","drink_c"}`
(missing values are `null`; `water_c` only when the probe is connected; `water_est_c` is the soft sensor's
estimate of the drink; `eta_min` is the countdown in minutes).

`coaster/<id>/events`, when the cup's resting weight changes by 8 g or more, or the drink becomes drinkable:
`{"device","ts","type","ml","before_g","after_g","lifted","intake_ml"}` with `type` = `drink`, `emptied`
(weight fell to the empty cup; counted as drunk), `refill` or `ready`. Small nudges and slow evaporation are ignored.

`coaster/<id>/cmd`: commands to the coaster, the same as the serial commands (sent by the app through `/api/cmd`).

## REST API

| Endpoint | Returns |
| --- | --- |
| `GET /api/devices` | Devices seen so far, last report time, online flag |
| `GET /api/latest?device=coaster-01` | Most recent reading and its age in seconds |
| `GET /api/readings?device=coaster-01&minutes=60` | Time series; long ranges are averaged to about 1,200 points |
| `GET /api/stats?device=coaster-01&minutes=60` | Count, min, max and mean of each field |
| `GET /api/events?since=<unix s>` | Drink, refill, emptied and ready events after that time |
| `GET /api/weather?minutes=60` | Logged outdoor weather: the latest values and a series |
| `GET /api/experiments` | Cooling experiments with start temperature and time to 60 °C / 45 °C |
| `GET /api/experiments/<id>` | One experiment with every reading in it |
| `GET /api/experiments.csv`, `/api/experiments/<id>/readings.csv` | The same data as CSV |
| `GET` / `PUT /api/experiment-settings` | Volume, lid, cup and notes applied to new experiments; `auto` on/off |
| `POST /api/experiments` | Start an experiment by hand |
| `POST /api/experiments/<id>/stop`, `DELETE /api/experiments/<id>` | Stop an experiment, or delete its record (readings are kept) |
| `POST /api/cmd` | `{"cmd": "t"}` sends a checked command to the coaster over MQTT |
| `GET /api/songs`, `GET /music/<file>`, `POST /api/songs?name=<file>` | The app's playlist in `server/music`, one song, and adding a song |

`readings` and `stats` also accept `start` and `end` (Unix seconds) instead of `minutes`.

## Cooling experiments

With Auto on, pouring hot water onto the probe (a rise of at least 15 °C within 90 s, ending above
50 °C) starts an experiment using the current set-up. It ends when the water reaches 35 °C, when no
readings arrive for 2 minutes, after 2 hours, or when the next pour is detected. Cold drinks do not
trigger this: start them with the Start button on the dashboard and stop them there. The thresholds
are constants at the top of `server/dashboard.py`.
