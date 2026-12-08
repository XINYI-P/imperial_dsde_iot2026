// Sip smart coaster – main firmware
// Load cell (HX711), IR thermometer (MLX90614), optional DS18B20 probe, 8x8 WS2812B matrix.
// Publishes one JSON reading per second and a JSON event whenever the cup weight changes.
// Estimates the drink's temperature from outside with the soft sensor from analysis/cooling.py
// and counts down until it is drinkable.
//
// Libraries: PubSubClient, HX711 (Bogdan Necula), Adafruit MLX90614,
//            OneWire, DallasTemperature, Adafruit NeoMatrix (+ GFX, NeoPixel)
//
// Commands, from the serial monitor (115200 baud, newline) or as the payload on coaster/coaster-01/cmd:
//   t        tare: run with nothing on the coaster
//   c 330    calibrate: put a known mass on (grams) and send its weight
//   e        save the current reading as the empty-cup weight
//   r        reset today's intake
//   p        print status
//   s        flash white as when a drink is ready: for 5 s, or with a glass on until it is lifted (display test)
//   d 55     drinkable temperature in C (saved)
//   b 30     matrix brightness 1-80 (saved)
//   m 34567654 1 7   music from the phone app: 8 band levels 0-8, 1 on a beat, then how intense
//                    this part of the song is (0 quiet verse - 9 climax); starts the light show

#include <WiFi.h>
#include <WiFiUdp.h>
#include <PubSubClient.h>
#include <Preferences.h>
#include <Wire.h>
#include <HX711.h>
#include <Adafruit_MLX90614.h>
#include <OneWire.h>
#include <DallasTemperature.h>
#include <Adafruit_GFX.h>
#include <Adafruit_NeoMatrix.h>
#include <time.h>
#include "secrets.h"

// ---------- pins ----------
const int PIN_PROBE = 4;
const int PIN_HX_DT = 5, PIN_HX_SCK = 6;
const int PIN_MATRIX = 7;
const int PIN_SDA = 8, PIN_SCL = 9;

// ---------- settings ----------
const int   MQTT_PORT    = 1883;
const char* DEVICE_ID    = "coaster-01";
const char* TOPIC_SENSOR = "coaster/coaster-01/sensors";
const char* TOPIC_EVENT  = "coaster/coaster-01/events";
const char* TOPIC_CMD    = "coaster/coaster-01/cmd";
const char* TZ_LONDON    = "GMT0BST,M3.5.0/1,M10.5.0";
const unsigned long SEND_MS = 1000;
const float DAILY_GOAL_ML   = 2000;
const float LIFTED_BELOW_G  = 20;   // less than this on the plate = cup is off
const float STEP_G          = 8;    // smaller changes are noise, condensation or a nudge
const float STABLE_SPREAD_G = 2;    // max-min over the last second
const unsigned long HIST_EVERY_MS = 10000;
const int HIST_N            = 13;   // 2 minutes of wall readings, for how fast the wall is changing

HX711 scale;
Adafruit_MLX90614 mlx;
OneWire oneWire(PIN_PROBE);
DallasTemperature probe(&oneWire);
Adafruit_NeoMatrix matrix(8, 8, PIN_MATRIX,
  NEO_MATRIX_TOP + NEO_MATRIX_LEFT + NEO_MATRIX_ROWS + NEO_MATRIX_PROGRESSIVE, NEO_GRB + NEO_KHZ800);
WiFiClient net;
PubSubClient mqtt(net);
Preferences prefs;

// calibration and daily total, kept in flash
long  hxOffset = 0;
float hxFactor = 0;      // raw counts per gram; 0 = not calibrated yet
float cupGrams = 0;      // empty cup; 0 = not set
float intakeMl = 0;
float drinkC = 60;       // compared with the estimated drink temperature, not the wall
uint8_t brightness = 20;
long  intakeDay = 0;     // YYYYMMDD (London) the total belongs to

bool hasMlx = false, hasProbe = false;
float irObject = NAN, irAmbient = NAN, probeC = NAN;

// last second of weights, for the stability check
const int N = 10;
float buf[N];
int bufLen = 0, bufPos = 0;
float weightNow = NAN;        // mean of the buffer
float settledWeight = NAN;    // last stable weight with the cup on
bool  wasLifted = false;
unsigned long lastSend = 0, lastMqttTry = 0;

