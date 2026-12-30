# Hardware and wiring

Reference setup: **Raspberry Pi Zero 2 W** (512 MB RAM) with active cooling, running Raspberry Pi OS
Lite 64-bit (Debian 13 "trixie"). Pin numbers below are BCM GPIO numbers, with the physical header pin
in brackets.

## Connections

| Part | Connection | Configured in |
|---|---|---|
| Feeder relay | GPIO 17 [11], active-high | `modules.fishfeeder.relay_pin`, `relay_active_high` |
| Push button | GPIO 26 [37] to GND (internal pull-up) | **Automation › Physical buttons** |
| Fan | GPIO 3 [5] (switching the fan) | `config.txt`: `gpio-fan` overlay |
| BME280 climate sensor | software I²C bus 3: SDA GPIO 23 [16], SCL GPIO 24 [18], 3.3 V, GND | `config.txt`: `i2c-gpio` overlay; `modules.utility.climate` |
| USB DAC (Unitek Y-247A, C-Media) | the Pi's USB port | `modules.media.usb_dac` |
| USB webcam | USB (through a hub, the Zero has one port) | `modules.camera.device` |

### Speaker for the camera's intercom
A webcam has a microphone but no speaker. *Mluvit* on the camera page plays on whatever sound output the Pi has:
a Bluetooth speaker (leaves the USB port free), a USB sound card or HDMI. A sound card and the webcam together
need a USB 2.0 hub (480 Mbit/s); behind a USB 1.1 hub (12 Mbit/s) the sound card stays silent while the camera runs.

### Date and time in the picture
RPIcore writes them straight into the camera's JPEG pictures without decoding them, which costs next to nothing.
The camera has to put a restart marker after every row of blocks, as many USB webcams do. When it doesn't, the
camera page says that the date can't be added; `preview_transcode: true` in `modules.camera` then lets ffmpeg
encode the pictures again, at the price of a higher CPU load (continuous recording then stays without the date).

### Feeder relay
Each feeding sends N pulses to the relay (default 2 pulses of 500 ms, 15 s apart, then a 2 s pause).
**Feeder › Hardware › Relay test** closes the relay for 0.5 s.

### Push button (GPIO 26)
Configured as a pin switch with multi-press detection (400 ms window, 1 s hold):

| Press | Action |
|---|---|
| single | `camera:toggle` – switch the camera between Away and Home |
| double | `module:fishfeeder:feed_now` – feed now |
| triple | `camera:clip` – save a camera clip |
| hold | `shell:sudo shutdown now` – shut the Pi down safely |

### Fan
`dtoverlay=gpio-fan,gpiopin=3,temp=50000` lets the kernel switch the fan on above 50 °C and off when
the Pi cools down. `rpifan on|off|status` (and the switch in **System**, the app and the watch)
overrides it by hand; above 50 °C it returns to automatic mode.

### Climate sensor (BME280)
Address `0x76` on bus 3. Set `modules.utility.climate.altitude_m` to your altitude so the sea-level pressure is right. If the sensor stops
answering (`No such device or address`), check the wires – both data lines reading low usually means
the board has no power. RPIcore retries every 2 minutes and picks the sensor up again without a
restart.

```bash
sudo i2cdetect -y -r 3 0x76 0x77     # should show 76
pinctrl get 23,24                     # idle lines read "hi"
```

## `/boot/firmware/config.txt`

The lines RPIcore relies on, under `[all]`:

```ini
dtoverlay=vc4-kms-v3d,cma-64        # GPU memory 64 MB instead of 256 MB (more RAM for programs)
dtoverlay=gpio-fan,gpiopin=3,temp=50000
dtoverlay=i2c-gpio,bus=3,i2c_gpio_sda=23,i2c_gpio_scl=24,i2c_gpio_delay_us=2
enable_uart=1                         # serial port free for modem scripts (no login console)
arm_freq=1200                         # overclock 1.0 → 1.2 GHz (needs cooling)
over_voltage=2                        # +50 mV for the overclock
```

The overclock passed a 10-minute full-load test (all four cores, no computation errors, 59 °C peak,
no throttling). To undo it, delete the `arm_freq` and `over_voltage` lines and reboot. 1.4 GHz needs
`over_voltage≈6` and is not stable on every Zero 2 W board.

Also load the I²C driver at boot: `echo i2c-dev | sudo tee /etc/modules-load.d/i2c-dev.conf`.

## SD card

The SD card is the bottleneck of a Pi Zero. Measured small-write speed decides how well swap, logs,
the Spotify cache and recordings run:

| Card | Sequential write | 4 KB writes |
|---|---|---|
| old 64 GB card (2017) | 2.9 MB/s | 0.17 MB/s – caused stutter and 20 s Spotify stalls |
| Samsung EVO Plus 32 GB | 27.5 MB/s | 1.4 MB/s |
| SanDisk Ultra 32 GB | 51.4 MB/s | 1.9 MB/s |

Use an A1 or A2 card.
