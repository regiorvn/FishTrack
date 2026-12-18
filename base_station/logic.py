import json
import time
import uuid
import threading
import logging
import base64
import hashlib
try:
    import cbor2
except ImportError:
    cbor2 = None
import zlib
from contextlib import nullcontext
from datetime import datetime, timezone
import config
from typing import Dict, Any, Optional, List, Tuple
from collections import deque, OrderedDict
import itertools

from config import *
from utils import *

logger = logging.getLogger("LoRaController")

class NetworkState:
    """Global network state management with enhanced chunk reception tracking, O(1) LRU deduplication, and O(1) bounded caches."""
    
    def __init__(self):
        self.active_list = {node: {"expected": True} for node in ACTIVE_BUOY_LIST}
        
        self.neighbor_table = {}
        
        self.chunk_buffer = {}
        self.seen_messages = OrderedDict()
        self.pending_acks = {}
        
        self.active_commands = {}
        self.active_linux_commands = {}
        
        self.stats = {key: 0 for key in STATS_KEYS}
        
        self.chunk_lock = threading.Lock()
        self.seen_lock = threading.Lock()
        self.neighbor_lock = threading.Lock()
        self.command_lock = threading.Lock()
        self.linux_command_lock = threading.Lock()
        self.active_list_lock = threading.Lock()
        self.transmission_lock = threading.Lock()
        
        self.receiving_chunks = {}
        self.chunk_reception_lock = threading.Lock()

        self.nav_until = 0.0

        self.caches = {
            "fish_detection": deque(maxlen=100),
            "sonar_detection": deque(maxlen=100),
            "gps": deque(maxlen=100),
            "battery": deque(maxlen=100),
            "command_status": deque(maxlen=100),
            "linux_command": deque(maxlen=100),
            "command_results": deque(maxlen=100)
        }
        self.file_counts = {
            "fish": 0,
            "sonar": 0,
            "gps": 0,
            "battery": 0,
            "command": 0
        }
        self.cache_lock = threading.Lock()
        self.cache_initialized = False

    def is_nav_active(self) -> bool:
        """Check if Virtual Carrier Sense NAV timer is active"""
        return time.time() < self.nav_until

    def set_nav_reservation(self, duration_sec: float):
        """Reserve channel for virtual carrier sensing"""
        self.nav_until = time.time() + duration_sec
        logger.info(f"BASE NAV reservation set for {duration_sec:.1f}s (channel reserved)")

    def init_caches_from_disk(self):
        """Pre-populate caches from disk on startup (Non-blocking I/O outside lock)"""
        with self.cache_lock:
            if self.cache_initialized:
                return
        
        dir_mapping = {
            "fish_detection": FISH_DATA_DIR,
            "sonar_detection": SONAR_DATA_DIR,
            "gps": GPS_DATA_DIR,
            "battery": BATTERY_DATA_DIR,
            "command_status": COMMAND_RESULTS_DIR / "command_status",
            "linux_command": COMMAND_RESULTS_DIR / "linux_commands",
            "command_results": COMMAND_RESULTS_DIR
        }
        
        from utils import load_json_data
        
        local_caches = {}
        local_counts = {
            "fish": 0,
            "sonar": 0,
            "gps": 0,
            "battery": 0,
            "command": 0
        }
        
        for cache_key, directory in dir_mapping.items():
            if not directory.exists():
                local_caches[cache_key] = []
                continue
            
            try:
                json_files = list(directory.glob("*.json"))
                json_files.sort(key=lambda x: x.stat().st_mtime, reverse=True)
                
                count_key = {
                    "fish_detection": "fish",
                    "sonar_detection": "sonar",
                    "gps": "gps",
                    "battery": "battery"
                }.get(cache_key, "command")
                local_counts[count_key] += len(json_files)
                
                loaded_records = []
                for filepath in json_files[:50]:
                    data = load_json_data(filepath)
                    if data is not None:
                        if isinstance(data, list):
                            record = {
                                "records": data,
                                "_filename": filepath.name,
                                "_filepath": str(filepath)
                            }
                        elif isinstance(data, dict):
                            data["_filename"] = filepath.name
                            data["_filepath"] = str(filepath)
                            record = data
                        else:
                            continue
                        loaded_records.append(record)
                
                local_caches[cache_key] = loaded_records
                        
            except Exception as e:
                logger.error(f"[CACHE] Error populating {cache_key} cache: {e}")
                local_caches[cache_key] = []

        with self.cache_lock:
            if not self.cache_initialized:
                for cache_key, records in local_caches.items():
                    if cache_key not in self.caches:
                        self.caches[cache_key] = deque(maxlen=100)
                    for r in reversed(records):
                        self.caches[cache_key].appendleft(r)
                
                for k, v in local_counts.items():
                    self.file_counts[k] += v
                
                self.cache_initialized = True
                logger.info("[CACHE] Pre-populated in-memory caches from disk successfully")

    def add_to_cache(self, data_type: str, data: Dict[str, Any]):
        """Add a new record to the in-memory cache with O(1) time complexity"""
        with self.cache_lock:
            cache_key = data_type
            if cache_key not in self.caches:
                self.caches[cache_key] = deque(maxlen=100)
            
            self.caches[cache_key].appendleft(data)
                
            count_key = {
                "fish_detection": "fish",
                "sonar_detection": "sonar",
                "gps": "gps",
                "battery": "battery"
            }.get(cache_key, "command")
            self.file_counts[count_key] += 1

    def get_cached_data(self, cache_key: str, limit: int = 20) -> List[Dict[str, Any]]:
        """Get latest records from the in-memory cache"""
        if not self.cache_initialized:
            self.init_caches_from_disk()
            
        with self.cache_lock:
            records = self.caches.get(cache_key, deque())
            return list(itertools.islice(records, limit))

    def is_receiving_chunks(self) -> bool:
        """
        Check if we're currently receiving chunks from any node
        Returns True if any chunk was received in the last 5 seconds
        """
        current_time = time.time()
        with self.chunk_reception_lock:
            expired = [sender for sender, last_time in self.receiving_chunks.items()
                      if current_time - last_time > 5.0]
            for sender in expired:
                del self.receiving_chunks[sender]
            
            return len(self.receiving_chunks) > 0
    
    def mark_chunk_received(self, sender: str):
        """Mark that we just received a chunk from a sender"""
        with self.chunk_reception_lock:
            self.receiving_chunks[sender] = time.time()
    
    def update_neighbor(self, sender: str, hops: Optional[int] = None, 
                       direct: bool = False, rssi: Optional[int] = None):
        """Update neighbor information"""
        current_time = time.time()
        
        with self.neighbor_lock:
            if sender not in self.neighbor_table:
                self.neighbor_table[sender] = {
                    "codename": sender,
                    "last_seen": current_time,
                    "last_direct": None,
                    "hops": hops if hops is not None else 999,
                    "rssi": rssi,
                    "status": "ONLINE"
                }
            
            self.neighbor_table[sender]["last_seen"] = current_time
            
            if direct:
                self.neighbor_table[sender]["last_direct"] = current_time
                self.neighbor_table[sender]["hops"] = 0
            elif hops is not None:
                if hops < self.neighbor_table[sender]["hops"]:
                    self.neighbor_table[sender]["hops"] = hops
            
            if rssi is not None:
                self.neighbor_table[sender]["rssi"] = rssi
            
            self.neighbor_table[sender]["status"] = get_node_status(
                self.neighbor_table[sender], current_time
            )
    
    def is_duplicate(self, sender: str, msg_id: str, 
                    parent_id: Optional[str] = None, 
                    seq: Optional[int] = None) -> bool:
        """Check if message has been seen before (O(1) OrderedDict LRU implementation)"""
        current_time = time.time()
        
        if parent_id is not None and seq is not None:
            key = (sender, parent_id, seq)
        else:
            key = (sender, msg_id)
        
        with self.seen_lock:
            if key in self.seen_messages:
                timestamp = self.seen_messages[key]
                if current_time - timestamp < 300:
                    self.seen_messages.move_to_end(key)
                    self.stats["duplicates_dropped"] += 1
                    return True
                else:
                    del self.seen_messages[key]
            
            self.seen_messages[key] = current_time
            self.seen_messages.move_to_end(key)
            
            if len(self.seen_messages) > MAX_SEEN_MESSAGES:
                self.seen_messages.popitem(last=False)
        
        return False
    
    def cleanup_stale_neighbors(self):
        """Remove neighbors that haven't been seen recently"""
        current_time = time.time()
        
        with self.neighbor_lock:
            stale = [n for n, info in self.neighbor_table.items() 
                    if current_time - info["last_seen"] > NEIGHBOR_TIMEOUT]
            
            for n in stale:
                del self.neighbor_table[n]
                logger.warning(f"[WARN] Removed stale neighbor {n}")
    
    def get_neighbor_summary(self) -> Dict[str, Any]:
        """Get summary of neighbor table"""
        with self.neighbor_lock:
            direct = sum(1 for info in self.neighbor_table.values() 
                        if info.get("last_direct") is not None)
            relay = len(self.neighbor_table) - direct
            
            return {
                "total": len(self.neighbor_table),
                "direct": direct,
                "relay": relay,
                "neighbors": dict(self.neighbor_table)
            }
    
    def get_active_list_status(self) -> List[Dict[str, Any]]:
        """Get status of all nodes in active list"""
        current_time = time.time()
        status_list = []
        
        with self.active_list_lock:
            active_nodes = list(self.active_list.keys())
        
        with self.neighbor_lock:
            for node in active_nodes:
                if node in self.neighbor_table:
                    info = self.neighbor_table[node]
                    status_list.append({
                        "codename": node,
                        "status": get_node_status(info, current_time),
                        "last_seen": info.get("last_seen"),
                        "hops": info.get("hops", "N/A"),
                        "rssi": info.get("rssi"),
                        "signal": calculate_signal_strength(info.get("rssi"))
                    })
                else:
                    status_list.append({
                        "codename": node,
                        "status": "UNREACHABLE",
                        "last_seen": None,
                        "hops": "N/A",
                        "rssi": None,
                        "signal": "Unknown"
                    })
        
        return status_list
    
    def update_active_list(self, new_active_list: List[str]):
        """Update the active list dynamically"""
        with self.active_list_lock:
            self.active_list = {node: {"expected": True} for node in new_active_list}
            logger.info(f"Active list updated: {new_active_list}")
    
    def track_command(self, command_id: str, target: str, 
        scripts: List[str]) -> None:
        """Track a sent command"""
        with self.command_lock:
            self.active_commands[command_id] = {
                "command_id": command_id,
                "target": target,
                "scripts": scripts,
                "status": {},
                "results": {},
                "sent_at": time.time(),
                "ack_received": False
            }
            
            for script in scripts:
                self.active_commands[command_id]["status"][script] = "PENDING"
                self.active_commands[command_id]["results"][script] = None
    
    def update_command_ack(self, command_id: str) -> None:
        """Update command ACK status"""
        with self.command_lock:
            if command_id in self.active_commands:
                self.active_commands[command_id]["ack_received"] = True
                logger.info(f"Command {command_id} acknowledged")
    
    def update_command_status(self, command_id: str, script: str, 
                            status: str, exit_code: int = 0) -> None:
        """Update command execution status"""
        with self.command_lock:
            if command_id in self.active_commands:
                self.active_commands[command_id]["status"][script] = status
                
                all_completed = all(
                    s in ["COMPLETED", "FAILED"] 
                    for s in self.active_commands[command_id]["status"].values()
                )
                
                if all_completed:
                    self.stats["commands_completed"] += 1
                    logger.info(f"Command {command_id} completed")
    
    def track_linux_command(self, command_id: str, target: str, command: str) -> None:
        """Track a sent Linux command"""
        with self.linux_command_lock:
            self.active_linux_commands[command_id] = {
                "command_id": command_id,
                "target": target,
                "command": command,
                "status": "PENDING",
                "output": None,
                "exit_code": None,
                "sent_at": time.time(),
                "completed_at": None,
                "ack_received": False
            }
    
    def update_linux_command_ack(self, command_id: str) -> None:
        """Update Linux command ACK status"""
        with self.linux_command_lock:
            if command_id in self.active_linux_commands:
                self.active_linux_commands[command_id]["ack_received"] = True
                logger.info(f"Linux command {command_id} acknowledged")
    
    def update_linux_command_status(self, command_id: str, exit_code: int, 
                                   feedback_type: str, output: str) -> None:
        """Update Linux command execution status"""
        with self.linux_command_lock:
            if command_id in self.active_linux_commands:
                if feedback_type == "error":
                    status = "FAILED"
                elif feedback_type in ["result", "output"]:
                    status = "COMPLETED"
                else:
                    status = feedback_type.upper()
                
                self.active_linux_commands[command_id]["status"] = status
                self.active_linux_commands[command_id]["output"] = output
                self.active_linux_commands[command_id]["exit_code"] = exit_code
                self.active_linux_commands[command_id]["completed_at"] = time.time()
                
                if status in ["COMPLETED", "FAILED"]:
                    self.stats["commands_completed"] += 1
                    logger.info(f"Linux command {command_id} {status.lower()}")
    
    def get_all_commands(self) -> List[Dict[str, Any]]:
        """Get all active commands"""
        with self.command_lock:
            return [
                {
                    "command_id": cmd_id,
                    "target": info["target"],
                    "scripts": info["scripts"],
                    "status": info["status"],
                    "results": info["results"],
                    "ack_received": info["ack_received"],
                    "sent_at": format_timestamp(info["sent_at"])
                }
                for cmd_id, info in self.active_commands.items()
            ]
    
    def get_all_linux_commands(self) -> List[Dict[str, Any]]:
        """Get all active Linux commands"""
        with self.linux_command_lock:
            return [
                {
                    "command_id": cmd_id,
                    "target": info["target"],
                    "command": info["command"],
                    "status": info["status"],
                    "output": info["output"],
                    "exit_code": info["exit_code"],
                    "ack_received": info["ack_received"],
                    "sent_at": format_timestamp(info["sent_at"]),
                    "completed_at": format_timestamp(info["completed_at"]) if info["completed_at"] else None
                }
                for cmd_id, info in self.active_linux_commands.items()
            ]

