// Debounced push-button with gesture detection (click, double click, long press).
#pragma once
#include <Arduino.h>

class Button {
 public:
  enum Event : uint8_t { None, Press, Release, Click, DoubleClick, LongPress };

  void begin(uint8_t pin);
  void update(uint32_t now);   // call often (every loop)
  Event next();                // pop one queued event, None if empty

  bool pressed() const { return stable_; }
  uint32_t pressCount() const { return presses_; }
  const char* polarity() const { return polarity_; }

  static const char* name(Event e);

 private:
  void push(Event e);
  bool readRaw() const { return digitalRead(pin_) == (activeLow_ ? LOW : HIGH); }

  uint8_t pin_ = 0;
  bool activeLow_ = true;
  const char* polarity_ = "";

  bool stable_ = false, lastRaw_ = false;
  uint32_t lastEdge_ = 0;
  uint32_t pressStart_ = 0, lastRelease_ = 0;
  bool longFired_ = false, clickPending_ = false;
  uint8_t taps_ = 0;
  uint32_t presses_ = 0;

  Event q_[8] = {};
  uint8_t qHead_ = 0, qLen_ = 0;
};
