#!/usr/bin/env python3
"""Closed-loop demo: the board's KEY button drives its own RGB LED through ROS 2.

  click        -> next colour
  double click -> off
  long press   -> rainbow mode (any click stops it)

Run (with micro_ros_agent already connected):
  source /opt/ros/humble/setup.bash
  python3 button_to_led.py            # board namespace defaults to /dev
  python3 button_to_led.py --ns eth   # another board
"""
import argparse
import colorsys

import rclpy
from rclpy.node import Node
from std_msgs.msg import Bool, String, UInt8MultiArray

COLOURS = [
    ("red", (255, 0, 0)), ("green", (0, 255, 0)), ("blue", (0, 0, 255)),
    ("yellow", (255, 160, 0)), ("cyan", (0, 255, 255)), ("magenta", (255, 0, 255)),
    ("white", (255, 255, 255)),
]


class ButtonToLed(Node):
    def __init__(self, ns: str):
        super().__init__("button_to_led")
        ns = "/" + ns.strip("/")
        self.pub = self.create_publisher(UInt8MultiArray, f"{ns}/led/rgb", 10)
        self.create_subscription(String, f"{ns}/button/event", self.on_event, 10)
        self.create_subscription(Bool, f"{ns}/button", self.on_state, 10)
        self.create_subscription(String, f"{ns}/status", self.on_status, 10)
        self.idx = -1
        self.hue = 0.0
        self.rainbow = self.create_timer(0.05, self.on_rainbow)
        self.rainbow.cancel()
        self.last_pressed = None
        self.get_logger().info(f"listening on {ns}/button/event, driving {ns}/led/rgb")

    def send(self, rgb, label=""):
        self.pub.publish(UInt8MultiArray(data=list(rgb)))
        if label:
            self.get_logger().info(f"LED -> {label} {list(rgb)}")

    def on_event(self, msg: String):
        ev = msg.data
        if ev == "click":
            self.rainbow.cancel()
            self.idx = (self.idx + 1) % len(COLOURS)
            self.send(COLOURS[self.idx][1], COLOURS[self.idx][0])
        elif ev == "double_click":
            self.rainbow.cancel()
            self.send((0, 0, 0), "off")
        elif ev == "long_press":
            self.get_logger().info("rainbow mode (click to stop)")
            self.rainbow.reset()

    def on_state(self, msg: Bool):
        if msg.data != self.last_pressed:
            self.last_pressed = msg.data
            self.get_logger().info("KEY " + ("pressed" if msg.data else "released"))

    def on_status(self, msg: String):
        pass  # available if you want it: ros2 topic echo /dev/status

    def on_rainbow(self):
        self.hue = (self.hue + 0.01) % 1.0
        r, g, b = colorsys.hsv_to_rgb(self.hue, 1.0, 1.0)
        self.send((int(r * 255), int(g * 255), int(b * 255)))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--ns", default="dev", help="board namespace (dev, eth, eth8)")
    args, ros_args = ap.parse_known_args()
    rclpy.init(args=ros_args)
    node = ButtonToLed(args.ns)
    try:
        rclpy.spin(node)
    except KeyboardInterrupt:
        pass
    finally:
        node.send((0, 0, 0))
        node.destroy_node()
        rclpy.try_shutdown()


if __name__ == "__main__":
    main()