// wall reading every 10 s while the cup is on, for the soft sensor
float hist[HIST_N];
int histLen = 0, histPos = 0;
unsigned long lastHist = 0, smileUntil = 0;
bool wasHot = false;
unsigned long musicUntil = 0;   // the phone app is streaming music bars until then
bool flashing = false;          // the smiley is flashing: flashLoop owns the matrix
// Music mode drives every LED, so it is brighter than the status display but still capped for a USB port:
// simulated LED current at this level is at most 0.2 A on average and 0.6 A in the brightest frame.
const uint8_t MUSIC_BRIGHTNESS = 64;
uint8_t musBars[8];             // latest column heights from the phone
float musShown[8];              // what is drawn: jumps up with the music, falls back slowly
unsigned long musBeatAt = 0, lastMusFrame = 0;
uint16_t musHue = 0;
bool musWasOn = false;
// Seen through a glass of water the matrix is not a picture, it is the light source: single pixels
// and shapes are lost in the refraction, but colour, brightness and movement fill the whole glass.
// So every scene is a moving field of light. They change on a beat every 8 s or so:
// 0 aurora, 1 vortex, 2 ripples, 3 starlight, 4 heartbeat (centre against rim)
const uint8_t SCENES = 5;
uint8_t musScene = 0;
unsigned long musSceneAt = 0;
// How intense this part of the song is, 0-1, sent by the phone. The show is held back in quiet
// parts (dim, slow, deep blue) so that the chorus can be bright, fast, pink and full of sparks,
// and a sudden jump (the drop) sets off a burst of light through the whole glass.
float musLevelTarget = 0.5f, musLevel = 0.5f, musLevelSlow = 0.5f, musClock = 0;
unsigned long musBurstAt = 0;

void nextScene() {
  // quiet parts stay with the two calm scenes, aurora (0) and starlight (3)
  if (musLevel < 0.3f) musScene = musScene == 0 ? 3 : 0;
  else musScene = (musScene + 1) % SCENES;
  musSceneAt = millis();
}
float etaMin = NAN;     // last countdown shown, published so the phone app can show it too
float waterEst = NAN;   // estimated drink temperature, published as water_est_c

// ---------- 3x5 font for "+150" ----------
const char FONT_CHARS[] = "0123456789+-. MLC";
const uint16_t FONT[] = {0b111101101101111, 0b010110010010111, 0b110001010100111, 0b110001010001110,
  0b101101111001001, 0b111100110001110, 0b011100111101111, 0b111001010010010, 0b111101111101111,
  0b111101111001110, 0b000010111010000, 0b000000111000000, 0b000000000000010, 0b000000000000000,
  0b101111111101101, 0b100100100100111, 0b011100100100011};

void drawSmallChar(int x, int y, char c, uint16_t color) {
  const char* p = strchr(FONT_CHARS, c);
  if (!p) return;
  uint16_t g = FONT[p - FONT_CHARS];
  for (int r = 0; r < 5; r++)
    for (int i = 0; i < 3; i++)
      if (g & (1 << (14 - (r * 3 + i)))) matrix.drawPixel(x + i, y + r, color);
}

void scrollText(const char* s, uint16_t color) {
  int w = strlen(s) * 4;
  for (int x = 8; x > -w; x--) {
    matrix.fillScreen(0);
    for (int i = 0; s[i]; i++) drawSmallChar(x + i * 4, 1, s[i], color);
    matrix.show();
    delay(70);
  }
}

// ---------- display ----------
// Same palette as the dashboard, so the coaster and the web page agree.
uint16_t tempColor(float c) {
  if (isnan(c)) return matrix.Color(40, 40, 40);
  if (c < 10) return matrix.Color(0x6a, 0x7f, 0xc9);
  if (c < 25) return matrix.Color(0x75, 0x93, 0xb5);
  if (c < 45) return matrix.Color(0x82, 0xa0, 0x7f);
  if (c < 60) return matrix.Color(0xcf, 0x91, 0x6c);
  if (c < 65) return matrix.Color(0xcc, 0x77, 0x66);
  return matrix.Color(0xb8, 0x5f, 0x5a);
}

// The cup's flat bottom is a circle about as wide as the matrix, so the corners are hidden.
// This ring uses the 20 pixels nearest that circle's edge, clockwise from the top.
const int8_t RING[][2] = {{2,0},{3,0},{4,0},{5,0},{6,1},{7,2},{7,3},{7,4},{7,5},{6,6},
                          {5,7},{4,7},{3,7},{2,7},{1,6},{0,5},{0,4},{0,3},{0,2},{1,1}};
const int RING_N = sizeof(RING) / sizeof(RING[0]);

