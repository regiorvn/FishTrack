# Persistent USB Serial Naming on Linux (udev)

When multiple USB serial controllers (such as Raspberry Pi Pico LoRa bridges, Arduino Nano GPS/relay bridges, and Arduino Uno sonar interfaces) are connected to a single Raspberry Pi, kernel device names like `/dev/ttyACM0` and `/dev/ttyUSB0` can change across reboots. Configuring `udev` symlinks binds each microcontroller to a fixed device path.

## 1. Inspect Device Attributes

Query the target device node with `udevadm`:

```bash
udevadm info -a -n /dev/ttyACM0
```

Record the identifying attributes from the device block:

- `ATTRS{idVendor}`
- `ATTRS{idProduct}`
- `ATTRS{serial}`

Example output:

```text
ATTRS{idVendor}=="2341"
ATTRS{idProduct}=="0043"
ATTRS{serial}=="85430303435351F0C1B1"
```

## 2. Create a udev Rule

Create `/etc/udev/rules.d/99-fishtrack-serial.rules`:

```bash
sudo nano /etc/udev/rules.d/99-fishtrack-serial.rules
```

Add one rule per serial peripheral:

```text
SUBSYSTEM=="tty", ATTRS{idVendor}=="2e8a", ATTRS{idProduct}=="0005", SYMLINK+="fishtrack_lora"
SUBSYSTEM=="tty", ATTRS{idVendor}=="2341", ATTRS{idProduct}=="0043", ATTRS{serial}=="24238313635351910130", SYMLINK+="fishtrack_sonar"
SUBSYSTEM=="tty", ATTRS{idVendor}=="0403", ATTRS{idProduct}=="6001", SYMLINK+="fishtrack_lights"
```

## 3. Reload udev Rules

Apply the rules without rebooting:

```bash
sudo udevadm control --reload-rules
sudo udevadm trigger
```

Verify that the symlinks resolve to the expected `ttyACM*` or `ttyUSB*` nodes:

```bash
ls -l /dev/fishtrack_*
```

Update `SERIAL_PORT` and `LIGHT_PORT` in `buoy/config.py` (and `SERIAL_PORT` in `buoy/modules/sonar/echo_interface.py` and `buoy/modules/gps/gps_reader.py`) to reference these persistent `/dev/fishtrack_*` paths or `/dev/serial/by-id/*` paths.
