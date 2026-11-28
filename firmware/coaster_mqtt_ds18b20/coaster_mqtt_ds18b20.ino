// Smart Coaster – step 1 of the data pipeline
// Reads the DS18B20 probe (IO4) once per second and publishes JSON over MQTT.
// Libraries: PubSubClient (Nick O'Leary), OneWire, DallasTemperature

#include <WiFi.h>
#include <PubSubClient.h>
#include <OneWire.h>
#include <DallasTemperature.h>
#include <time.h>

// WiFi name, password and broker IP live in secrets.h (not committed to git).
// Copy secrets.example.h to secrets.h and fill it in.
#include "secrets.h"

const int   MQTT_PORT = 1883;
const char* DEVICE_ID = "coaster-01";
const char* TOPIC     = "coaster/coaster-01/sensors";
const unsigned long INTERVAL_MS = 1000;

OneWire oneWire(4);
DallasTemperature ds(&oneWire);
WiFiClient net;
PubSubClient mqtt(net);
unsigned long lastSend = 0;

void connectWiFi() {
  WiFi.mode(WIFI_STA);
  WiFi.begin(WIFI_SSID, WIFI_PASS);
  Serial.print("Connecting to WiFi");
  while (WiFi.status() != WL_CONNECTED) {
    delay(500);
    Serial.print(".");
  }
  Serial.printf("\nWiFi OK, ESP32 IP: %s\n", WiFi.localIP().toString().c_str());
}

void connectMQTT() {
  while (!mqtt.connected()) {
    Serial.printf("Connecting to MQTT broker %s ... ", MQTT_HOST);
    if (mqtt.connect(DEVICE_ID)) {
      Serial.println("OK");
    } else {
      Serial.printf("failed (rc=%d), retrying in 2 s\n", mqtt.state());
      delay(2000);
    }
  }
}

void setup() {
  Serial.begin(115200);
  delay(1000);
  ds.begin();
  Serial.printf("DS18B20 sensors found: %d\n", ds.getDeviceCount());

  connectWiFi();
  configTime(0, 0, "pool.ntp.org", "time.google.com");  // UTC timestamps
  mqtt.setServer(MQTT_HOST, MQTT_PORT);
  connectMQTT();
}

void loop() {
  if (WiFi.status() != WL_CONNECTED) connectWiFi();
  if (!mqtt.connected()) connectMQTT();
  mqtt.loop();

  if (millis() - lastSend >= INTERVAL_MS) {
    lastSend = millis();

    ds.requestTemperatures();
    float water = ds.getTempCByIndex(0);
    time_t now;
    time(&now);   // 0-ish until NTP has synced; the server also stamps its own time

    char payload[160];
    snprintf(payload, sizeof(payload),
             "{\"device\":\"%s\",\"ts\":%ld,\"water_c\":%.2f}",
             DEVICE_ID, (long)now, water);

    bool ok = mqtt.publish(TOPIC, payload);
    Serial.printf("%s %s\n", ok ? "sent" : "FAILED", payload);
  }
}
