// Byte-stream transport for micro-ROS.
//
// The DEV board has two USB-C ports:
//   "UART" -> CH343 USB-UART bridge -> UART0   (shows up as /dev/ttyACM* or /dev/ttyUSB*)
//   "USB"  -> ESP32-S3 native USB Serial/JTAG  (shows up as /dev/ttyACM*)
// The firmware probes both and binds micro-ROS to whichever one has an agent;
// the other port becomes a human-readable debug console.
//
// Later boards (ETH, ETH8) will swap this file for a UDP implementation with the
// same three functions, main.cpp does not need to change.
#pragma once
#include <Arduino.h>

namespace transport {

enum class Port : uint8_t { None, Uart, Usb };

void begin();                 // open both ports, register the micro-ROS custom transport
bool findAgent();             // probe ports once; true = agent answered, transport bound
void release();              // unbind (agent lost); logs go to every port again
Port activePort();
const char* portName(Port p);

// printf-style debug log. While searching it goes to every port; once the
// agent is found it only goes to the port micro-ROS is NOT using.
// Collect a text line typed on a debug-console port (any port micro-ROS is
// not using). Returns true when a full line is in buf. Non-printable bytes
// (e.g. stray micro-ROS frames) are dropped.
bool readLine(char* buf, size_t cap);

void logf(const char* fmt, ...) __attribute__((format(printf, 1, 2)));

}  // namespace transport
