# uros-button-rgb (DEV board)

micro-ROS demo for the WeAct ESP32-S3-DevKitC-1 on **ROS 2 Humble**: the KEY
button (GPIO45) is published to ROS, and the on-board WS2812 (GPIO48) shows any
colour you publish.

## Topics

All topics live under the board namespace `/dev` (ETH and ETH8 boards will use `/eth`, `/eth8`).

| Topic | Type | Dir | What |
|---|---|---|---|
| `/dev/button` | `std_msgs/msg/Bool` | board → PC | `true` while KEY is held. Sent on every change and re-sent every 1 s. |
| `/dev/button/event` | `std_msgs/msg/String` | board → PC | `press`, `release`, `click`, `double_click`, `long_press` (≥ 0.8 s) |
| `/dev/led/rgb` | `std_msgs/msg/UInt8MultiArray` | PC → board | `[r, g, b]` 0–255, or `[r, g, b, brightness]`. `[0,0,0]` = off, `[255,255,255]` = white |
| `/dev/led/state` | `std_msgs/msg/UInt8MultiArray` | board → PC | Colour actually shown (after brightness). Sent on change and on reconnect. |
| `/dev/status` | `std_msgs/msg/String` | board → PC | JSON every 1 s: version, port, uptime, reconnects, presses, heap, errors |

Node: `/dev/s3dev`.

## ROS_DOMAIN_ID

Default is **12** (matches the nextup PCs). The agent creates the board's DDS participant in the
domain the *board* asks for, so it must equal `echo $ROS_DOMAIN_ID` in the terminal where you run
`ros2 topic list`. To change it without rebuilding, open the debug console and type `domain 0`
(or any 0-232). It is saved in flash and survives reboots; `domain default` goes back to 12.

## Debug console

Open the USB-C port the agent is **not** using (or any port while no agent runs):
```bash
python3 -m serial.tools.miniterm /dev/ttyACM0 115200      # Ctrl+] to quit
```
Commands: `help`, `info`, `domain`, `domain <id>`, `domain default`, `reboot`.

## Which USB-C port?

Either. The firmware probes both and uses whichever one has the agent:

* **UART** port (CH343 bridge) — 115200 baud, usually `/dev/ttyACM0` (sometimes `/dev/ttyUSB0`)
* **USB** port (native ESP32-S3 USB) — baud ignored, also `/dev/ttyACM*`

The port the agent is *not* on becomes a plain-text debug log (`screen /dev/ttyACMx 115200`).
Stable names: `ls -l /dev/serial/by-id/` (CH343 shows as `usb-1a86_...`, native as `usb-Espressif_...`).

## LED meaning

| LED | Meaning |
|---|---|
| slow blue breathing | waiting for the micro-ROS agent |
| 2 green blinks | connected, then shows the last colour you sent |
| 2 red blinks | agent lost, back to searching (reconnects by itself) |

## PC side (Ubuntu 22.04 + Humble)

### 1. Get the micro-ROS agent (pick one)

**Docker (fastest):**
```bash
docker run -it --rm -v /dev:/dev --privileged --net=host \
  microros/micro-ros-agent:humble serial --dev /dev/ttyACM0 -b 115200
```

**Native build (once):**
```bash
source /opt/ros/humble/setup.bash
mkdir -p ~/uros_ws/src && cd ~/uros_ws
git clone -b humble https://github.com/micro-ROS/micro_ros_setup.git src/micro_ros_setup
sudo apt update && rosdep update && rosdep install --from-paths src --ignore-src -y
colcon build && source install/local_setup.bash
ros2 run micro_ros_setup create_agent_ws.sh
ros2 run micro_ros_setup build_agent.sh
```
Then, in every new terminal: `source ~/uros_ws/install/local_setup.bash`.

### 2. Run the agent
```bash
ros2 run micro_ros_agent micro_ros_agent serial --dev /dev/ttyACM0 -b 115200
```
Add `-v6` to see every packet. Within a second the LED blinks green twice.

### 3. Try it (new terminal, `source /opt/ros/humble/setup.bash`)
```bash
ros2 node list                      # -> /dev/s3dev
ros2 topic list                     # -> /dev/button, /dev/led/rgb, ...

ros2 topic echo /dev/button         # press KEY
ros2 topic echo /dev/button/event

ros2 topic pub --once /dev/led/rgb std_msgs/msg/UInt8MultiArray "{data: [255, 0, 0]}"        # red
ros2 topic pub --once /dev/led/rgb std_msgs/msg/UInt8MultiArray "{data: [255, 255, 255]}"    # white
ros2 topic pub --once /dev/led/rgb std_msgs/msg/UInt8MultiArray "{data: [255, 255, 255, 20]}" # dim white
ros2 topic pub --once /dev/led/rgb std_msgs/msg/UInt8MultiArray "{data: [0, 0, 0]}"          # off

ros2 topic echo /dev/led/state
ros2 topic echo /dev/status --field data
ros2 topic hz /dev/button
```

### 4. Closed-loop demo
```bash
python3 host/button_to_led.py
```
Click KEY = next colour, double click = off, long press = rainbow.

## Edge cases handled

* **Agent restarts / cable pulled:** 3 missed pings (≈3 s) → entities destroyed, back to searching, automatic reconnect, last colour restored.
* **Agent started before or after the board:** both work.
* **Bad RGB message** (not 3 or 4 values): ignored, counted in `/dev/status` as `rgb_rejected`, logged on the debug port.
* **Button bounce:** 25 ms debounce; click is reported 0.3 s after release (waits to rule out a double click). Use `/dev/button` for zero-delay state.
* **Button polarity:** detected at boot (external pull resistor or not). Forced with `-DBUTTON_ACTIVE_LOW=1`. Shown in `/dev/status`.
* **GPIO45 is a strapping pin** (flash voltage). Don't hold KEY while plugging in or pressing RESET.

## Troubleshooting

**Agent only prints `running...` and nothing else.** That means the board has not reached it
(the agent logs nothing for pings; a working link prints `create_client` and `session established`).
1. LED should be breathing blue. If it is dark, the firmware is not running: re-flash and press RESET.
2. Stop the agent and look at the port: `python3 -m serial.tools.miniterm /dev/ttyACM0 115200`.
   Every 5 s you should see `still waiting for micro_ros_agent (domain 12 ...)`. If not, it's the wrong port:
   `ls -l /dev/serial/by-id/` and try the other one.
3. Run the agent with `-v6` to see raw traffic.


* `Permission denied` on the port: `sudo usermod -aG dialout $USER`, then log out/in.
* Port appears then vanishes on 22.04: `brltty` grabs CH34x chips. `sudo apt remove brltty`.
* Agent says connected but `ros2 topic list` is empty: `ROS_DOMAIN_ID` differs between the agent terminal and yours, or `ROS_LOCALHOST_ONLY` is set in one of them.
* LED stays blue: agent is on the wrong `/dev/tty*`, wrong baud on the UART port, or a serial monitor is holding the port.