def cleanup_chunk_buffer(state: NetworkState, lora_controller=None):
    """Remove incomplete chunks that have timed out and send NACK for stalled sessions"""
    current_time = time.time()
    purged_count = 0
    total_chunks_lost = 0
    nacks_to_send = []
    
    with state.chunk_lock:
        to_delete = []
        for key, buffer in state.chunk_buffer.items():
            last_seen = buffer.get("last_seen", 0)
            time_idle = current_time - last_seen
            
            if time_idle > 1.5 and buffer.get("nack_attempts", 0) < MAX_CHUNK_RECOVERY_ATTEMPTS:
                last_nack = buffer.get("last_nack_time", 0)
                if current_time - last_nack > 1.5:
                    total = buffer.get("total", 0)
                    sender = buffer.get("sender", "UNKNOWN")
                    missing_seqs = [i for i in range(total) if i not in buffer.get("chunks", {})]
                    if missing_seqs:
                        buffer["nack_attempts"] = buffer.get("nack_attempts", 0) + 1
                        buffer["last_nack_time"] = current_time
                        parent_id = key.split("_", 1)[1] if "_" in key else key
                        nack_packet = {
                            "from": CODENAME,
                            "msg_id": generate_msg_id(),
                            "type": MSG_TYPE_CHUNK_NACK,
                            "to": sender,
                            "parent_id": parent_id,
                            "missing_seqs": missing_seqs,
                            "ttl": DEFAULT_TTL,
                            "timestamp": current_time
                        }
                        nacks_to_send.append((sender, parent_id, missing_seqs, buffer["nack_attempts"], nack_packet))
            
            if time_idle > CHUNK_TIMEOUT:
                to_delete.append(key)
                chunks_received = len(buffer.get("chunks", {}))
                total_expected = buffer.get("total", 0)
                total_chunks_lost += (total_expected - chunks_received)
        
        for key in to_delete:
            del state.chunk_buffer[key]
            purged_count += 1
        
        if purged_count > 0:
            logger.warning(f"[WARN] Purged {purged_count} incomplete transmissions ({total_chunks_lost} chunks lost)")
    
    if lora_controller and nacks_to_send:
        for sender, parent_id, missing_seqs, attempt, nack_packet in nacks_to_send:
            try:
                with state.transmission_lock:
                    lora_controller.send_packet(nack_packet)
                logger.warning(f"[WARN] Sent CHUNK_NACK to {sender} for parent {parent_id}, requesting missing chunks: {missing_seqs} (attempt {attempt}/{MAX_CHUNK_RECOVERY_ATTEMPTS})")
            except Exception as e:
                logger.error(f"[X] Failed to send CHUNK_NACK to {sender}: {e}")
    
    return purged_count

