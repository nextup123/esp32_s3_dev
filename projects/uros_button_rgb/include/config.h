// Tunables for the micro-ROS button + RGB LED demo.
// Anything here can also be overridden with -D flags in platformio.ini.
#pragma once

#ifndef FW_PROJECT
#define FW_PROJECT "uros_button_rgb"
#endif
#ifndef FW_VERSION
#define FW_VERSION "0.0.0-dev"
#endif
#ifndef FW_BOARD
#define FW_BOARD "dev"           // also used as the ROS namespace: /dev/...
#endif

// ---- pins (WeAct ESP32-S3-DevKitC-1) --------------------------------------
#ifndef BUTTON_PIN
#define BUTTON_PIN 45            // "KEY" button. NOTE: GPIO45 is a strapping pin (VDD_SPI).
#endif
#ifndef RGB_PIN
#define RGB_PIN 48               // on-board WS2812 "RGB LED"
#endif
// Leave BUTTON_ACTIVE_LOW undefined to auto-detect polarity at boot.
// Define it as 1 (button to GND) or 0 (button to 3V3) to force it.
// #define BUTTON_ACTIVE_LOW 1

// ---- ROS -------------------------------------------------------------------
#ifndef ROS_DOMAIN_ID
#define ROS_DOMAIN_ID 12         // must match ROS_DOMAIN_ID on the PC (runtime: console "domain <id>")
#endif
#define NODE_NAME "s3dev"

// ---- transport -------------------------------------------------------------
#ifndef SERIAL_BAUD
#define SERIAL_BAUD 115200       // UART port only; the native USB port ignores baud
#endif
#define AGENT_SEARCH_PERIOD_MS 500   // how often to probe for the agent
#define AGENT_PING_TIMEOUT_MS 100
#define AGENT_CHECK_PERIOD_MS 1000   // liveness ping while connected
#define AGENT_MAX_MISSED_PINGS 3     // declare the agent lost after this many

// ---- button ----------------------------------------------------------------
#define BUTTON_DEBOUNCE_MS 25
#define BUTTON_LONG_PRESS_MS 800
#define BUTTON_DOUBLE_CLICK_GAP_MS 300

// ---- misc ------------------------------------------------------------------
#define HEARTBEAT_PERIOD_MS 1000     // re-publish button state + status
#define STATUS_LED_MAX 24            // brightness of the "searching" animation
