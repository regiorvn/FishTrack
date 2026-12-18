"""Utility functions for packet serialization, node status evaluation, and atomic JSON storage."""

import hashlib
import json
import logging
import time
import traceback
import uuid
import zlib
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger("LoRaController")


def _utc_iso() -> str:
    return datetime.now(timezone.utc).replace(tzinfo=None).isoformat()


def generate_msg_id() -> str:
    """Generate an 8-character unique message identifier."""
    return str(uuid.uuid4())[:8]


def calculate_checksum(data: bytes) -> str:
    """Compute SHA-256 hex digest for a byte payload."""
    return hashlib.sha256(data).hexdigest()


def compress_data(data: Dict[str, Any]) -> bytes:
    """Serialize and zlib-compress a JSON-compatible dictionary."""
    json_str = json.dumps(data, separators=(",", ":"))
    return zlib.compress(json_str.encode("utf-8"), level=9)


def decompress_data(compressed: bytes) -> Dict[str, Any]:
    """Decompress a zlib payload back into a dictionary."""
    decompressed = zlib.decompress(compressed)
    return json.loads(decompressed.decode("utf-8"))


def format_timestamp(timestamp: Optional[float] = None) -> str:
    """Format a Unix timestamp into a human-readable local date-time string."""
    if timestamp is None:
        timestamp = time.time()
    return datetime.fromtimestamp(timestamp).strftime("%Y-%m-%d %H:%M:%S")


def get_node_status(node_info: Dict[str, Any], current_time: float) -> str:
    """Classify buoy reachability state from its last-seen timestamp."""
    last_seen = node_info.get("last_seen", 0)
    time_diff = current_time - last_seen

    if time_diff < 60:
        return "ONLINE"
    if time_diff < 180:
        return "IDLE"
    if time_diff < 300:
        return "WARNING"
    return "OFFLINE"


def calculate_signal_strength(rssi: Optional[int]) -> str:
    """Map RSSI dBm reading to a qualitative link strength label."""
    if rssi is None:
        return "Unknown"
    if rssi > -60:
        return "Excellent"
    if rssi > -70:
        return "Good"
    if rssi > -80:
        return "Fair"
    if rssi > -90:
        return "Weak"
    return "Poor"


def create_command_packet(
    target: str,
    scripts: List[str],
    args_dict: Dict[str, List[str]],
) -> Dict[str, Any]:
    """Build a command dispatch packet addressed to a buoy node."""
    from config import CODENAME, DEFAULT_TTL, MSG_TYPE_COMMAND

    return {
        "msg_id": generate_msg_id(),
        "type": MSG_TYPE_COMMAND,
        "from": CODENAME,
        "to": target,
        "target": target,
        "scripts": scripts,
        "args": args_dict,
        "ttl": DEFAULT_TTL,
        "via": [],
        "timestamp": time.time(),
    }


def save_json_data(data: Any, filepath, add_timestamp: bool = True) -> bool:
    """Write JSON data atomically via a temporary file."""
    temp_filepath = None
    try:
        if isinstance(filepath, str):
            filepath = Path(filepath)

        filepath.parent.mkdir(parents=True, exist_ok=True)
        data_to_save = data.copy() if isinstance(data, dict) else data

        if add_timestamp and isinstance(data_to_save, dict):
            data_to_save["saved_at_base"] = _utc_iso()

        temp_filepath = filepath.with_suffix(".tmp")
        with open(temp_filepath, "w", encoding="utf-8") as handle:
            json.dump(data_to_save, handle, indent=2, ensure_ascii=False, default=str)

        with open(temp_filepath, "r", encoding="utf-8") as handle:
            json.load(handle)

        temp_filepath.replace(filepath)
        logger.debug(f"[SAVE] Saved data to {filepath.name} ({filepath.stat().st_size} bytes)")
        return True
    except json.JSONDecodeError as exc:
        logger.error(f"[SAVE] JSON validation error for {filepath}: {exc}")
        logger.error(traceback.format_exc())
        if temp_filepath and temp_filepath.exists():
            temp_filepath.unlink()
        return False
    except PermissionError as exc:
        logger.error(f"[SAVE] Permission denied writing to {filepath}: {exc}")
        return False
    except OSError as exc:
        logger.error(f"[SAVE] OS error writing to {filepath}: {exc}")
        return False
    except Exception as exc:
        logger.error(f"[SAVE] Unexpected error saving to {filepath}: {exc}")
        logger.error(traceback.format_exc())
        return False


def load_json_data(filepath):
    """Read and parse a JSON file safely, returning None on failure."""
    try:
        if isinstance(filepath, str):
            filepath = Path(filepath)

        if not filepath.exists():
            logger.debug(f"[LOAD] File not found: {filepath}")
            return None

        with open(filepath, "r", encoding="utf-8") as handle:
            data = json.load(handle)

        logger.debug(f"[LOAD] Loaded data from {filepath.name}")
        return data
    except json.JSONDecodeError as exc:
        logger.error(f"[LOAD] Invalid JSON in {filepath}: {exc}")
        return None
    except PermissionError as exc:
        logger.error(f"[LOAD] Permission denied reading {filepath}: {exc}")
        return None
    except Exception as exc:
        logger.error(f"[LOAD] Error loading {filepath}: {exc}")
        return None


def validate_data_directory(directory: Path) -> bool:
    """Verify that a target directory exists and accepts writes."""
    try:
        directory.mkdir(parents=True, exist_ok=True)
        test_file = directory / ".write_test"
        with open(test_file, "w", encoding="utf-8") as handle:
            handle.write("test")
        test_file.unlink()
        logger.debug(f"[VALIDATE] Directory validated: {directory}")
        return True
    except Exception as exc:
        logger.error(f"[VALIDATE] Directory validation failed for {directory}: {exc}")
        return False


def log_data_save_attempt(data: Dict[str, Any], sender: str, data_type: str, filepath: Path) -> None:
    """Log metadata prior to saving an incoming telemetry record."""
    try:
        data_size = len(json.dumps(data))
        logger.info(f"[SAVE] Attempting to save {data_type} data from {sender}")
        logger.info(f"[SAVE]   File: {filepath.name}")
        logger.info(f"[SAVE]   Size: {data_size} bytes")
        logger.info(f"[SAVE]   Keys: {list(data.keys()) if isinstance(data, dict) else 'N/A'}")
    except Exception as exc:
        logger.error(f"[SAVE] Error logging save attempt: {exc}")