def save_received_data(data: Dict[str, Any], sender: str, data_type: str, state: Optional[NetworkState] = None) -> bool:
    """
    Save received data to appropriate directory using fast O(1) structural field inspection.
    """
    try:
        timestamp = datetime.now(timezone.utc).replace(tzinfo=None).strftime("%Y%m%d_%H%M%S")
        logger.info(f"[SAVE] [-] Processing {data_type} data from {sender}")
        
        save_dir = None
        filename = None
        
        if isinstance(data, dict):
            if data_type == "fish_detection" or "fish_species" in data or "species" in data or "yolo" in data or "detection_results" in data:
                save_dir = FISH_DATA_DIR
                filename = f"{sender}_{timestamp}_fish.json"
                logger.info("[SAVE] Categorized as fish detection data")
            elif data_type == "sonar_detection" or "sonar" in data or "distance" in data or "depth" in data:
                save_dir = SONAR_DATA_DIR
                filename = f"{sender}_{timestamp}_sonar.json"
                logger.info("[SAVE] Categorized as sonar detection data")
            elif data_type == "gps" or data_type == MSG_TYPE_GPS or "latitude" in data or "lat" in data or "longitude" in data or "lon" in data:
                save_dir = GPS_DATA_DIR
                filename = f"{sender}_{timestamp}_gps.json"
                logger.info("[SAVE] Categorized as GPS data")
            elif data_type == "battery" or data_type == MSG_TYPE_BATTERY or "voltage_v" in data or "charge_state" in data or "cells" in data:
                save_dir = BATTERY_DATA_DIR
                filename = f"{sender}_{timestamp}_battery.json"
                logger.info("[SAVE] Categorized as battery data")
            elif data_type == "command_status" or "script" in data or "cmd_id" in data or "cmd_status" in data:
                save_dir = COMMAND_RESULTS_DIR / "command_status"
                filename = f"{sender}_{timestamp}_cmd_status.json"
                logger.info("[SAVE] Categorized as command status")
            elif data_type == "linux_command" or "command" in data or "exit_code" in data or "output" in data:
                save_dir = COMMAND_RESULTS_DIR / "linux_commands"
                filename = f"{sender}_{timestamp}_linux_cmd.json"
                logger.info("[SAVE] Categorized as Linux command result")
            elif "schedule_id" in data or "scheduled" in data:
                save_dir = COMMAND_RESULTS_DIR / "scheduled_results"
                filename = f"{sender}_{timestamp}_scheduled_result.json"
                logger.info("[SAVE] Categorized as scheduled command result")
            elif "type" in data:
                packet_type = data.get("type")
                if packet_type in [MSG_TYPE_GPS, "gps"]:
                    save_dir = GPS_DATA_DIR
                    filename = f"{sender}_{timestamp}_gps.json"
                elif packet_type in [MSG_TYPE_BATTERY, "battery"]:
                    save_dir = BATTERY_DATA_DIR
                    filename = f"{sender}_{timestamp}_battery.json"
                else:
                    save_dir = RECEIVED_DATA_DIR / "payload"
                    filename = f"{sender}_{timestamp}_{packet_type}.json"
            else:
                save_dir = RECEIVED_DATA_DIR / "payload"
                filename = f"{sender}_{timestamp}_data.json"
        else:
            _type_to_info = {
                "fish_detection": (FISH_DATA_DIR, "fish"),
                "sonar_detection": (SONAR_DATA_DIR, "sonar"),
                "gps": (GPS_DATA_DIR, "gps"),
                "battery": (BATTERY_DATA_DIR, "battery"),
                "command_status": (COMMAND_RESULTS_DIR / "command_status", "cmd_status"),
                "linux_command": (COMMAND_RESULTS_DIR / "linux_commands", "linux_cmd"),
            }
            if data_type in _type_to_info:
                save_dir, suffix = _type_to_info[data_type]
                filename = f"{sender}_{timestamp}_{suffix}.json"
            else:
                save_dir = RECEIVED_DATA_DIR / "payload"
                filename = f"{sender}_{timestamp}_data.json"
        
        if save_dir is None or filename is None:
            logger.error(f"[SAVE] [ERROR] Failed to determine save location for {data_type} from {sender}")
            return False
        
        try:
            save_dir.mkdir(parents=True, exist_ok=True)
        except Exception as e:
            logger.error(f"[SAVE] [ERROR] Failed to create directory {save_dir}: {e}")
            return False
        
        if isinstance(data, dict):
            data_to_save = data.copy()
            data_to_save["_metadata"] = {
                "received_from": sender,
                "received_at": time.time(),
                "received_at_readable": datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),
                "data_type": data_type,
                "saved_to": str(save_dir / filename),
                "categorization_method": "structural",
                "base_station": CODENAME
            }
        else:
            data_to_save = data
        
        filepath = save_dir / filename
        logger.info(f"[SAVE] Writing to: {filepath}")
        success = save_json_data(data_to_save, filepath, add_timestamp=True)
        
        if success:
            if filepath.exists():
                file_size = filepath.stat().st_size
                logger.info(f"[SAVE] [OK] Successfully saved {data_type} data ({file_size} bytes)")
                
                if state:
                    state.add_to_cache(data_type, data_to_save if isinstance(data_to_save, dict) else {"data": data_to_save})
                
                return True
            else:
                logger.error(f"[SAVE] [ERROR] File not found after save: {filepath}")
                return False
        else:
            logger.error(f"[SAVE] [ERROR] save_json_data returned False for {filename}")
            return False
        
    except Exception as e:
        logger.error(f"[SAVE] [ERROR] Exception in save_received_data: {e}")
        import traceback
        logger.error(traceback.format_exc())
        return False

