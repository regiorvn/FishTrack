"""Single-shot NMEA GPS fix reader for the NEO-M8N serial bridge."""

import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import pynmea2
import serial

BASE_DIR = Path(__file__).resolve().parent
OUTPUT_DIR = BASE_DIR / "data"

SERIAL_PORT = "/dev/ttyUSB0"
BAUD_RATE = 9600
SERIAL_TIMEOUT = 1
FIX_TIMEOUT_SECONDS = 60
MAX_RETRIES = 3
RETRY_DELAY_SECONDS = 5


class GPSReader:
    """Poll NMEA GGA and RMC sentences from serial until a valid fix is acquired."""

    def __init__(self, port: str = SERIAL_PORT, baudrate: int = BAUD_RATE):
        try:
            self.ser = serial.Serial(port, baudrate=baudrate, timeout=SERIAL_TIMEOUT)
            print(f"[OK] Connected to GPS on {port} at {baudrate} baud")
        except serial.SerialException as exc:
            print(f"[ERROR] Opening serial port {port} failed: {exc}")
            sys.exit(1)

    def attempt_fix(self):
        gps_data = {
            "latitude": None,
            "longitude": None,
            "altitude_m": None,
            "speed_kmh": None,
            "utc_time": None,
            "num_satellites": None,
            "fix_quality": 0,
        }

        start_time = time.time()
        while time.time() - start_time < FIX_TIMEOUT_SECONDS:
            line = self.ser.readline()
            if not line:
                continue

            try:
                line_str = line.decode("ascii", errors="ignore").strip()
                if not line_str:
                    continue

                msg = pynmea2.parse(line_str)

                if isinstance(msg, pynmea2.types.talker.GGA):
                    gps_data["latitude"] = msg.latitude
                    gps_data["longitude"] = msg.longitude
                    gps_data["altitude_m"] = msg.altitude
                    gps_data["num_satellites"] = msg.num_sats
                    gps_data["fix_quality"] = msg.gps_qual
                    gps_data["utc_time"] = msg.timestamp.isoformat() if msg.timestamp else None

                    if msg.gps_qual and msg.gps_qual > 0:
                        return gps_data, True

                elif isinstance(msg, pynmea2.types.talker.RMC):
                    if msg.status == "A" and msg.spd_over_grnd is not None:
                        gps_data["speed_kmh"] = msg.spd_over_grnd * 1.852
            except pynmea2.ParseError:
                continue

        return gps_data, False

    def read_with_retries(self):
        gps_data = {}
        for attempt in range(1, MAX_RETRIES + 1):
            print(f"Attempt {attempt}/{MAX_RETRIES} - waiting up to {FIX_TIMEOUT_SECONDS}s")
            gps_data, success = self.attempt_fix()
            if success:
                gps_data["attempt"] = attempt
                gps_data["status"] = "fix_acquired"
                return gps_data

            print("[WARN] No fix acquired")
            if attempt < MAX_RETRIES:
                print(f"Retrying in {RETRY_DELAY_SECONDS}s...")
                time.sleep(RETRY_DELAY_SECONDS)

        gps_data["status"] = "failed"
        gps_data["error"] = "GPS fix not acquired after retries"
        gps_data["attempt"] = MAX_RETRIES
        return gps_data

    def close(self) -> None:
        if self.ser.is_open:
            self.ser.close()


def save_to_json(data: dict) -> None:
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    filepath = OUTPUT_DIR / "gps_data.json"
    data["recorded_at_utc"] = datetime.now(timezone.utc).replace(tzinfo=None).isoformat()

    with open(filepath, "w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=4)

    print(f"[OK] GPS data written to {filepath}")


def main() -> None:
    port = sys.argv[1] if len(sys.argv) > 1 else SERIAL_PORT
    gps = GPSReader(port=port, baudrate=BAUD_RATE)
    try:
        gps_data = gps.read_with_retries()
        save_to_json(gps_data)
    except KeyboardInterrupt:
        print("\n[INFO] Interrupted by user")
    finally:
        gps.close()


if __name__ == "__main__":
    main()
