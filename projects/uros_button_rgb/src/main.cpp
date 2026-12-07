// micro-ROS button + RGB LED demo for the DEV board (WeAct ESP32-S3-DevKitC-1).
//
// Topics (namespace = board id, "dev"):
//   /dev/button        std_msgs/Bool             KEY state, on change + every 1 s
//   /dev/button/event  std_msgs/String           press | release | click | double_click | long_press
//   /dev/led/rgb       std_msgs/UInt8MultiArray  SUBSCRIBE  [r, g, b] or [r, g, b, brightness]
//   /dev/led/state     std_msgs/UInt8MultiArray  colour actually shown, on change + on connect
//   /dev/status        std_msgs/String           JSON health/info, every 1 s
//
// Debug console (the USB-C port the agent is NOT on, 115200): type `help`.
// `domain <id>` sets the ROS_DOMAIN_ID and stores it in flash.
//
// The agent may come and go: the firmware keeps searching, reconnects on its
// own and restores the last colour.
#include <Arduino.h>
#include <Preferences.h>
#include <micro_ros_platformio.h>
#include <rcl/rcl.h>
#include <rclc/executor.h>
#include <rclc/rclc.h>
#include <rmw_microros/rmw_microros.h>
#include <std_msgs/msg/bool.h>
#include <std_msgs/msg/string.h>
#include <std_msgs/msg/u_int8_multi_array.h>

#include "button.h"
#include "config.h"
#include "rgb_led.h"
#include "transport.h"

#ifndef FW_NAME            // set by tools/pio_publish.py on publish builds
#define FW_NAME FW_PROJECT
#endif

using transport::logf;

static Button button;
static RgbLed led;

// ---- micro-ROS entities ------------------------------------------------------
static rcl_allocator_t allocator;
static rclc_support_t support;
static rcl_init_options_t init_options;
static rcl_node_t node;
static rcl_publisher_t pub_button, pub_event, pub_led_state, pub_status;
static rcl_subscription_t sub_rgb;
static rcl_timer_t heartbeat_timer;
static rclc_executor_t executor;
static bool support_ok = false;

// ---- message storage (micro-ROS never mallocs for us) --------------------------
static std_msgs__msg__Bool msg_button;
static std_msgs__msg__String msg_event;
static char event_buf[24];
static std_msgs__msg__String msg_status;
static char status_buf[384];
static std_msgs__msg__UInt8MultiArray msg_led_state;
static uint8_t led_state_buf[3];

static std_msgs__msg__UInt8MultiArray msg_rgb;   // incoming
static uint8_t rgb_buf[16];
static std_msgs__msg__MultiArrayDimension rgb_dims[2];
static char rgb_dim_labels[2][16];

// ---- stats -----------------------------------------------------------------------
static uint32_t connections = 0, rgb_rx = 0, rgb_bad = 0, pub_errors = 0;
static uint32_t connected_since = 0;
static uint8_t domain_id = ROS_DOMAIN_ID;   // overridable at runtime, kept in NVS
static Preferences prefs;

enum class State : uint8_t { Searching, Connected };
static State state = State::Searching;

