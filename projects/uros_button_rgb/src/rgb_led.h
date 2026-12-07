// On-board WS2812. Shows either the colour ROS asked for, or a connection
// status pattern while no agent is connected.
#pragma once
#include <Arduino.h>

class RgbLed {
 public:
  enum class Mode : uint8_t { User, Searching };

  void begin(uint8_t pin);
  void update(uint32_t now);

  void setUser(uint8_t r, uint8_t g, uint8_t b);  // colour from ROS
  void setMode(Mode m) { mode_ = m; }
  void flash(uint8_t r, uint8_t g, uint8_t b, uint16_t ms, uint8_t times = 1);

  uint8_t r() const { return ur_; }
  uint8_t g() const { return ug_; }
  uint8_t b() const { return ub_; }

 private:
  void write(uint8_t r, uint8_t g, uint8_t b);

  uint8_t pin_ = 0;
  Mode mode_ = Mode::Searching;
  uint8_t ur_ = 0, ug_ = 0, ub_ = 0;      // last user colour
  int16_t cr_ = -1, cg_ = -1, cb_ = -1;   // what is physically on the LED
  uint8_t fr_ = 0, fg_ = 0, fb_ = 0;      // flash colour
  uint16_t flashMs_ = 0;
  uint8_t flashSteps_ = 0;                // remaining on/off half-periods
  uint32_t flashT0_ = 0;
};