// One frame of the light show, drawn about 30 times a second while the phone streams music.
// Louder music makes every scene brighter and faster; each beat flashes the whole glass,
// jumps the colour and sends a ring of light out from the centre.
void drawMusicFrame() {
  float energy = 0;
  for (int c = 0; c < 8; c++) {
    musShown[c] = max((float)musBars[c], musShown[c] - 0.45f);
    energy += musShown[c];
  }
  energy /= 64.0f;
  musLevel += (musLevelTarget - musLevel) * 0.08f;                    // follows within about half a second
  musLevelSlow += (musLevel - musLevelSlow) * 0.012f;                 // where the song was a few seconds ago
  if (musLevel > 0.7f && musLevel - musLevelSlow > 0.3f && millis() - musBurstAt > 4000) musBurstAt = millis();
  float burst = max(0.0f, 1.0f - (millis() - musBurstAt) / 700.0f);
  float gain = 0.30f + 0.70f * musLevel;
  float hit = 0.35f + 0.65f * musLevel;                               // how hard a beat lands
  musClock += 0.033f * (0.4f + 1.8f * musLevel);
  float t = musClock;
  float beatAge = (millis() - musBeatAt) / 1000.0f;
  float pulse = max(0.0f, 1.0f - beatAge * 3.0f);
  float flash = beatAge < 0.12f ? 1.0f - beatAge / 0.12f : 0.0f;
  float ringFade = max(0.0f, 1.0f - beatAge * 2.5f);
  musHue += 30 + (uint16_t)((energy * 300.0f + 300.0f) * musLevel);
  for (int y = 0; y < 8; y++) {
    for (int x = 0; x < 8; x++) {
      float dx = x - 3.5f, dy = y - 3.5f, dist = sqrtf(dx * dx + dy * dy);
      float v = 0, shift = 0, white = 0;      // brightness 0-1, colour offset, 0-1 towards white
      if (musScene == 0) {                    // aurora: slow curtains of colour drifting across
        float n = sinf(x * 0.7f + t * 0.9f) + sinf(y * 0.9f - t * 0.7f) + sinf((x + y) * 0.5f + t * 0.5f);
        v = 0.22f + 0.50f * energy + 0.28f * (0.5f + 0.5f * sinf(n * 1.5f + t));
        shift = n * 6000.0f;
      } else if (musScene == 1) {             // vortex: two bright arms spinning, faster when louder
        float arm = 0.5f + 0.5f * sinf(atan2f(dy, dx) * 2.0f + dist * 0.6f - t * (2.0f + 6.0f * energy));
        v = 0.10f + 0.90f * arm * arm * (0.55f + 0.45f * energy);
        shift = arm * 20000.0f;
      } else if (musScene == 2) {             // ripples: rings running outwards like a drop in the water
        float wave = 0.5f + 0.5f * sinf(dist * 1.6f - t * (4.0f + 8.0f * energy));
        v = 0.08f + 0.92f * wave * wave * (0.5f + 0.5f * energy);
        shift = dist * 3000.0f;
      } else if (musScene == 3) {             // starlight: deep blue with white sparks, more of them when louder
        float h = sinf(x * 12.9898f + y * 78.233f) * 43758.5453f;
        h -= floorf(h);                       // a fixed random number for each LED
        float spark = max(0.0f, sinf(t * (2.0f + 3.0f * h) + h * 40.0f) - (0.93f - 0.30f * energy)) * 8.0f;
        v = min(1.0f, 0.07f + spark);
        white = min(1.0f, spark);
        shift = 9000.0f;
      } else {                                // heartbeat: the centre flares on the beat, the rim glows between
        float core = max(0.0f, 1.0f - dist / 2.4f), rim = constrain((dist - 2.6f) / 1.5f, 0.0f, 1.0f);
        v = core * (0.15f + 0.85f * pulse) + rim * (0.25f + 0.60f * energy) * (1.0f - 0.6f * pulse);
        shift = rim * 20000.0f;
      }
      float ring = max(0.0f, 1.0f - fabsf(dist - beatAge * 14.0f)) * ringFade * hit;
      v = min(1.0f, v * gain + 0.8f * ring + 0.6f * flash * hit + burst);
      white = min(1.0f, white + 0.55f * ring + 0.45f * flash * hit + 0.7f * burst);
      if (musLevel > 0.75f && random(100) < (musLevel - 0.75f) * 60.0f) { v = 1.0f; white = 0.8f; }   // sparks in the climax
      // colours stay between cyan, blue, violet and pink: sweep there and back instead of round the whole wheel
      uint16_t phase = musHue + (uint16_t)(int32_t)shift;
      uint16_t tri = phase < 32768 ? phase * 2 : (65535 - phase) * 2;
      uint16_t hue = 30000 + (uint32_t)tri * (uint32_t)(10000.0f + 20000.0f * musLevel) / 65535;   // quiet: cyan to blue; climax: on to violet and pink
      matrix.setPassThruColor(Adafruit_NeoPixel::gamma32(Adafruit_NeoPixel::ColorHSV(hue, 255 - (uint8_t)(200.0f * white), (uint8_t)(255.0f * v))));
      matrix.drawPixel(x, y, 0);
    }
  }
  matrix.setPassThruColor();
  matrix.show();
}