def validate_data_directories():
    """Validate all data directories exist and are writable"""
    directories = [
        ("Received Data", RECEIVED_DATA_DIR),
        ("Received Data - Payload", RECEIVED_DATA_DIR / "payload"),
        ("Fish Data", FISH_DATA_DIR),
        ("Sonar Data", SONAR_DATA_DIR),
        ("GPS Data", GPS_DATA_DIR),
        ("Battery Data", BATTERY_DATA_DIR),
        ("Command Results", COMMAND_RESULTS_DIR),
        ("Command Results - Status", COMMAND_RESULTS_DIR / "command_status"),
        ("Command Results - Linux", COMMAND_RESULTS_DIR / "linux_commands"),
        ("Command Results - Scheduled", COMMAND_RESULTS_DIR / "scheduled_results"),
    ]
    
    logger.info("="*60)
    logger.info("VALIDATING DATA DIRECTORIES")
    logger.info("="*60)
    
    all_valid = True
    for name, directory in directories:
        try:
            directory.mkdir(parents=True, exist_ok=True)
            test_file = directory / ".write_test"
            with open(test_file, 'w', encoding='utf-8') as f:
                f.write("test")
            test_file.unlink()
            logger.info(f"[OK] {name}: {directory}")
        except Exception as e:
            logger.error(f"[ERROR] {name}: {directory}")
            logger.error(f"   Error: {e}")
            all_valid = False
    
    logger.info("="*60)
    if all_valid:
        logger.info("[OK] All data directories validated successfully")
    else:
        logger.error("[ERROR] Some data directories failed validation")
    logger.info("="*60)
    
    return all_valid

