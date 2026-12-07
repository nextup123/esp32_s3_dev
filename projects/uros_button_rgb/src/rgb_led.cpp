#include "rgb_led.h"

#include "config.h"

void RgbLed::begin(uint8_t pin) {
  pin_ = pin;
  write(0, 0, 0);
}

void RgbLed::write(uint8_t r, uint8_t g, uint8_t b) {
  if (r == cr_ && g == cg_ && b == cb_) return;  // RMT write only on change
  neopixelWrite(pin_, r, g, b);                  // core helper, handles WS2812 GRB order
  cr_ = r; cg_ = g; cb_ = b;
}

void RgbLed::setUser(uint8_t r, uint8_t g, uint8_t b) {
  ur_ = r; ug_ = g; ub_ = b;
}

void RgbLed::flash(uint8_t r, uint8_t g, uint8_t b, uint16_t ms, uint8_t times) {
  fr_ = r; fg_ = g; fb_ = b;
  flashMs_ = ms;
  flashSteps_ = times * 2;
  flashT0_ = millis();
}

void RgbLed::update(uint32_t now) {
  if (flashSteps_) {
    uint32_t step = (now - flashT0_) / flashMs_;
    uint8_t total = flashSteps_;
    if (step < total) {
      if (step % 2 == 0) write(fr_, fg_, fb_); else write(0, 0, 0);
      return;
    }
    flashSteps_ = 0;
  }
  if (mode_ == Mode::User) {
    write(ur_, ug_, ub_);
  } else {
    // slow blue "breathing" = waiting for the micro-ROS agent
    uint32_t t = now % 2000;
    uint32_t tri = t < 1000 ? t : 2000 - t;           // 0..1000..0
    uint8_t v = (uint8_t)((tri * tri * STATUS_LED_MAX) / 1000000UL);
    write(0, 0, v);
  }
}