// ---------- pixels over the network (DDP) ----------
// LedFx and similar light-show programs can drive the matrix directly: they send every pixel's colour
// in UDP packets on port 4048 (the Distributed Display Protocol). Add the coaster there as a DDP device
// with 64 pixels. While frames arrive they replace the built-in show; 1.5 s after they stop, it returns.
const uint16_t DDP_PORT = 4048;
const float DDP_MAX_AMPS = 0.6f;     // such programs can ask for 64 white LEDs at once; keep that inside what USB gives
WiFiUDP ddp;
bool ddpOpen = false;
unsigned long ddpUntil = 0;
uint8_t ddpRgb[192];                 // 64 pixels, row by row from the top left

// Copies the pixel data of one DDP packet into rgb. Returns true when the frame is complete (push flag).
bool ddpParse(const uint8_t* b, int len, uint8_t* rgb) {
  if (len < 10 || (b[0] & 0xC0) != 0x40) return false;          // not DDP version 1
  if (b[0] & 0x0E) return false;                                  // storage, reply or query: not pixel data
  int head = (b[0] & 0x10) ? 14 : 10;                             // an optional timecode follows the header
  uint32_t offset = ((uint32_t)b[4] << 24) | ((uint32_t)b[5] << 16) | ((uint32_t)b[6] << 8) | b[7];
  int count = (b[8] << 8) | b[9];
  if (len < head + count) return false;                           // shorter than it claims
  for (int i = 0; i < count; i++) {
    uint32_t at = offset + i;
    if (at >= 192) break;                                         // pixels the matrix does not have
    rgb[at] = b[head + i];
  }
  return b[0] & 0x01;
}

void ddpShow() {
  uint32_t sum = 0;
  for (int i = 0; i < 192; i++) sum += Adafruit_NeoPixel::gamma8(ddpRgb[i]);
  float amps = sum / 255.0f * 0.020f * max(brightness, MUSIC_BRIGHTNESS) / 255.0f;   // 20 mA for each colour at full
  float scale = amps > DDP_MAX_AMPS ? DDP_MAX_AMPS / amps : 1.0f;
  for (int i = 0; i < 64; i++) {
    uint8_t r = Adafruit_NeoPixel::gamma8(ddpRgb[i * 3]) * scale, g = Adafruit_NeoPixel::gamma8(ddpRgb[i * 3 + 1]) * scale, b = Adafruit_NeoPixel::gamma8(ddpRgb[i * 3 + 2]) * scale;
    matrix.setPassThruColor(((uint32_t)r << 16) | ((uint32_t)g << 8) | b);
    matrix.drawPixel(i % 8, i / 8, 0);
  }
  matrix.setPassThruColor();
  matrix.show();
}

void ddpLoop() {
  if (!ddpOpen) {
    if (WiFi.status() == WL_CONNECTED) ddpOpen = ddp.begin(DDP_PORT);
    return;
  }
  uint8_t packet[240];
  for (int size = ddp.parsePacket(); size > 0; size = ddp.parsePacket()) {
    int len = ddp.read(packet, sizeof(packet));
    if (ddpParse(packet, len, ddpRgb)) {
      ddpUntil = musicUntil = millis() + 1500;                    // also holds off the status display
      ddpShow();
    }
  }
}

// Runs the show while music arrives and hands the matrix back when it stops.
void musicLoop() {
  ddpLoop();
  bool on = (long)(musicUntil - millis()) > 0;
  if (on && !musWasOn) { matrix.setBrightness(max(brightness, MUSIC_BRIGHTNESS)); musScene = 0; musSceneAt = millis(); }
  if (on && millis() - musSceneAt > 12000) nextScene();   // no beat for a while
  if (!on && musWasOn) { matrix.setBrightness(brightness); memset(musShown, 0, sizeof(musShown)); }
  musWasOn = on;
  bool ddpOn = (long)(ddpUntil - millis()) > 0;                     // an outside program is drawing
  if (on && !ddpOn && millis() - lastMusFrame >= 33) { lastMusFrame = millis(); drawMusicFrame(); }
}

const uint8_t SMILE[8] = {0x3C, 0x42, 0xA5, 0x81, 0xA5, 0x99, 0x42, 0x3C};

void drawSmile() {
  for (int r = 0; r < 8; r++)
    for (int c = 0; c < 8; c++)
      if ((SMILE[r] >> (7 - c)) & 1) matrix.drawPixel(c, r, matrix.Color(0x82, 0xa0, 0x7f));
}

