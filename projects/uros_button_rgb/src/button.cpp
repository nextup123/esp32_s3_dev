#include "button.h"

#include "config.h"

void Button::begin(uint8_t pin) {
  pin_ = pin;
#ifdef BUTTON_ACTIVE_LOW
  activeLow_ = BUTTON_ACTIVE_LOW;
  pinMode(pin_, activeLow_ ? INPUT_PULLUP : INPUT_PULLDOWN);
  polarity_ = activeLow_ ? "active-low (forced)" : "active-high (forced)";
#else
  // Auto-detect: if an external resistor holds the line, both internal pulls
  // read the same level and that level is "released". If the line follows the
  // internal pull, nothing external drives it, so the button just shorts to a
  // rail; assume GND (the usual wiring) and use the internal pull-up.
  pinMode(pin_, INPUT_PULLUP);
  delay(3);
  int up = digitalRead(pin_);
  pinMode(pin_, INPUT_PULLDOWN);
  delay(3);
  int down = digitalRead(pin_);
  if (up == down) {
    activeLow_ = (up == HIGH);
    pinMode(pin_, INPUT);
    polarity_ = activeLow_ ? "active-low (external pull-up)" : "active-high (external pull-down)";
  } else {
    activeLow_ = true;
    pinMode(pin_, INPUT_PULLUP);
    polarity_ = "active-low (internal pull-up)";
  }
#endif
  delay(2);
  stable_ = lastRaw_ = readRaw();
  lastEdge_ = millis();
}

void Button::push(Event e) {
  if (qLen_ == sizeof(q_) / sizeof(q_[0])) {  // full: drop the oldest
    qHead_ = (qHead_ + 1) % (sizeof(q_) / sizeof(q_[0]));
    qLen_--;
  }
  q_[(qHead_ + qLen_) % (sizeof(q_) / sizeof(q_[0]))] = e;
  qLen_++;
}

Button::Event Button::next() {
  if (!qLen_) return None;
  Event e = q_[qHead_];
  qHead_ = (qHead_ + 1) % (sizeof(q_) / sizeof(q_[0]));
  qLen_--;
  return e;
}

void Button::update(uint32_t now) {
  bool raw = readRaw();
  if (raw != lastRaw_) {  // still bouncing: restart the quiet-time window
    lastRaw_ = raw;
    lastEdge_ = now;
  }

  if (raw != stable_ && now - lastEdge_ >= BUTTON_DEBOUNCE_MS) {
    stable_ = raw;
    if (stable_) {
      presses_++;
      push(Press);
      pressStart_ = now;
      longFired_ = false;
      taps_ = (clickPending_ && now - lastRelease_ <= BUTTON_DOUBLE_CLICK_GAP_MS) ? 2 : 1;
      clickPending_ = false;
    } else {
      push(Release);
      if (longFired_) {
        // a long press already reported this gesture
      } else if (taps_ == 2) {
        push(DoubleClick);
      } else {
        clickPending_ = true;  // wait to see if a second tap follows
        lastRelease_ = now;
      }
      taps_ = 0;
    }
  }

  if (stable_ && !longFired_ && now - pressStart_ >= BUTTON_LONG_PRESS_MS) {
    longFired_ = true;
    push(LongPress);
  }
  if (clickPending_ && now - lastRelease_ > BUTTON_DOUBLE_CLICK_GAP_MS) {
    clickPending_ = false;
    push(Click);
  }
}

const char* Button::name(Event e) {
  switch (e) {
    case Press:       return "press";
    case Release:     return "release";
    case Click:       return "click";
    case DoubleClick: return "double_click";
    case LongPress:   return "long_press";
    default:          return "none";
  }
}
