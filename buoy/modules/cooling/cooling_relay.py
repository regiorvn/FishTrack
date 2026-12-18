"""Active-low GPIO cooling relay controller driven by Raspberry Pi CPU thermal sensors."""

import signal
import subprocess
import time
from pathlib import Path

import gpiod
from gpiod.line import Direction, Value

IR_RELAY_PIN = 16
CPU_TEMP_THRESHOLD = 30.0
CHECK_INTERVAL = 10
GPIOCHIP_PATH = "/dev/gpiochip0"
THERMAL_PATH = Path("/sys/class/thermal/thermal_zone0/temp")


class RelayController:
    """Control an active-low cooling relay according to CPU temperature."""

    def __init__(self):
        self.relay_state = "OFF"
        self.relay_request = None
        self.running = True

        signal.signal(signal.SIGINT, self._signal_handler)
        signal.signal(signal.SIGTERM, self._signal_handler)
        self._setup_relay()

    def _signal_handler(self, *_):
        self.running = False

    def get_cpu_temp(self):
        try:
            output = subprocess.check_output(
                ["vcgencmd", "measure_temp"],
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=2,
            )
            return float(output.split("=")[1].replace("'C", ""))
        except Exception:
            pass

        try:
            if THERMAL_PATH.exists():
                return float(THERMAL_PATH.read_text(encoding="utf-8")) / 1000.0
        except Exception:
            pass

        return None

    def _setup_relay(self) -> None:
        try:
            self.relay_request = gpiod.request_lines(
                GPIOCHIP_PATH,
                consumer="cpu-temp-relay",
                config={
                    IR_RELAY_PIN: gpiod.LineSettings(
                        direction=Direction.OUTPUT,
                        output_value=Value.ACTIVE,
                    )
                },
            )
            self.relay_state = "OFF"
            print("Relay initialized (OFF, GPIO HIGH)")
        except Exception as exc:
            print(f"GPIO init failed: {exc}")
            self.relay_request = None

    def relay_on(self) -> None:
        if self.relay_request is None or self.relay_state == "ON":
            return
        try:
            self.relay_request.set_value(IR_RELAY_PIN, Value.INACTIVE)
            self.relay_state = "ON"
            print("Relay ON (GPIO LOW)")
        except Exception as exc:
            print(f"Relay ON failed: {exc}")
            self.relay_off()

    def relay_off(self) -> None:
        if self.relay_request is None or self.relay_state == "OFF":
            return
        try:
            self.relay_request.set_value(IR_RELAY_PIN, Value.ACTIVE)
            self.relay_state = "OFF"
            print("Relay OFF (GPIO HIGH)")
        except Exception as exc:
            print(f"Relay OFF failed: {exc}")

    def run(self) -> None:
        while self.running:
            cpu_temp = self.get_cpu_temp()
            if cpu_temp is None:
                print("CPU temperature unavailable -> Relay OFF (safe)")
                self.relay_off()
            elif cpu_temp > CPU_TEMP_THRESHOLD:
                self.relay_on()
            else:
                self.relay_off()

            if cpu_temp is not None:
                print(f"CPU Temp: {cpu_temp:.1f}C | Relay: {self.relay_state}")

            time.sleep(CHECK_INTERVAL)

        self.cleanup()

    def cleanup(self) -> None:
        print("Shutting down safely...")
        self.relay_off()
        try:
            if self.relay_request:
                self.relay_request.release()
        except Exception:
            pass
        print("Cleanup complete")


if __name__ == "__main__":
    controller = RelayController()
    controller.run()