void drawNumber(int n, uint16_t color) {
  n = constrain(n, 1, 99);
  if (n < 10) drawSmallChar(2, 1, '0' + n, color);
  else { drawSmallChar(0, 1, '0' + n / 10, color); drawSmallChar(4, 1, '0' + n % 10, color); }
}

// Soft sensor and countdown, both fitted in analysis/cooling.py to cooling runs with a probe in the water.
// The wall reads up to 20 C below the drink and lags behind it; how fast the wall is still changing
// tells the model how far behind it is. The volume, from the weight, sets how fast the drink cools.

// How fast the wall reading changes, in C per minute: least squares over the stored readings.
float irSlope() {
  float sx = 0, sy = 0, sxx = 0, sxy = 0;
  for (int i = 0; i < histLen; i++) {
    float x = i * HIST_EVERY_MS / 60000.0f, y = hist[(histPos - histLen + i + HIST_N) % HIST_N];
    sx += x; sy += y; sxx += x * x; sxy += x * y;
  }
  return (histLen * sxy - sx * sy) / (histLen * sxx - sx * sx);
}

// Drink in the cup, in units of 100 ml; 300 ml until the empty cup has been saved with the e command.
float volume100() {
  if (cupGrams <= 0 || isnan(weightNow)) return 3;
  return constrain((weightNow - cupGrams) / 100.0f, 0.0f, 6.0f);
}

// Estimated drink temperature in C; NAN until there are 30 s of readings.
float estimateWaterC() {
  if (histLen < 3 || isnan(irObject) || isnan(irAmbient)) return NAN;
  float slope = constrain(irSlope(), -1.5f, 3.5f);   // the range the model was trained on
  return 1.7724f * slope + 1.5034f * irObject - 0.5850f * irAmbient - 0.3819f * volume100() + 0.0872f;
}

// Minutes until the drink cools to drinkC, by Newton's law with the cooling constant learned
// for the hot part of a run; -1 = no estimate.
float minutesToDrink(float water) {
  float k = 0.0476f - 0.000045f * volume100() * 100;   // per minute
  float target = drinkC - irAmbient;
  if (histLen < HIST_N || isnan(water) || target <= 0 || water <= drinkC) return -1;
  return logf((water - irAmbient) / target) / k;
}

void trackCooling(bool cupOn) {
  if (!cupOn || isnan(irObject)) { histLen = 0; wasHot = false; waterEst = NAN; lastHist = millis(); return; }
  if (millis() - lastHist >= HIST_EVERY_MS) {   // first reading 10 s after the cup goes on, once the wall reading has settled
    lastHist = millis();
    hist[histPos] = irObject;
    histPos = (histPos + 1) % HIST_N;
    if (histLen < HIST_N) histLen++;
  }
  waterEst = estimateWaterC();
  if (histLen < HIST_N) return;                 // hot and ready are decided on a full 2 minutes of readings
  if (waterEst > drinkC + 1) wasHot = true;     // 1 C margin so noise near the line can't retrigger
  else if (wasHot && waterEst <= drinkC) {
    wasHot = false;
    smileUntil = millis() + 15000;
    publishEvent("ready", weightNow, weightNow);   // the phone app speaks on this
  }
}

// A new smiley (drink just ready, or the s command) starts with the whole matrix flashing white until the glass is lifted, so it is noticed across a room.
// With no glass on (the s test) it flashes for as long as the smiley lasts. A drink nobody collects stops flashing after 10 minutes.
// Three flashes a second and no faster: quicker flashing can trigger seizures in people with photosensitive epilepsy.
const unsigned long FLASH_HALF_MS = 166, FLASH_MAX_MS = 600000;
void flashLoop() {
  static unsigned long seenSmile = 0, started = 0;
  static bool withGlass = false;
  static int shown = -1;
  bool glassOn = hxFactor != 0 && !isnan(weightNow) && weightNow > LIFTED_BELOW_G;
  if (smileUntil != seenSmile) { seenSmile = smileUntil; flashing = true; withGlass = glassOn; started = millis(); }
  if (flashing && withGlass && !glassOn) { flashing = false; smileUntil = seenSmile = millis(); }   // picked up: the smiley has done its job
  if (flashing && !withGlass && (long)(smileUntil - millis()) <= 0) flashing = false;
  if (flashing && millis() - started > FLASH_MAX_MS) flashing = false;
  if (!flashing || (long)(musicUntil - millis()) > 0) { shown = -1; return; }
  int on = (millis() / FLASH_HALF_MS) % 2;
  if (on == shown) return;                          // redraw only when it changes
  shown = on;
  // All 64 LEDs in white. White drives every colour of every LED, so above brightness 40 it is dimmed to keep
  // the matrix within what a USB port can supply (64 LEDs x 60 mA x 40/255 is about 0.6 A).
  int level = brightness > 40 ? 255 * 40 / brightness : 255;
  matrix.fillScreen(on ? matrix.Color(level, level, level) : 0);
  matrix.show();
}