def process_message(state: NetworkState, lora_controller, 
                   message: str, parse_depth: int = 0, scheduler=None):
    """Parse and process received messages with optimized lookup path"""
    if parse_depth > 5:
        logger.error("[X] Max parse depth exceeded - possible recursion")
        return
    
    try:
        packet = json.loads(message)
        
        if not isinstance(packet, dict):
            logger.error(f"[X] Invalid packet format: expected dict, got {type(packet).__name__}")
            return
        
        sender = packet.get("from", "Unknown")
        msg_id = packet.get("msg_id")
        cmd_type = packet.get("type")
        via = packet.get("via", [])
        rssi = packet.get("rssi")
        
        state.stats["packets_received"] += 1
        
        hops = len(via) if via else 0
        is_direct = len(via) == 0
        state.update_neighbor(sender, hops=hops, direct=is_direct, rssi=rssi)

        if cmd_type == getattr(config, "MSG_TYPE_RTS", "rts"):
            res_sec = packet.get("res_sec", 5.0)
            parent_id = packet.get("parent_id")
            logger.info(f"RTS received from {sender} for parent {parent_id}. Sending CTS broadcast...")
            import random
            time.sleep(random.uniform(0.02, 0.08))
            with state.transmission_lock:
                cts = {
                    "type": getattr(config, "MSG_TYPE_CTS", "cts"),
                    "to": "ALL",
                    "from": CODENAME,
                    "rts_sender": sender,
                    "parent_id": parent_id,
                    "res_sec": res_sec,
                    "timestamp": time.time()
                }
                lora_controller.send_packet(cts)
            return

        elif cmd_type == getattr(config, "MSG_TYPE_CTS", "cts"):
            rts_sender = packet.get("rts_sender")
            res_sec = packet.get("res_sec", 5.0)
            if rts_sender != CODENAME:
                logger.info(f"CTS heard from {sender} (for {rts_sender}). Setting BASE NAV reservation for {res_sec:.1f}s")
                state.set_nav_reservation(res_sec)
            return
        
        if cmd_type == MSG_TYPE_CHUNK:

            if scheduler:
                scheduler.tx_queue.mark_reception('chunk')
            
            parent_id = packet.get("parent_id")
            seq = packet.get("seq")
            total = packet.get("total")
            
            state.mark_chunk_received(sender)
            
            if state.is_duplicate(sender, msg_id, parent_id=parent_id, seq=seq):
                logger.debug(f"Duplicate chunk from {sender}")
                return
            
            logger.info(f"[-] Received chunk {seq+1}/{total} from {sender}")
            
            reassembled = reassemble_chunks(state, sender, packet, lora_controller)
            if reassembled:
                logger.info(f"Reassembled complete transmission from {sender}")
                
                actual_data = reassembled
                if isinstance(reassembled, dict) and reassembled.get("type") == "reassembled_data":
                    actual_data = reassembled.get("payload", reassembled)
                    logger.info("[-] Unwrapped reassembled_data payload")
                
                is_fish_data = False
                is_sonar_data = False
                is_linux_result = False
                
                if isinstance(actual_data, dict):
                    if "fish_species" in actual_data or "species" in actual_data or "yolo" in actual_data:
                        is_fish_data = True
                    elif "sonar" in actual_data or "distance" in actual_data or "depth" in actual_data:
                        is_sonar_data = True
                    elif "command" in actual_data or "exit_code" in actual_data or "output" in actual_data:
                        is_linux_result = True
                elif isinstance(actual_data, list):
                    if actual_data and isinstance(actual_data[0], dict):
                        first = actual_data[0]
                        if "fish_species" in first or "species" in first or "yolo" in first:
                            is_fish_data = True
                        elif "sonar" in first or "distance" in first or "depth" in first:
                            is_sonar_data = True
                
                if is_fish_data:
                    logger.info(f"Identified as fish detection data from {sender}")
                    save_received_data(actual_data, sender, "fish_detection", state)
                elif is_sonar_data:
                    logger.info(f"Identified as sonar detection data from {sender}")
                    save_received_data(actual_data, sender, "sonar_detection", state)
                elif is_linux_result:
                    logger.info(f"Identified as Linux command result from {sender}")
                    command_id = actual_data.get("command_id")
                    if command_id:
                        exit_code = actual_data.get("exit_code", 0)
                        output = actual_data.get("output", "") or actual_data.get("error", "")
                        feedback_type = "result" if "output" in actual_data else "error"
                        state.update_linux_command_status(command_id, exit_code, feedback_type, output)
                    save_received_data(actual_data, sender, "linux_command", state)
                else:
                    process_message(state, lora_controller, json.dumps(reassembled), parse_depth + 1, scheduler)
            return
        
        elif cmd_type == MSG_TYPE_ACK:
            ack_msg_id = packet.get("ack_msg_id")
            logger.info(f"ACK from {sender} for message {ack_msg_id}")
            return
        
        if msg_id and state.is_duplicate(sender, msg_id):
            logger.debug(f"Duplicate message {msg_id} from {sender}")
            return
        
        if cmd_type == MSG_TYPE_CMD_ACK:
            ack_msg_id = packet.get("ack_msg_id")
            logger.info(f"Command ACK from {sender} for {ack_msg_id}")
            state.update_command_ack(ack_msg_id)
            state.update_linux_command_ack(ack_msg_id)
            return
        
        elif cmd_type == MSG_TYPE_CMD_STATUS:
            if scheduler:
                scheduler.tx_queue.mark_reception('data')
            
            command_id = packet.get("command_id")
            script = packet.get("script")
            command_text = packet.get("command")
            exit_code = packet.get("exit_code", -1)
            feedback_type = packet.get("feedback_type", "unknown")
            message_text = packet.get("message", "")
            
            if script:
                logger.info(f"Command status from {sender}: {script} - {feedback_type}")
                status = "FAILED" if feedback_type == "error" else ("COMPLETED" if feedback_type in ["result", "status"] else feedback_type.upper())
                state.update_command_status(command_id, script, status, exit_code)
            elif command_text:
                logger.info(f"Linux command status from {sender}: {feedback_type}")
                state.update_linux_command_status(command_id, exit_code, feedback_type, message_text)
            
            status_data = {
                "command_id": command_id,
                "sender": sender,
                "script": script,
                "command": command_text,
                "exit_code": exit_code,
                "feedback_type": feedback_type,
                "message": message_text,
                "timestamp": packet.get("timestamp")
            }
            save_received_data(status_data, sender, "command_status", state)
        
        elif cmd_type == MSG_TYPE_DATA:
            if scheduler:
                scheduler.tx_queue.mark_reception('data')
            
            logger.info(f"Data from {sender}")
            import random
            jitter = random.uniform(getattr(config, "ACK_JITTER_MIN", 0.05), getattr(config, "ACK_JITTER_MAX", 0.35))
            time.sleep(jitter)
            
            with state.transmission_lock:

                ack = {
                    "type": MSG_TYPE_ACK,
                    "to": sender,
                    "from": CODENAME,
                    "ack_msg_id": msg_id,
                    "timestamp": time.time()
                }
                success, ack_id = lora_controller.send_packet(ack)
                if success:
                    logger.debug(f"Sent ACK for {msg_id}")
                else:
                    logger.error(f"[X] Failed to send ACK for {msg_id}")
            
            payload = packet.get("payload", packet)
            actual_data_type = "data"
            if isinstance(payload, dict):
                if "species" in payload or "fish_species" in payload or "yolo" in payload:
                    actual_data_type = "fish_detection"
                elif "sonar" in payload or "distance" in payload:
                    actual_data_type = "sonar_detection"
            
            save_received_data(payload, sender, actual_data_type, state)
        
        elif cmd_type == MSG_TYPE_ALIVE:
            logger.info(f"Alive ping from {sender}")
        
        elif cmd_type == MSG_TYPE_ALERT:
            alert_msg = packet.get("message", "")
            logger.warning(f"[ALERT] ALERT from {sender}: {alert_msg}")
        
        elif cmd_type == MSG_TYPE_BATTERY:
            if scheduler:
                scheduler.tx_queue.mark_reception('data')
            logger.info(f"Battery data from {sender}")
            save_received_data(packet, sender, "battery", state)
        
        elif cmd_type == MSG_TYPE_GPS or cmd_type == "gps":
            if scheduler:
                scheduler.tx_queue.mark_reception('data')
            logger.info(f"GPS data from {sender}")
            save_received_data(packet, sender, "gps", state)
        
    except json.JSONDecodeError as e:
        logger.error(f"[X] JSON parse error: {e}")
    except Exception as e:
        logger.error(f"[X] Message processing error: {e}")
        import traceback
        logger.error(traceback.format_exc())

