#include "transport.h"

#include <esp_log.h>
#include <micro_ros_platformio.h>
#include <rmw_microros/rmw_microros.h>
#include <stdarg.h>

#include "config.h"

namespace transport {

static Stream* g_stream = nullptr;   // stream micro-ROS is bound to
static Port g_port = Port::None;

static Stream* streamFor(Port p) {
  switch (p) {
    case Port::Uart: return &Serial;      // UART0 via CH343
    case Port::Usb:  return &USBSerial;   // native USB Serial/JTAG (HWCDC)
    default:         return nullptr;
  }
}

static bool usbHostPresent() { return (bool)USBSerial; }

// ---- micro-ROS custom transport callbacks ---------------------------------
static bool tr_open(struct uxrCustomTransport*) { return g_stream != nullptr; }
static bool tr_close(struct uxrCustomTransport*) { return true; }

static size_t tr_write(struct uxrCustomTransport*, const uint8_t* buf, size_t len, uint8_t* err) {
  if (!g_stream) { *err = 1; return 0; }
  size_t n = g_stream->write(buf, len);
  if (n != len) *err = 1;
  return n;
}

static size_t tr_read(struct uxrCustomTransport*, uint8_t* buf, size_t len, int timeout, uint8_t* err) {
  if (!g_stream) { *err = 1; return 0; }
  uint32_t start = millis();
  // Wait for the first byte (returning early keeps the loop responsive),
  // then drain whatever is already buffered.
  while (g_stream->available() <= 0) {
    if ((int32_t)(millis() - start) >= timeout) return 0;
    delay(1);
  }
  size_t n = 0;
  while (n < len && g_stream->available() > 0) buf[n++] = (uint8_t)g_stream->read();
  return n;
}

// ---- public ----------------------------------------------------------------
void begin() {
  // Nothing from the IDF/Arduino logger may land on a micro-ROS port.
  esp_log_level_set("*", ESP_LOG_NONE);

  Serial.setRxBufferSize(2048);
  Serial.begin(SERIAL_BAUD);
  Serial.setDebugOutput(false);

  USBSerial.setRxBufferSize(2048);
  USBSerial.setTxBufferSize(2048);
  USBSerial.setTxTimeoutMs(20);  // never block forever when no host is reading
  USBSerial.begin();

  // framing = true: HDLC-style framing, what micro_ros_agent "serial" expects.
  rmw_uros_set_custom_transport(true, nullptr, tr_open, tr_close, tr_write, tr_read);
}

static void bind(Port p) {
  g_port = p;
  g_stream = streamFor(p);
}

bool findAgent() {
  static const Port order[] = {Port::Uart, Port::Usb};
  for (Port p : order) {
    if (p == Port::Usb && !usbHostPresent()) continue;  // nothing plugged in there
    bind(p);
    // Throw away stale bytes (boot ROM text, half frames from a previous session).
    while (g_stream->available() > 0) g_stream->read();
    if (rmw_uros_ping_agent(AGENT_PING_TIMEOUT_MS, 1) == RMW_RET_OK) return true;
  }
  bind(Port::None);
  return false;
}

void release() { bind(Port::None); }

Port activePort() { return g_port; }

const char* portName(Port p) {
  switch (p) {
    case Port::Uart: return "uart";
    case Port::Usb:  return "usb";
    default:         return "none";
  }
}

void logf(const char* fmt, ...) {
  char line[192];
  va_list ap;
  va_start(ap, fmt);
  int n = vsnprintf(line, sizeof(line) - 2, fmt, ap);
  va_end(ap);
  if (n < 0) return;
  if (n > (int)sizeof(line) - 3) n = sizeof(line) - 3;
  // '~' (0x7E) is the micro-ROS frame flag; keep it out of log text.
  for (int i = 0; i < n; i++) if (line[i] == '~') line[i] = '-';
  line[n++] = '\r';
  line[n++] = '\n';

  if (g_port != Port::Uart) Serial.write((const uint8_t*)line, n);
  if (g_port != Port::Usb && usbHostPresent()) USBSerial.write((const uint8_t*)line, n);
}

}  // namespace transport