// Priority: smiley when the drink just became drinkable, countdown while it is hot,
// the drink temperature while a cup is on, otherwise the intake ring.
void drawIdle() {
  // Before the scale is calibrated there is no way to tell, so assume a cup is on and show the temperature.
  bool cupOn = hxFactor == 0 || (!isnan(weightNow) && weightNow > LIFTED_BELOW_G);
  trackCooling(cupOn);
  if ((long)(musicUntil - millis()) > 0) return;   // music bars own the matrix while they stream
  if (flashing) return;                            // and flashLoop while the smiley flashes
  matrix.fillScreen(0);
  float mins = wasHot ? minutesToDrink(waterEst) : -1;
  etaMin = mins >= 0 ? mins : NAN;
  float shown = isnan(waterEst) ? irObject : waterEst;   // the wall reading for the first 30 s
  if ((long)(smileUntil - millis()) > 0) {
    drawSmile();
  } else if (mins >= 0) {
    drawNumber((int)ceilf(mins), tempColor(shown));
    if (millis() / 1000 % 2) matrix.drawFastHLine(2, 7, 4, tempColor(shown));  // blinking bar = minutes, not degrees
  } else if (cupOn && !isnan(shown)) {
    drawNumber((int)lroundf(shown), tempColor(shown));
  } else {
    int lit = constrain((int)(intakeMl / DAILY_GOAL_ML * RING_N + 0.5f), 0, RING_N);
    for (int i = 0; i < lit; i++) matrix.drawPixel(RING[i][0], RING[i][1], matrix.Color(60, 120, 255));
  }
  matrix.show();
}

// ---------- storage ----------
void loadPrefs() {
  prefs.begin("coaster", true);
  hxOffset  = prefs.getLong("offset", 0);
  hxFactor  = prefs.getFloat("factor", 0);
  cupGrams  = prefs.getFloat("cup", 0);
  intakeMl  = prefs.getFloat("intake", 0);
  intakeDay = prefs.getLong("day", 0);
  drinkC    = prefs.getFloat("drink", 60);
  brightness = prefs.getUChar("bright", 20);
  prefs.end();
}

void savePrefs() {
  prefs.begin("coaster", false);
  prefs.putLong("offset", hxOffset);
  prefs.putFloat("factor", hxFactor);
  prefs.putFloat("cup", cupGrams);
  prefs.putFloat("intake", intakeMl);
  prefs.putLong("day", intakeDay);
  prefs.putFloat("drink", drinkC);
  prefs.putUChar("bright", brightness);
  prefs.end();
}

long londonDay() {
  struct tm t;
  if (!getLocalTime(&t, 0) || t.tm_year < 120) return 0;  // NTP not synced yet
  return (t.tm_year + 1900) * 10000L + (t.tm_mon + 1) * 100 + t.tm_mday;
}

void rollDay() {
  long d = londonDay();
  if (d && d != intakeDay) {
    intakeDay = d;
    intakeMl = 0;
    savePrefs();
  }
}

// ---------- network ----------
void connectWiFi() {
  WiFi.mode(WIFI_STA);
  WiFi.begin(WIFI_SSID, WIFI_PASS);
  Serial.print("Connecting to WiFi");
  for (int i = 0; i < 40 && WiFi.status() != WL_CONNECTED; i++) {
    delay(500);
    Serial.print(".");
  }
  if (WiFi.status() == WL_CONNECTED)
    Serial.printf("\nWiFi OK, ESP32 IP: %s\n", WiFi.localIP().toString().c_str());
  else
    Serial.println("\nWiFi not found, will keep trying in the background");
}

// At most one attempt every 5 s, so the scale and the matrix keep working while the laptop is off.
void keepMqtt() {
  if (mqtt.connected() || millis() - lastMqttTry < 5000) return;
  lastMqttTry = millis();
  if (WiFi.status() != WL_CONNECTED) { WiFi.reconnect(); return; }
  bool ok = mqtt.connect(DEVICE_ID);
  if (ok) mqtt.subscribe(TOPIC_CMD);
  Serial.printf("MQTT %s ... %s\n", MQTT_HOST, ok ? "OK" : "failed");
}

void onMqttCommand(char* topic, byte* payload, unsigned int len) {
  String line;
  for (unsigned int i = 0; i < len && i < 32; i++) line += (char)payload[i];
  if (!line.startsWith("m")) Serial.printf("cmd from app: %s\n", line.c_str());   // music bars arrive ~15 times a second
  handleCommand(line);
}

