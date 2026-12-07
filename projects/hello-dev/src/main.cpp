// hello-dev: pipeline test firmware for DEV (WeAct ESP32-S3-DevKitC-1).
// - Cycles the onboard WS2812 RGB LED (GPIO48 by default, change with -DLED_PIN=xx)
// - Prints a banner with chip info and a heartbeat every 5 s on BOTH USB ports
//   (native USB CDC = Serial, USB-UART bridge = Serial0)
// - Small command shell: help, info, led <on|off|r g b>, scan, reboot
#include <Arduino.h>
#include <WiFi.h>
#include <esp_chip_info.h>
#include <esp_flash.h>
#include <esp_mac.h>

#ifndef LED_PIN
#define LED_PIN 48
#endif
#ifndef FW_NAME
#define FW_NAME "hello-dev"
#endif
#ifndef FW_VERSION
#define FW_VERSION "0.0.0-local"
#endif

static bool ledAuto = true;
static String lineBuf;

static void out(const String &s) {
  Serial.print(s);
  Serial0.print(s);
}
static void outln(const String &s = "") { out(s + "\r\n"); }

static void setLed(uint8_t r, uint8_t g, uint8_t b) { neopixelWrite(LED_PIN, r, g, b); }

static void printInfo() {
  esp_chip_info_t ci;
  esp_chip_info(&ci);
  uint32_t flashSize = 0;
  esp_flash_get_size(NULL, &flashSize);
  uint8_t mac[6];
  esp_read_mac(mac, ESP_MAC_WIFI_STA);
  char macs[18];
  snprintf(macs, sizeof macs, "%02X:%02X:%02X:%02X:%02X:%02X", mac[0], mac[1], mac[2], mac[3], mac[4], mac[5]);

  outln("==============================================");
  outln(String(" ") + FW_NAME + " v" + FW_VERSION + "  (built " __DATE__ " " __TIME__ ")");
  outln("==============================================");
  outln(String(" Chip      : ") + ESP.getChipModel() + " rev " + ESP.getChipRevision() + ", " + ci.cores + " cores @ " + ESP.getCpuFreqMHz() + " MHz");
  outln(String(" Flash     : ") + (flashSize / (1024 * 1024)) + " MB");
  outln(String(" PSRAM     : ") + (psramFound() ? String(ESP.getPsramSize() / 1024) + " KB" : String("none / not enabled")));
  outln(String(" Heap free : ") + ESP.getFreeHeap() + " bytes");
  outln(String(" MAC       : ") + macs);
  outln(String(" SDK       : ") + ESP.getSdkVersion());
  outln(String(" LED pin   : GPIO") + LED_PIN);
  outln(" Type 'help' for commands.");
}

static void handleCommand(String cmd) {
  cmd.trim();
  if (cmd.isEmpty()) return;
  String lc = cmd;
  lc.toLowerCase();
  if (lc == "help") {
    outln("Commands: help | info | led on | led off | led auto | led <r> <g> <b> | scan | reboot");
  } else if (lc == "info") {
    printInfo();
  } else if (lc == "led on") {
    ledAuto = false; setLed(40, 40, 40); outln("LED on");
  } else if (lc == "led off") {
    ledAuto = false; setLed(0, 0, 0); outln("LED off");
  } else if (lc == "led auto") {
    ledAuto = true; outln("LED cycling");
  } else if (lc.startsWith("led ")) {
    int r, g, b;
    if (sscanf(lc.c_str() + 4, "%d %d %d", &r, &g, &b) == 3) {
      ledAuto = false; setLed(constrain(r, 0, 255), constrain(g, 0, 255), constrain(b, 0, 255));
      outln("LED set");
    } else outln("usage: led <r> <g> <b>   (0-255)");
  } else if (lc == "scan") {
    outln("Scanning WiFi...");
    WiFi.mode(WIFI_STA);
    int n = WiFi.scanNetworks();
    for (int i = 0; i < n; i++)
      outln(String("  ") + WiFi.RSSI(i) + " dBm  ch" + WiFi.channel(i) + "  " + WiFi.SSID(i));
    outln(String(n) + " network(s)");
    WiFi.scanDelete();
    WiFi.mode(WIFI_OFF);
  } else if (lc == "reboot") {
    outln("Rebooting...");
    delay(200);
    ESP.restart();
  } else {
    outln("Unknown command: " + cmd + "  (try 'help')");
  }
}

static void pollInput(Stream &s) {
  while (s.available()) {
    char c = s.read();
    if (c == '\r' || c == '\n') {
      if (lineBuf.length()) { handleCommand(lineBuf); lineBuf = ""; }
    } else if (lineBuf.length() < 80) {
      lineBuf += c;
    }
  }
}

void setup() {
  Serial.begin(115200);
  Serial0.begin(115200);
  uint32_t t0 = millis();
  while (!Serial && millis() - t0 < 1500) delay(10);  // give USB CDC a moment, never block
  printInfo();
}

void loop() {
  static uint32_t lastBeat = 0, lastLed = 0;
  static uint8_t phase = 0;
  uint32_t now = millis();

  pollInput(Serial);
  pollInput(Serial0);

  if (ledAuto && now - lastLed >= 400) {
    lastLed = now;
    const uint8_t c[4][3] = {{40, 0, 0}, {0, 40, 0}, {0, 0, 40}, {0, 0, 0}};
    setLed(c[phase][0], c[phase][1], c[phase][2]);
    phase = (phase + 1) % 4;
  }
  if (now - lastBeat >= 5000) {
    lastBeat = now;
    outln(String("[") + FW_NAME + "] uptime " + (now / 1000) + " s, heap " + ESP.getFreeHeap());
  }
  delay(5);
}
