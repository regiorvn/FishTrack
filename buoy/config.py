"""Buoy node configuration, hardware paths, and shared telemetry counters."""

import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
MODELS_DIR = BASE_DIR / "models"
MODULES_DIR = BASE_DIR / "modules"

SERIAL_PORT = "/dev/serial/by-id/usb-Teensyduino_USB_Serial_12345678-if00"
LIGHT_PORT = "/dev/serial/by-id/usb-FTDI_FT232R_USB_UART_ABCDEFGH-if00"
BAUD_RATE = 115200

CODENAME = "BUOY-POSEIDON"
BASE_NODE = "ATLAS - BASE_STATION"

NEIGHBOR_TIMEOUT = 300
DEFAULT_TTL = 5
RX_BUFFER_MAX = 2048
MAX_SEEN_MESSAGES = 1000
CHUNK_TIMEOUT = 120
FORWARD_JITTER_MIN = 0.05
FORWARD_JITTER_MAX = 0.25
MAX_PARSE_DEPTH = 5
COMPRESSION_LEVEL = 9
MAX_SEND_QUEUE_SIZE = 50
MAX_OUTPUT_QUEUE_SIZE = 1000

BATTERY_I2C_ADDR = 0x2D
LOW_VOL = 3150
I2C_BUS_ID = 1

CHUNK_ACK_TIMEOUT = 10
MAX_CHUNK_RETRIES = 3
CHUNK_RETRY_DELAY = 2

MSG_TYPE_PING = "ping"
MSG_TYPE_ACK = "ack"
MSG_TYPE_LINUX_CMD = "linux_cmd"
MSG_TYPE_CMD_ACK = "cmd_ack"
MSG_TYPE_CMD_STATUS = "cmd_status"
MSG_TYPE_DATA = "data"
MSG_TYPE_CHUNK = "chunk"
MSG_TYPE_COMMAND = "command"
MSG_TYPE_ALERT = "alert"
MSG_TYPE_ALIVE = "alive"
MSG_TYPE_BATTERY = "battery"
MSG_TYPE_GPS = "gps"
MSG_TYPE_CHUNK_ACK = "chunk_ack"
MSG_TYPE_CHUNK_NACK = "chunk_nack"
MSG_TYPE_RTS = "rts"
MSG_TYPE_CTS = "cts"

MAX_CHUNK_RECOVERY_ATTEMPTS = 3
MAX_CONCURRENT_CHUNK_SESSIONS = 20
ACK_JITTER_MIN = 0.05
ACK_JITTER_MAX = 0.35
RTS_CTS_ENABLED = True

SONAR_RESULTS = str(MODULES_DIR / "sonar" / "data" / "sonar_detection_results.json")
FISH_RESULTS = str(MODULES_DIR / "fish_compile" / "data" / "compiled_fish_results.json")
GPS_DATA_RESULTS = str(MODULES_DIR / "gps" / "data" / "gps_data.json")

FISH_DETECTION_SCRIPT = str(MODULES_DIR / "fish_detection" / "fish_detect.py")
SONAR_SCRIPT = str(MODULES_DIR / "sonar" / "echo_interface.py")
GPS_SCRIPT = str(MODULES_DIR / "gps" / "gps_reader.py")

COMMAND_RESULT_REGISTRY = {
    "fish_detect": {
        "script_label": "FishDetection",
        "result_file": FISH_RESULTS,
    },
    "sonar": {
        "script_label": "Sonar",
        "result_file": SONAR_RESULTS,
    },
    "gps": {
        "script_label": "GPS",
        "result_file": GPS_DATA_RESULTS,
    },
}

stats = {
    "packets_sent": 0,
    "packets_received": 0,
    "packets_forwarded": 0,
    "chunks_reassembled": 0,
    "duplicates_dropped": 0,
    "send_failures": 0,
    "reconnections": 0,
    "chunk_retries": 0,
}

logger = logging.getLogger("LoRaController")


def setup_logging(codename: str = None) -> logging.Logger:
    """Configure rotating file and console logging for the buoy node."""
    global CODENAME
    if codename:
        CODENAME = codename

    log_dir = BASE_DIR / "logs"
    log_dir.mkdir(exist_ok=True)

    logger.setLevel(logging.INFO)
    logger.handlers.clear()

    file_handler = RotatingFileHandler(
        log_dir / f"{CODENAME}.log",
        maxBytes=10 * 1024 * 1024,
        backupCount=5,
        encoding="utf-8",
    )
    file_handler.setFormatter(logging.Formatter("%(asctime)s - %(levelname)s - %(message)s"))
    logger.addHandler(file_handler)

    console_handler = logging.StreamHandler()
    console_handler.setLevel(logging.INFO)
    console_handler.setFormatter(logging.Formatter("%(message)s"))
    logger.addHandler(console_handler)

    return logger