// ---------- weight and events ----------
float gramsFromRaw(long raw) { return (raw - hxOffset) / hxFactor; }

void readScale() {
  if (!scale.is_ready()) return;
  long raw = scale.read();
  if (hxFactor == 0) return;
  buf[bufPos] = gramsFromRaw(raw);
  bufPos = (bufPos + 1) % N;
  if (bufLen < N) bufLen++;

  float lo = buf[0], hi = buf[0], sum = 0;
  for (int i = 0; i < bufLen; i++) {
    lo = min(lo, buf[i]);
    hi = max(hi, buf[i]);
    sum += buf[i];
  }
  weightNow = sum / bufLen;
  if (bufLen < N) return;

  if (weightNow < LIFTED_BELOW_G) wasLifted = true;
  if (hi - lo <= STABLE_SPREAD_G && weightNow >= LIFTED_BELOW_G) onSettled(weightNow);
}

void publishEvent(const char* type, float before, float after) {
  time_t now;
  time(&now);
  char msg[200];
  snprintf(msg, sizeof(msg),
           "{\"device\":\"%s\",\"ts\":%ld,\"type\":\"%s\",\"ml\":%.0f,\"before_g\":%.1f,"
           "\"after_g\":%.1f,\"lifted\":%s,\"intake_ml\":%.0f}",
           DEVICE_ID, (long)now, type, fabsf(before - after), before, after,
           wasLifted ? "true" : "false", intakeMl);
  bool ok = mqtt.publish(TOPIC_EVENT, msg);
  Serial.printf("event %s %s\n", ok ? "sent" : "NOT SENT", msg);
}

// Called whenever the cup sits still on the plate. Comparing with the previous
// still weight catches sips, refills and pours whether or not the cup was lifted.
void onSettled(float w) {
  if (isnan(settledWeight)) { settledWeight = w; wasLifted = false; return; }
  float diff = settledWeight - w;
  if (fabsf(diff) < STEP_G) {
    settledWeight = w;   // follows slow drift (evaporation) without firing events
    wasLifted = false;
    return;
  }

  float before = settledWeight;
  settledWeight = w;
  if (diff > 0) {
    // Poured away counts as drunk too; the app can undo it.
    bool emptied = cupGrams > 0 && w < cupGrams + STEP_G;
    rollDay();
    intakeMl += diff;
    savePrefs();
    publishEvent(emptied ? "emptied" : "drink", before, w);
    char s[12];
    snprintf(s, sizeof(s), "+%.0f", diff);
    scrollText(s, matrix.Color(60, 120, 255));
  } else {
    publishEvent("refill", before, w);
  }
  wasLifted = false;
}

// ---------- commands (serial or MQTT) ----------
void handleSerial() {
  if (Serial.available()) handleCommand(Serial.readStringUntil('\n'));
}

void handleCommand(String line) {
  line.trim();
  if (line.isEmpty()) return;
  char cmd = line[0];

  if (cmd == 't') {
    hxOffset = scale.read_average(20);
    savePrefs();
    bufLen = 0;
    settledWeight = NAN;
    Serial.printf("Tared, offset = %ld\n", hxOffset);
  } else if (cmd == 'c') {
    float grams = line.substring(1).toFloat();
    if (grams <= 0) { Serial.println("Usage: c 330"); return; }
    hxFactor = (scale.read_average(20) - hxOffset) / grams;
    savePrefs();
    bufLen = 0;
    settledWeight = NAN;
    Serial.printf("Calibrated, factor = %.3f counts/g\n", hxFactor);
  } else if (cmd == 'e') {
    if (isnan(weightNow)) { Serial.println("Calibrate first (t, then c)"); return; }
    cupGrams = weightNow;
    savePrefs();
    Serial.printf("Empty cup = %.1f g\n", cupGrams);
  } else if (cmd == 'r') {
    intakeMl = 0;
    savePrefs();
    Serial.println("Intake reset");
  } else if (cmd == 'p') {
    Serial.printf("offset %ld  factor %.3f  cup %.1f g  weight %.1f g  intake %.0f ml (day %ld)\n",
                  hxOffset, hxFactor, cupGrams, weightNow, intakeMl, intakeDay);
    Serial.printf("IR object %.2f  IR ambient %.2f  estimate %.1f  probe %.2f  MQTT %s\n",
                  irObject, irAmbient, waterEst, probeC, mqtt.connected() ? "up" : "down");
    Serial.printf("IP %s  (DDP pixels on UDP port %d)\n", WiFi.localIP().toString().c_str(), DDP_PORT);
  } else if (cmd == 's') {
    smileUntil = millis() + 5000;
  } else if (cmd == 'm') {
    if (line.length() < 10) return;
    musicUntil = millis() + 1500;
    for (int c = 0; c < 8; c++) musBars[c] = constrain(line[2 + c] - '0', 0, 8);
    musLevelTarget = line.length() > 13 ? constrain(line[13] - '0', 0, 9) / 9.0f : 0.5f;
    if (line.length() > 11 && line[11] == '1') {
      musBeatAt = millis();
      musHue += 11000;                                                                       // a beat also jumps the colour
      if (millis() - musSceneAt > (musLevel > 0.75f ? 2500UL : 8000UL)) nextScene();   // the climax changes scene much more often
    }
  } else if (cmd == 'd') {
    float c = line.substring(1).toFloat();
    if (c < 30 || c > 80) { Serial.println("Usage: d 55 (30-80 C)"); return; }
    drinkC = c;
    savePrefs();
    Serial.printf("Drinkable at %.1f C\n", drinkC);
  } else if (cmd == 'b') {
    int b = line.substring(1).toInt();
    if (b < 1 || b > 80) { Serial.println("Usage: b 30 (1-80)"); return; }
    brightness = b;
    matrix.setBrightness(brightness);
    savePrefs();
    Serial.printf("Brightness %d\n", brightness);
  } else {
    Serial.println("Commands: t | c <grams> | e | r | p | s | d <C> | b <1-80>");
  }
}