def reassemble_chunks(state: NetworkState, sender: str, 
                     packet: Dict[str, Any], lora_controller=None) -> Optional[Dict[str, Any]]:
    """Reassemble chunked packets into original JSON object with Selective NACK recovery."""
    seq = packet.get("seq")
    total = packet.get("total")
    parent_id = packet.get("parent_id")
    checksum = packet.get("checksum")
    compressed = packet.get("compressed", False)
    is_b64 = packet.get("b64", True)
    data = packet.get("data")
    
    if None in (seq, total, parent_id, data, checksum):
        logger.error(f"[X] Invalid chunk packet from {sender}: missing fields")
        return None
    
    if not isinstance(seq, int) or not isinstance(total, int):
        logger.error(f"[X] Invalid chunk fields from {sender}: seq={seq}, total={total}")
        return None
    
    if total <= 0:
        logger.error(f"[X] Invalid chunk total={total} from {sender}")
        return None
    
    if seq < 0 or seq >= total:
        logger.error(f"[X] Invalid chunk index {seq}/{total} from {sender}")
        return None
    
    key = f"{sender}_{parent_id}"
    
    try:
        if is_b64:
            data_bytes = base64.b64decode(data)
        else:
            data_bytes = data if isinstance(data, bytes) else data.encode()
    except Exception as e:
        logger.error(f"[X] Base64 decode error for chunk {seq} from {sender}: {e}")
        return None
    
    chunk_crc = packet.get("crc")
    if chunk_crc is not None:
        computed_crc = zlib.crc32(data_bytes) & 0xFFFFFFFF
        if computed_crc != chunk_crc:
            logger.error(f"[X] Per-chunk CRC32 mismatch for chunk {seq} from {sender}: expected {chunk_crc}, got {computed_crc}")
            return None
    
    nack_to_send = None
    is_incomplete = False
    
    with state.chunk_lock:
        if key not in state.chunk_buffer:
            if len(state.chunk_buffer) >= MAX_CONCURRENT_CHUNK_SESSIONS:
                sender_counts = {}
                for k, buf in state.chunk_buffer.items():
                    s = buf.get("sender", "UNKNOWN")
                    sender_counts[s] = sender_counts.get(s, 0) + 1
                max_sender = max(sender_counts, key=sender_counts.get)
                if sender_counts[max_sender] > 1:
                    candidates = [k for k, buf in state.chunk_buffer.items() if buf.get("sender") == max_sender]
                    oldest = min(candidates, key=lambda k: state.chunk_buffer[k]["last_seen"])
                else:
                    oldest = min(state.chunk_buffer, key=lambda k: state.chunk_buffer[k]["last_seen"])
                del state.chunk_buffer[oldest]
                logger.warning(f"[WARN] Chunk buffer full — evicted session {oldest} (fair-share policy)")
            state.chunk_buffer[key] = {
                "chunks": {},
                "checksum": checksum,
                "total": total,
                "compressed": compressed,
                "b64": is_b64,
                "last_seen": time.time(),
                "sender": sender,
                "nack_attempts": 0,
                "last_nack_time": time.time()
            }
        
        buffer = state.chunk_buffer[key]
        buffer["last_seen"] = time.time()
        buffer["chunks"][seq] = data_bytes
        
        if len(buffer["chunks"]) < total:
            is_incomplete = True
            logger.info(f"Chunk {seq+1}/{total} from {sender} (have {len(buffer['chunks'])}/{total})")
            
            curr_time = time.time()
            is_last_chunk_index = (seq == total - 1)
            max_seq = max(buffer["chunks"].keys())
            has_gap_below_max = max_seq > (len(buffer["chunks"]) - 1)
            time_since_nack = curr_time - buffer["last_nack_time"]
            
            if (is_last_chunk_index or has_gap_below_max or time_since_nack > 2.0) \
                    and buffer["nack_attempts"] < MAX_CHUNK_RECOVERY_ATTEMPTS:
                if is_last_chunk_index or time_since_nack > 2.0:
                    missing_seqs = [i for i in range(total) if i not in buffer["chunks"]]
                else:
                    missing_seqs = [i for i in range(max_seq) if i not in buffer["chunks"]]
                    
                if missing_seqs and lora_controller:
                    buffer["nack_attempts"] += 1
                    buffer["last_nack_time"] = curr_time
                    nack_to_send = {
                        "from": CODENAME,
                        "msg_id": generate_msg_id(),
                        "type": MSG_TYPE_CHUNK_NACK,
                        "to": sender,
                        "parent_id": parent_id,
                        "missing_seqs": missing_seqs,
                        "ttl": DEFAULT_TTL,
                        "timestamp": curr_time,
                        "_attempt": buffer["nack_attempts"]
                    }
    
    if nack_to_send is not None:
        try:
            with state.transmission_lock:
                lora_controller.send_packet(nack_to_send)
            logger.warning(
                f"[WARN] Sent CHUNK_NACK to {sender} for parent {parent_id}, "
                f"requesting missing chunks: {nack_to_send['missing_seqs']} "
                f"(attempt {nack_to_send['_attempt']}/{MAX_CHUNK_RECOVERY_ATTEMPTS})"
            )
        except Exception as e:
            logger.error(f"[X] Failed to send CHUNK_NACK to {sender}: {e}")
    
    if is_incomplete:
        return None
    
    with state.chunk_lock:
        buffer = state.chunk_buffer.get(key)
        if not buffer:
            return None
        
        missing_chunks = [i for i in range(total) if i not in buffer["chunks"]]
        if missing_chunks:
            logger.error(f"[X] Missing chunks {missing_chunks} from {sender} (have {len(buffer['chunks'])}/{total})")
            return None
        
        try:
            full_bytes = b''.join(buffer["chunks"][i] for i in range(total))
        except KeyError as e:
            logger.error(f"[X] Missing chunk {e} from {sender} during assembly")
            del state.chunk_buffer[key]
            return None
        
        actual_checksum = hashlib.md5(full_bytes).hexdigest()[:8]
        if actual_checksum != checksum:
            logger.error(
                f"[X] Checksum mismatch from {sender}: "
                f"expected {checksum}, got {actual_checksum}"
            )
            del state.chunk_buffer[key]
            return None
        
        try:
            if compressed:
                if cbor2 is None:
                    logger.error(f"[X] cbor2 module not installed for compressed payload from {sender}")
                    del state.chunk_buffer[key]
                    return None
                json_obj = cbor2.loads(zlib.decompress(full_bytes))
            else:
                json_obj = json.loads(full_bytes.decode('utf-8'))
        except Exception as e:
            logger.error(f"[X] Decode error from {sender}: {e}")
            del state.chunk_buffer[key]
            return None
        
        del state.chunk_buffer[key]
        state.stats["chunks_reassembled"] += 1
        logger.info(f"Reassembled {total} chunks from {sender} ({len(full_bytes)} bytes)")
    
    if lora_controller:
        try:
            ack_packet = {
                "from": CODENAME,
                "msg_id": generate_msg_id(),
                "type": MSG_TYPE_CHUNK_ACK,
                "to": sender,
                "parent_id": parent_id,
                "ttl": DEFAULT_TTL,
                "timestamp": time.time()
            }
            with state.transmission_lock:
                lora_controller.send_packet(ack_packet)
            logger.info(f"Sent CHUNK_ACK confirmation to {sender} for {parent_id}")
        except Exception as e:
            logger.debug(f"[!] Could not send CHUNK_ACK: {e}")
    
    if isinstance(json_obj, list):
        return {
            "type": "reassembled_data",
            "from": sender,
            "payload": json_obj,
            "timestamp": time.time()
        }
    
    return json_obj