#define RCCHECK(fn)                                                         \
  do {                                                                      \
    rcl_ret_t rc_ = (fn);                                                   \
    if (rc_ != RCL_RET_OK) {                                                \
      logf("micro-ROS: %s failed (rc=%d) line %d", #fn, (int)rc_, __LINE__); \
      return false;                                                         \
    }                                                                       \
  } while (0)

#define IGNORE(fn) do { rcl_ret_t r_ = (fn); (void)r_; } while (0)

static void publish(rcl_publisher_t* pub, const void* msg) {
  if (state != State::Connected) return;
  if (rcl_publish(pub, msg, NULL) != RCL_RET_OK) pub_errors++;
}

static void setString(std_msgs__msg__String& m, char* buf, size_t cap, const char* s) {
  size_t n = strnlen(s, cap - 1);
  memcpy(buf, s, n);
  buf[n] = 0;
  m.data.data = buf;
  m.data.size = n;
  m.data.capacity = cap;
}

static void publishButton() {
  msg_button.data = button.pressed();
  publish(&pub_button, &msg_button);
}

static void publishLedState() {
  led_state_buf[0] = led.r();
  led_state_buf[1] = led.g();
  led_state_buf[2] = led.b();
  msg_led_state.data.size = 3;
  publish(&pub_led_state, &msg_led_state);
}

static void publishStatus() {
  snprintf(status_buf, sizeof(status_buf),
           "{\"fw\":\"%s\",\"version\":\"%s\",\"board\":\"%s\",\"port\":\"%s\","
           "\"domain_id\":%u,\"uptime_s\":%lu,\"connected_s\":%lu,\"connections\":%lu,"
           "\"button\":%s,\"presses\":%lu,\"button_polarity\":\"%s\","
           "\"rgb\":[%u,%u,%u],\"rgb_rx\":%lu,\"rgb_rejected\":%lu,"
           "\"publish_errors\":%lu,\"free_heap\":%lu}",
           FW_NAME, FW_VERSION, FW_BOARD, transport::portName(transport::activePort()), domain_id,
           (unsigned long)(millis() / 1000), (unsigned long)((millis() - connected_since) / 1000),
           (unsigned long)connections, button.pressed() ? "true" : "false",
           (unsigned long)button.pressCount(), button.polarity(), led.r(), led.g(), led.b(),
           (unsigned long)rgb_rx, (unsigned long)rgb_bad, (unsigned long)pub_errors,
           (unsigned long)ESP.getFreeHeap());
  msg_status.data.data = status_buf;
  msg_status.data.size = strlen(status_buf);
  msg_status.data.capacity = sizeof(status_buf);
  publish(&pub_status, &msg_status);
}

// ---- callbacks ---------------------------------------------------------------------
static void onRgb(const void* msgin) {
  const auto* m = (const std_msgs__msg__UInt8MultiArray*)msgin;
  size_t n = m->data.size;
  if (n != 3 && n != 4) {
    rgb_bad++;
    logf("led/rgb: expected [r,g,b] or [r,g,b,brightness], got %u values - ignored", (unsigned)n);
    return;
  }
  uint16_t br = (n == 4) ? m->data.data[3] : 255;
  uint8_t r = (uint8_t)((m->data.data[0] * br + 127) / 255);
  uint8_t g = (uint8_t)((m->data.data[1] * br + 127) / 255);
  uint8_t b = (uint8_t)((m->data.data[2] * br + 127) / 255);
  rgb_rx++;
  led.setUser(r, g, b);
  logf("led/rgb -> [%u, %u, %u]", r, g, b);
  publishLedState();
}

static void onHeartbeat(rcl_timer_t*, int64_t) {
  publishButton();
  publishStatus();
}

// ---- entity lifecycle ------------------------------------------------------------
static bool createEntities() {
  allocator = rcl_get_default_allocator();
  init_options = rcl_get_zero_initialized_init_options();
  RCCHECK(rcl_init_options_init(&init_options, allocator));
  RCCHECK(rcl_init_options_set_domain_id(&init_options, domain_id));
  RCCHECK(rclc_support_init_with_options(&support, 0, NULL, &init_options, &allocator));
  support_ok = true;

  RCCHECK(rclc_node_init_default(&node, NODE_NAME, FW_BOARD, &support));

  RCCHECK(rclc_publisher_init_default(&pub_button, &node,
          ROSIDL_GET_MSG_TYPE_SUPPORT(std_msgs, msg, Bool), "button"));
  RCCHECK(rclc_publisher_init_default(&pub_event, &node,
          ROSIDL_GET_MSG_TYPE_SUPPORT(std_msgs, msg, String), "button/event"));
  RCCHECK(rclc_publisher_init_default(&pub_led_state, &node,
          ROSIDL_GET_MSG_TYPE_SUPPORT(std_msgs, msg, UInt8MultiArray), "led/state"));
  RCCHECK(rclc_publisher_init_best_effort(&pub_status, &node,
          ROSIDL_GET_MSG_TYPE_SUPPORT(std_msgs, msg, String), "status"));
  RCCHECK(rclc_subscription_init_default(&sub_rgb, &node,
          ROSIDL_GET_MSG_TYPE_SUPPORT(std_msgs, msg, UInt8MultiArray), "led/rgb"));
  RCCHECK(rclc_timer_init_default(&heartbeat_timer, &support,
          RCL_MS_TO_NS(HEARTBEAT_PERIOD_MS), onHeartbeat));

  executor = rclc_executor_get_zero_initialized_executor();
  RCCHECK(rclc_executor_init(&executor, &support.context, 2, &allocator));
  RCCHECK(rclc_executor_add_subscription(&executor, &sub_rgb, &msg_rgb, &onRgb, ON_NEW_DATA));
  RCCHECK(rclc_executor_add_timer(&executor, &heartbeat_timer));
  return true;
}

static void destroyEntities() {
  if (support_ok) {
    // The agent is probably gone: don't wait for it to acknowledge each delete.
    rmw_context_t* ctx = rcl_context_get_rmw_context(&support.context);
    IGNORE(rmw_uros_set_context_entity_destroy_session_timeout(ctx, 0));
  }
  IGNORE(rclc_executor_fini(&executor));
  IGNORE(rcl_timer_fini(&heartbeat_timer));
  IGNORE(rcl_subscription_fini(&sub_rgb, &node));
  IGNORE(rcl_publisher_fini(&pub_status, &node));
  IGNORE(rcl_publisher_fini(&pub_led_state, &node));
  IGNORE(rcl_publisher_fini(&pub_event, &node));
  IGNORE(rcl_publisher_fini(&pub_button, &node));
  IGNORE(rcl_node_fini(&node));
  if (support_ok) IGNORE(rclc_support_fini(&support));
  IGNORE(rcl_init_options_fini(&init_options));
  support_ok = false;

  // zero everything so a half-created set can be rebuilt cleanly
  node = rcl_get_zero_initialized_node();
  pub_button = pub_event = pub_led_state = pub_status = rcl_get_zero_initialized_publisher();
  sub_rgb = rcl_get_zero_initialized_subscription();
  heartbeat_timer = rcl_get_zero_initialized_timer();
}

static void initMessages() {
  msg_rgb.data.data = rgb_buf;
  msg_rgb.data.capacity = sizeof(rgb_buf);
  msg_rgb.data.size = 0;
  msg_rgb.layout.dim.data = rgb_dims;
  msg_rgb.layout.dim.capacity = 2;
  msg_rgb.layout.dim.size = 0;
  for (int i = 0; i < 2; i++) {
    rgb_dims[i].label.data = rgb_dim_labels[i];
    rgb_dims[i].label.capacity = sizeof(rgb_dim_labels[i]);
    rgb_dims[i].label.size = 0;
  }

  msg_led_state.data.data = led_state_buf;
  msg_led_state.data.capacity = sizeof(led_state_buf);
  msg_led_state.data.size = 3;
  msg_led_state.layout.dim.data = NULL;
  msg_led_state.layout.dim.capacity = 0;
  msg_led_state.layout.dim.size = 0;
  msg_led_state.layout.data_offset = 0;
}

// ---- debug console ----------------------------------------------------------------
static bool reconnect_requested = false;

static void printInfo() {
  logf("%s %s board=%s domain_id=%u port=%s state=%s uptime=%lus connections=%lu",
       FW_NAME, FW_VERSION, FW_BOARD, domain_id, transport::portName(transport::activePort()),
       state == State::Connected ? "connected" : "searching", (unsigned long)(millis() / 1000),
       (unsigned long)connections);
  logf("KEY GPIO%d %s (%s), presses=%lu | RGB GPIO%d [%u,%u,%u] rx=%lu rejected=%lu | heap=%lu",
       BUTTON_PIN, button.pressed() ? "pressed" : "released", button.polarity(),
       (unsigned long)button.pressCount(), RGB_PIN, led.r(), led.g(), led.b(),
       (unsigned long)rgb_rx, (unsigned long)rgb_bad, (unsigned long)ESP.getFreeHeap());
}

static void handleConsole() {
  char line[48];
  if (!transport::readLine(line, sizeof(line))) return;
  if (!strcmp(line, "help")) {
    logf("commands: info | domain | domain <0-232> | domain default | reboot");
  } else if (!strcmp(line, "info")) {
    printInfo();
  } else if (!strcmp(line, "domain")) {
    logf("ROS_DOMAIN_ID = %u (build default %d)", domain_id, ROS_DOMAIN_ID);
  } else if (!strncmp(line, "domain ", 7)) {
    const char* arg = line + 7;
    long v = !strcmp(arg, "default") ? ROS_DOMAIN_ID : strtol(arg, nullptr, 10);
    bool numeric = !strcmp(arg, "default") || (*arg >= '0' && *arg <= '9');
    if (!numeric || v < 0 || v > 232) {
      logf("domain must be 0..232");
      return;
    }
    domain_id = (uint8_t)v;
    prefs.putUChar("domain", domain_id);
    logf("ROS_DOMAIN_ID set to %u and saved; reconnecting", domain_id);
    reconnect_requested = true;
  } else if (!strcmp(line, "reboot")) {
    logf("rebooting");
    delay(50);
    ESP.restart();
  } else {
    logf("unknown command '%s', try: help", line);
  }
}

// ---- Arduino ---------------------------------------------------------------------
void setup() {
  led.begin(RGB_PIN);
  button.begin(BUTTON_PIN);
  transport::begin();
  initMessages();
  prefs.begin("uros", false);
  domain_id = prefs.getUChar("domain", ROS_DOMAIN_ID);
  logf("%s %s on board '%s' - KEY=GPIO%d (%s), RGB=GPIO%d", FW_NAME, FW_VERSION, FW_BOARD,
       BUTTON_PIN, button.polarity(), RGB_PIN);
  logf("ROS_DOMAIN_ID=%u. Waiting for micro_ros_agent on either USB-C port (UART port at %d baud).",
       domain_id, SERIAL_BAUD);
  logf("type 'help' here for commands");
}

void loop() {
  uint32_t now = millis();
  button.update(now);
  led.update(now);
  handleConsole();

  static uint32_t last_try = 0, last_check = 0, last_wait_log = 0;
  static uint8_t missed = 0;

  switch (state) {
    case State::Searching: {
      while (button.next() != Button::None) {}  // nobody to tell; state is sent on connect
      if (now - last_try < AGENT_SEARCH_PERIOD_MS) break;
      last_try = now;
      if (!transport::findAgent()) {
        if (now - last_wait_log > 5000) {
          last_wait_log = now;
          logf("still waiting for micro_ros_agent (domain %u, uptime %lus) - type 'help'",
               domain_id, (unsigned long)(now / 1000));
        }
        break;
      }
      if (!createEntities()) {
        logf("agent answered but entity creation failed, retrying");
        destroyEntities();
        break;
      }
      state = State::Connected;
      connections++;
      connected_since = now;
      missed = 0;
      last_check = now;
      logf("connected to agent on %s port, ROS_DOMAIN_ID=%u (connection #%lu)",
           transport::portName(transport::activePort()), domain_id, (unsigned long)connections);
      led.setMode(RgbLed::Mode::User);
      led.flash(0, 40, 0, 120, 2);  // two green blinks, then the last ROS colour
      publishButton();
      publishLedState();
      publishStatus();
      break;
    }

    case State::Connected: {
      Button::Event e;
      while ((e = button.next()) != Button::None) {
        if (e == Button::Press || e == Button::Release) publishButton();
        setString(msg_event, event_buf, sizeof(event_buf), Button::name(e));
        publish(&pub_event, &msg_event);
        logf("button: %s", Button::name(e));
      }

      rclc_executor_spin_some(&executor, RCL_MS_TO_NS(2));

      if (reconnect_requested) {  // e.g. domain changed: rebuild entities in the new domain
        reconnect_requested = false;
        destroyEntities();
        state = State::Searching;
        led.setMode(RgbLed::Mode::Searching);
        transport::release();
        last_try = 0;
        break;
      }

      if (now - last_check >= AGENT_CHECK_PERIOD_MS) {
        last_check = now;
        if (rmw_uros_ping_agent(AGENT_PING_TIMEOUT_MS, 1) == RMW_RET_OK) {
          missed = 0;
        } else if (++missed >= AGENT_MAX_MISSED_PINGS) {
          logf("agent lost after %lus, cleaning up and searching again",
               (unsigned long)((now - connected_since) / 1000));
          destroyEntities();
          state = State::Searching;
          led.setMode(RgbLed::Mode::Searching);
          led.flash(40, 0, 0, 150, 2);  // two red blinks
          transport::release();
        }
      }
      break;
    }
  }
}