// ---------- once per second ----------
void readTemps() {
  if (hasMlx) {
    irObject = mlx.readObjectTempC();
    irAmbient = mlx.readAmbientTempC();
  }
  if (hasProbe) {
    float c = probe.getTempCByIndex(0);   // result of last second's request
    probeC = (c == DEVICE_DISCONNECTED_C) ? NAN : c;
    probe.requestTemperatures();
  }
}

// JSON has no NaN, so missing values become null.
void addField(char* out, size_t n, const char* key, float v, int decimals) {
  size_t len = strlen(out);
  if (isnan(v)) snprintf(out + len, n - len, ",\"%s\":null", key);
  else snprintf(out + len, n - len, ",\"%s\":%.*f", key, decimals, v);
}

void publishReading() {
  time_t now;
  time(&now);
  char msg[256];
  snprintf(msg, sizeof(msg), "{\"device\":\"%s\",\"ts\":%ld", DEVICE_ID, (long)now);
  addField(msg, sizeof(msg), "weight_g", weightNow, 1);
  addField(msg, sizeof(msg), "ir_object_c", irObject, 2);
  addField(msg, sizeof(msg), "ir_ambient_c", irAmbient, 2);
  if (hasProbe) addField(msg, sizeof(msg), "water_c", probeC, 2);
  addField(msg, sizeof(msg), "water_est_c", waterEst, 1);
  addField(msg, sizeof(msg), "intake_ml", intakeMl, 0);
  addField(msg, sizeof(msg), "eta_min", etaMin, 1);
  addField(msg, sizeof(msg), "drink_c", drinkC, 1);
  strncat(msg, "}", sizeof(msg) - strlen(msg) - 1);
  if (mqtt.connected()) mqtt.publish(TOPIC_SENSOR, msg);
  Serial.println(msg);
}

void setup() {
  Serial.begin(115200);
  delay(1000);
  loadPrefs();

  matrix.begin();
  matrix.setBrightness(brightness);
  matrix.fillScreen(0);
  matrix.show();

  scale.begin(PIN_HX_DT, PIN_HX_SCK);
  Wire.begin(PIN_SDA, PIN_SCL);
  hasMlx = mlx.begin();
  probe.begin();
  probe.setWaitForConversion(false);
  hasProbe = probe.getDeviceCount() > 0;
  if (hasProbe) probe.requestTemperatures();
  Serial.printf("MLX90614 %s, DS18B20 %s\n", hasMlx ? "found" : "MISSING", hasProbe ? "found" : "not connected");
  if (hxFactor == 0) Serial.println("Scale not calibrated: empty the coaster, send t, then put a known weight on and send c <grams>");

  connectWiFi();
  configTzTime(TZ_LONDON, "pool.ntp.org", "time.google.com");  // time() stays UTC; dates use London
  mqtt.setServer(MQTT_HOST, MQTT_PORT);
  mqtt.setCallback(onMqttCommand);
  mqtt.setBufferSize(512);
}

void loop() {
  keepMqtt();
  mqtt.loop();
  handleSerial();
  readScale();
  musicLoop();
  flashLoop();

  if (millis() - lastSend >= SEND_MS) {
    lastSend = millis();
    rollDay();
    readTemps();
    publishReading();
    drawIdle();
  }
}