def send_discovery_ping(lora_controller, state: Optional[NetworkState] = None):
    """Send discovery ping to all nodes"""
    if state:
        if state.is_receiving_chunks():
            logger.debug("Skipping discovery ping - receiving chunks")
            return

        if state.transmission_lock.locked():
            logger.debug("Skipping discovery ping - transmission lock active")
            return

    ping = {
        "type": MSG_TYPE_PING,
        "target": "ALL",
        "to": "ALL",
        "from": CODENAME,
        "timestamp": time.time()
    }

    lock_context = state.transmission_lock if state else nullcontext()
    
    with lock_context:
        if not lora_controller.set_tx_mode():
            logger.error("[X] Discovery ping aborted - TX mode failed")
            return

        success, _ = lora_controller.send_packet(ping)
        lora_controller.set_rx_mode()

        if success:
            logger.info("Discovery ping sent to all nodes")
            if state:
                state.stats["packets_sent"] += 1
        else:
            logger.error("[X] Discovery ping failed")

def send_command_to_buoy(state: NetworkState, lora_controller, target: str, 
                        scripts: List[str], args_dict: Dict[str, List[str]]) -> str:
    """Send command to BUOY node"""
    script_field = scripts[0] if len(scripts) == 1 else scripts
    
    command_packet = {
        "type": MSG_TYPE_COMMAND,
        "to": target,
        "from": CODENAME,
        "script": script_field,
        "args": args_dict,
        "timestamp": time.time()
    }
    
    with state.transmission_lock:
        if not lora_controller.set_tx_mode():
            logger.error(f"[X] Failed to set TX mode for command to {target}")
            return ""
        
        success, command_id = lora_controller.send_packet(command_packet)
        lora_controller.set_rx_mode()
    
    if success:
        state.track_command(command_id, target, scripts)
        state.stats["packets_sent"] += 1
        logger.info(f"Command {command_id} sent to {target}: {scripts}")
        return command_id
    else:
        logger.error(f"[X] Failed to send command to {target}")
        return ""

def send_linux_command_to_buoy(state: NetworkState, lora_controller, 
                               target: str, command: str) -> str:
    """Send Linux command to BUOY node"""
    linux_cmd_packet = {
        "type": "linux_cmd",
        "to": target,
        "from": CODENAME,
        "command": command,
        "timestamp": time.time()
    }
    
    with state.transmission_lock:
        if not lora_controller.set_tx_mode():
            logger.error(f"[X] Failed to set TX mode for Linux command to {target}")
            return ""
        
        success, command_id = lora_controller.send_packet(linux_cmd_packet)
        lora_controller.set_rx_mode()
    
    if success:
        state.track_linux_command(command_id, target, command)
        state.stats["packets_sent"] += 1
        logger.info(f"Linux command {command_id} sent to {target}: {command}")
        return command_id
    else:
        logger.error(f"[X] Failed to send Linux command to {target}")
        return ""
