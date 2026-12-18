"""Base station entry point coordinating LoRa serial I/O, scheduling, and web dashboard."""

import argparse
import io
import logging
import sys
import threading
import time
import traceback
from logging.handlers import RotatingFileHandler

if hasattr(sys.stdout, "buffer"):
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8")
if hasattr(sys.stderr, "buffer"):
    sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8")

import config
import server
from config import (
    ACTIVE_BUOY_LIST,
    CLEANUP_INTERVAL,
    CODENAME,
    DISCOVERY_INTERVAL,
    LOG_BACKUP_COUNT,
    LOG_FILE,
    LOG_MAX_BYTES,
    SCHEDULER_ENABLED,
    SERIAL_PORT,
    STATS_PRINT_INTERVAL,
    TABLE_PRINT_INTERVAL,
    WEB_PORT,
)
from hardware import LoRaController
from logic import NetworkState, cleanup_chunk_buffer, process_message, send_discovery_ping
from scheduler import CommandScheduler

logger = logging.getLogger("LoRaController")


def setup_logging() -> logging.Logger:
    """Configure rotating file and console logging."""
    log = logging.getLogger("LoRaController")
    log.setLevel(logging.INFO)
    log.handlers.clear()

    file_handler = RotatingFileHandler(
        LOG_FILE,
        maxBytes=LOG_MAX_BYTES,
        backupCount=LOG_BACKUP_COUNT,
        encoding="utf-8",
    )
    file_handler.setFormatter(logging.Formatter("%(asctime)s - %(levelname)s - %(message)s"))
    log.addHandler(file_handler)

    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setLevel(logging.INFO)
    console_handler.setFormatter(logging.Formatter("%(message)s"))
    log.addHandler(console_handler)

    return log


def print_neighbor_table(state: NetworkState) -> None:
    """Log the current neighbor routing table."""
    summary = state.get_neighbor_summary()
    if summary["total"] == 0:
        logger.info("[INFO] Neighbor Table: (empty)")
        return

    logger.info("[INFO] Neighbor Table:")
    current_time = time.time()

    for codename, info in sorted(summary["neighbors"].items()):
        last_seen = int(current_time - info["last_seen"])
        hops = info.get("hops", "?")
        rssi = info.get("rssi", "N/A")
        is_direct = info.get("last_direct") is not None
        route_tag = "[DIRECT]" if is_direct else "[RELAY]"
        logger.info(f"  {codename}: hops={hops}, last_seen={last_seen}s ago, rssi={rssi}, {route_tag}")

    logger.info(
        f"  Summary: {summary['total']} total ({summary['direct']} direct, {summary['relay']} relayed)"
    )


def print_statistics(state: NetworkState) -> None:
    """Log packet and command counters."""
    logger.info("[INFO] Network Statistics:")
    logger.info(f"  Packets sent: {state.stats['packets_sent']}")
    logger.info(f"  Packets received: {state.stats['packets_received']}")
    logger.info(f"  Chunks reassembled: {state.stats['chunks_reassembled']}")
    logger.info(f"  Chunk ACKs received: {state.stats['chunk_acks_received']}")
    logger.info(f"  Duplicates dropped: {state.stats['duplicates_dropped']}")
    logger.info(f"  Commands sent: {state.stats['commands_sent']}")
    logger.info(f"  Commands completed: {state.stats['commands_completed']}")


def maintenance_loop(state: NetworkState, lora_controller: LoRaController, scheduler: CommandScheduler) -> None:
    """Run periodic discovery pings, table cleanup, and telemetry summary logging."""
    last_discovery = 0.0
    last_neighbor_cleanup = 0.0
    last_chunk_cleanup = 0.0
    last_table_print = 0.0
    last_stats_print = 0.0

    while True:
        try:
            current_time = time.time()

            if current_time - last_discovery > DISCOVERY_INTERVAL:
                scheduler.queue_discovery_ping(send_discovery_ping, lora_controller, state)
                last_discovery = current_time

            if current_time - last_neighbor_cleanup > CLEANUP_INTERVAL:
                state.cleanup_stale_neighbors()
                last_neighbor_cleanup = current_time

            if current_time - last_chunk_cleanup > 60:
                cleanup_chunk_buffer(state, lora_controller)
                last_chunk_cleanup = current_time

            if current_time - last_table_print > TABLE_PRINT_INTERVAL:
                print_neighbor_table(state)
                last_table_print = current_time

            if current_time - last_stats_print > STATS_PRINT_INTERVAL:
                print_statistics(state)
                last_stats_print = current_time

            time.sleep(5)
        except Exception as exc:
            logger.error(f"[ERROR] Maintenance error: {exc}")
            time.sleep(10)


def web_server_thread(state: NetworkState, lora_ctrl: LoRaController, cmd_scheduler: CommandScheduler) -> None:
    """Launch the Flask/Waitress web server."""
    server.run_server(state, lora_ctrl, cmd_scheduler)


def main() -> None:
    global logger

    parser = argparse.ArgumentParser(description="FishTrack Base Station Control Center")
    parser.add_argument("--port", default=SERIAL_PORT, help="Serial port for the LoRa USB bridge")
    parser.add_argument("--web-port", type=int, default=WEB_PORT, help="HTTP port for the web dashboard")
    args = parser.parse_args()

    config.WEB_PORT = args.web_port
    server.SERVER_PORT = args.web_port

    logger = setup_logging()
    logger.info("=" * 60)
    logger.info(f"FishTrack Base Station - {CODENAME}")
    logger.info("LoRa Multi-Hop Mesh Network Control Center")
    logger.info("=" * 60)

    state = NetworkState()
    state.init_caches_from_disk()
    logger.info(f"[INFO] Active List: {len(ACTIVE_BUOY_LIST)} expected nodes")
    for node in ACTIVE_BUOY_LIST:
        logger.info(f"  - {node}")

    lora = LoRaController(args.port)
    if not lora.connect():
        logger.error("[ERROR] Failed to connect to LoRa module")
        sys.exit(1)

    cmd_scheduler = CommandScheduler(state, lora)
    if SCHEDULER_ENABLED:
        cmd_scheduler.start()
        logger.info("[OK] Command scheduler started")

    maintenance_thread = threading.Thread(
        target=maintenance_loop,
        args=(state, lora, cmd_scheduler),
        daemon=True,
    )
    maintenance_thread.start()
    logger.info("[OK] Maintenance thread started")

    web_thread = threading.Thread(
        target=web_server_thread,
        args=(state, lora, cmd_scheduler),
        daemon=True,
    )
    web_thread.start()
    logger.info("[OK] Web server thread started")

    logger.info("[INFO] Entering main message loop...")
    logger.info(f"[INFO] Dashboard available at: http://localhost:{args.web_port}")

    try:
        while True:
            msg = lora.receive_message(timeout=0.2)
            if msg:
                process_message(state, lora, msg, scheduler=cmd_scheduler)
            time.sleep(0.05)
    except KeyboardInterrupt:
        logger.info("[INFO] Shutting down base station...")
    except Exception as exc:
        logger.error(f"[ERROR] Fatal error: {exc}")
        traceback.print_exc()
    finally:
        if SCHEDULER_ENABLED:
            cmd_scheduler.stop()
        lora.close()
        logger.info("[OK] Base station shutdown complete")


if __name__ == "__main__":
    main()
