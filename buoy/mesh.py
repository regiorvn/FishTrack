import time
import random
import json
import hashlib
import uuid
import base64
try:
    import cbor2
except ImportError:
    cbor2 = None
import zlib
import os
import threading
from collections import deque, OrderedDict
import config

class MeshNetwork:
    """
    Manages multi-hop routing, neighbor discovery, alive status checks,
    packet deduplication, and chunked packet reassembly.
    Optimized for thread safety, memory efficiency, and O(1) LRU deduplication.
    """
    
    def __init__(self):
        self.neighbor_list = {}
        self.seen_messages = OrderedDict()
        self.chunk_buffer = {}
        self.receiving_chunks = {}
        self.pending_acks = {}
        self.json_send_queue = deque()
        
        self.neighbor_lock = threading.Lock()
        self.seen_lock = threading.Lock()
        self.chunk_lock = threading.Lock()
        self.chunk_reception_lock = threading.Lock()
        self.ack_lock = threading.Lock()
        self.queue_lock = threading.Lock()

    def is_receiving_chunks(self):
        """
        Check if actively receiving chunks from any node.
        Prevents alive pings during chunk reception.
        """
        current_time = time.time()
        with self.chunk_reception_lock:
            expired = [sender for sender, last_time in self.receiving_chunks.items()
                      if current_time - last_time > 5.0]
            for sender in expired:
                del self.receiving_chunks[sender]
            
            return len(self.receiving_chunks) > 0

    def mark_chunk_received(self, sender):
        """Mark that we just received a chunk from a sender"""
        with self.chunk_reception_lock:
            self.receiving_chunks[sender] = time.time()
            config.logger.debug(f"Marked chunk reception from {sender}")

    def reassemble_chunks(self, sender, packet, lora_controller=None):
        """
        Reassemble chunked packets into original JSON object.
        Includes Selective NACK recovery for missing chunks.
        Thread-safe implementation with validation.
        """
        seq = packet.get("seq")
        total = packet.get("total")
        parent_id = packet.get("parent_id")
        checksum = packet.get("checksum")
        compressed = packet.get("compressed", False)
        is_b64 = packet.get("b64", True)
        data = packet.get("data")
        
        if None in (seq, total, parent_id, data, checksum):
            config.logger.error(f"[X] Invalid chunk packet from {sender}: missing fields")
            return None
        
        if not isinstance(seq, int) or not isinstance(total, int):
            config.logger.error(f"[X] Invalid chunk fields from {sender}: seq={seq}, total={total}")
            return None
        
        if total <= 0:
            config.logger.error(f"[X] Invalid chunk total={total} from {sender}")
            return None
        
        if seq < 0 or seq >= total:
            config.logger.error(f"[X] Invalid chunk index {seq}/{total} from {sender}")
            return None
        
        key = f"{sender}_{parent_id}"
        
        try:
            if is_b64:
                data_bytes = base64.b64decode(data)
            else:
                data_bytes = data if isinstance(data, bytes) else data.encode()
        except Exception as e:
            config.logger.error(f"[X] Base64 decode error for chunk {seq} from {sender}: {e}")
            return None
        
        chunk_crc = packet.get("crc")
        if chunk_crc is not None:
            computed_crc = zlib.crc32(data_bytes) & 0xFFFFFFFF
            if computed_crc != chunk_crc:
                config.logger.error(f"[X] Per-chunk CRC32 mismatch for chunk {seq} from {sender}: expected {chunk_crc}, got {computed_crc}")
                return None
        
        nack_to_send = None
        is_incomplete = False
        
        with self.chunk_lock:
            if key not in self.chunk_buffer:
                if len(self.chunk_buffer) >= config.MAX_CONCURRENT_CHUNK_SESSIONS:
                    sender_counts = {}
                    for k, buf in self.chunk_buffer.items():
                        s = buf.get("sender", "UNKNOWN")
                        sender_counts[s] = sender_counts.get(s, 0) + 1
                    max_sender = max(sender_counts, key=sender_counts.get)
                    if sender_counts[max_sender] > 1:
                        candidates = [k for k, buf in self.chunk_buffer.items() if buf.get("sender") == max_sender]
                        oldest = min(candidates, key=lambda k: self.chunk_buffer[k]["last_seen"])
                    else:
                        oldest = min(self.chunk_buffer, key=lambda k: self.chunk_buffer[k]["last_seen"])
                    del self.chunk_buffer[oldest]
                    config.logger.warning(f"[WARN] Chunk buffer full — evicted session {oldest} (fair-share policy)")
                self.chunk_buffer[key] = {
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
            
            buffer = self.chunk_buffer[key]
            buffer["last_seen"] = time.time()
            buffer["chunks"][seq] = data_bytes
            
            if len(buffer["chunks"]) < total:
                is_incomplete = True
                config.logger.info(f"Chunk {seq+1}/{total} from {sender} (have {len(buffer['chunks'])}/{total})")
                
                curr_time = time.time()
                is_last_chunk_index = (seq == total - 1)
                max_seq = max(buffer["chunks"].keys())
                has_gap_below_max = max_seq > (len(buffer["chunks"]) - 1)
                time_since_nack = curr_time - buffer["last_nack_time"]
                
                if (is_last_chunk_index or has_gap_below_max or time_since_nack > 2.0) \
                        and buffer["nack_attempts"] < config.MAX_CHUNK_RECOVERY_ATTEMPTS:
                    if is_last_chunk_index or time_since_nack > 2.0:
                        missing_seqs = [i for i in range(total) if i not in buffer["chunks"]]
                    else:
                        missing_seqs = [i for i in range(max_seq) if i not in buffer["chunks"]]
                        
                    if missing_seqs and lora_controller:
                        buffer["nack_attempts"] += 1
                        buffer["last_nack_time"] = curr_time
                        nack_to_send = {
                            "from": config.CODENAME,
                            "msg_id": str(uuid.uuid4())[:8],
                            "type": config.MSG_TYPE_CHUNK_NACK,
                            "to": sender,
                            "parent_id": parent_id,
                            "missing_seqs": missing_seqs,
                            "ttl": config.DEFAULT_TTL,
                            "timestamp": curr_time,
                            "_attempt": buffer["nack_attempts"]
                        }
        
        if nack_to_send is not None:
            try:
                with lora_controller.transmission_lock:
                    lora_controller.send_packet(nack_to_send)
                config.logger.warning(
                    f"[WARN] Sent CHUNK_NACK to {sender} for parent {parent_id}, "
                    f"requesting missing chunks: {nack_to_send['missing_seqs']} "
                    f"(attempt {nack_to_send['_attempt']}/{config.MAX_CHUNK_RECOVERY_ATTEMPTS})"
                )
            except Exception as e:
                config.logger.error(f"[X] Failed to send CHUNK_NACK to {sender}: {e}")
        
        if is_incomplete:
            return None
            
        with self.chunk_lock:
            buffer = self.chunk_buffer.get(key)
            if not buffer: return None
            
            missing_chunks = [i for i in range(total) if i not in buffer["chunks"]]
            if missing_chunks:
                config.logger.error(f"[X] Missing chunks {missing_chunks} from {sender} (have {len(buffer['chunks'])}/{total})")
                return None
            
            try:
                full_bytes = b''.join(buffer["chunks"][i] for i in range(total))
            except KeyError as e:
                config.logger.error(f"[X] Missing chunk {e} from {sender} during assembly")
                del self.chunk_buffer[key]
                return None
            
            actual_checksum = hashlib.md5(full_bytes).hexdigest()[:8]
            if actual_checksum != checksum:
                config.logger.error(
                    f"[X] Checksum mismatch from {sender}: "
                    f"expected {checksum}, got {actual_checksum}"
                )
                del self.chunk_buffer[key]
                return None
            
            try:
                if compressed:
                    if cbor2 is None:
                        config.logger.error(f"[X] cbor2 module not installed for compressed payload from {sender}")
                        del self.chunk_buffer[key]
                        return None
                    json_obj = cbor2.loads(zlib.decompress(full_bytes))
                else:
                    json_obj = json.loads(full_bytes.decode('utf-8'))
            except Exception as e:
                config.logger.error(f"[X] Decode error from {sender}: {e}")
                del self.chunk_buffer[key]
                return None
            
            del self.chunk_buffer[key]
            config.stats["chunks_reassembled"] += 1
            config.logger.info(f"Reassembled {total} chunks from {sender} ({len(full_bytes)} bytes)")
            
        if lora_controller:
            try:
                ack_packet = {
                    "from": config.CODENAME,
                    "msg_id": str(uuid.uuid4())[:8],
                    "type": config.MSG_TYPE_CHUNK_ACK,
                    "to": sender,
                    "parent_id": parent_id,
                    "ttl": config.DEFAULT_TTL,
                    "timestamp": time.time()
                }
                with lora_controller.transmission_lock:
                    lora_controller.send_packet(ack_packet)
                config.logger.info(f"Sent CHUNK_ACK confirmation to {sender} for {parent_id}")
            except Exception as e:
                config.logger.debug(f"[!] Could not send CHUNK_ACK: {e}")
            
        return json_obj

    def is_duplicate(self, sender, msg_id, parent_id=None, seq=None):
        """
        Check if message has been seen before.
        Uses O(1) OrderedDict LRU structure with strict capacity enforcement and zero memory leaks.
        """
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
                    config.stats["duplicates_dropped"] += 1
                    return True
                else:
                    del self.seen_messages[key]
            
            self.seen_messages[key] = current_time
            self.seen_messages.move_to_end(key)
            
            if len(self.seen_messages) > config.MAX_SEEN_MESSAGES:
                self.seen_messages.popitem(last=False)
        
        return False

    def update_neighbor(self, sender, hops=None, direct=False, rssi=None):
        """Update neighbor information with hop count and direct/indirect status (Thread-safe)"""
        current_time = time.time()
        
        with self.neighbor_lock:
            if sender not in self.neighbor_list:
                self.neighbor_list[sender] = {
                    "last_seen": current_time,
                    "last_direct": None,
                    "hops": hops if hops is not None else 999,
                    "rssi": rssi
                }
            
            self.neighbor_list[sender]["last_seen"] = current_time
            
            if direct:
                self.neighbor_list[sender]["last_direct"] = current_time
                self.neighbor_list[sender]["hops"] = 0
            elif hops is not None:
                if hops < self.neighbor_list[sender]["hops"]:
                    self.neighbor_list[sender]["hops"] = hops
            
            if rssi is not None:
                self.neighbor_list[sender]["rssi"] = rssi

    def forward_packet(self, packet, lora_controller):
        """Forward a packet to the next hop (multi-hop relay)"""
        if packet.get("ttl", 0) <= 0:
            config.logger.debug(f"TTL expired for packet {packet.get('msg_id')}")
            return False
        
        via = packet.get("via", [])
        if config.CODENAME in via:
            config.logger.warning(f"Routing loop detected for packet {packet.get('msg_id')}")
            return False
        
        max_via_length = 2 if packet.get("type") == config.MSG_TYPE_CHUNK else 5
        
        if len(via) >= max_via_length:
            config.logger.warning(f"Via array too long ({len(via)} hops) for packet {packet.get('msg_id')}, dropping")
            return False
        
        attempt = packet.get("_fwd_attempt", 0) + 1
        with self.neighbor_lock:
            neighbor_count = max(1, len(self.neighbor_list))
        jitter_base_max = min(config.FORWARD_JITTER_MAX * (1 + 0.1 * neighbor_count), 1.0)
        jitter = random.uniform(config.FORWARD_JITTER_MIN, min(jitter_base_max * (2 ** (attempt - 1)), 2.0))
        time.sleep(jitter)
        
        packet = dict(packet)
        packet["_fwd_attempt"] = attempt
        packet["ttl"] -= 1
        packet["via"] = via + [config.CODENAME]
        hops = len(packet["via"]) + 1
        packet["hops"] = hops
        
        config.logger.info(f"↻ Forwarding packet {packet.get('msg_id')} from {packet.get('from')} (TTL={packet['ttl']}, hops={hops})")
        
        json_str = json.dumps(packet, separators=(',', ':'))
        
        with lora_controller.transmission_lock:
            success = lora_controller.send_message(json_str)
        
        if success:
            config.stats["packets_forwarded"] += 1
        
        return success

    def send_json_files(self):
        """Check for new JSON files to send and add to queue (Thread-safe)"""
        files_to_check = [
            ("sonar", config.SONAR_RESULTS),
            ("fish", config.FISH_RESULTS),
            ("gps", config.GPS_DATA_RESULTS)
        ]
        
        for file_type, file_path in files_to_check:
            if os.path.exists(file_path):
                try:
                    with open(file_path, 'r', encoding='utf-8') as f:
                        payload = json.load(f)
                    
                    with self.queue_lock:
                        if not any(fp == file_path for _, fp, _ in self.json_send_queue):
                            if len(self.json_send_queue) >= config.MAX_SEND_QUEUE_SIZE:
                                config.logger.warning(f"[WARN] Send queue full ({config.MAX_SEND_QUEUE_SIZE}), dropping oldest entry")
                                self.json_send_queue.popleft()
                            
                            self.json_send_queue.append((file_type, file_path, payload))
                            config.logger.info(f"Queued {file_type} data for sending (queue size: {len(self.json_send_queue)})")
                except Exception as e:
                    config.logger.error(f"[X] Failed to read {file_path}: {e}")

    def process_json_send_queue(self, lora_controller):
        """Send the next JSON file in the queue if no pending ACKs (Thread-safe)"""
        with self.ack_lock:
            with self.queue_lock:
                if not self.json_send_queue or self.pending_acks:
                    return
                item = self.json_send_queue.popleft()
        
        file_type, file_path, payload = item
        result = lora_controller.send_json(payload, to=config.BASE_NODE, require_ack=True)
        
        if isinstance(result, tuple):
            msg_id, packets = result
            if msg_id:
                config.logger.info(f"Sent {file_type} data successfully")
                try:
                    if os.path.exists(file_path):
                        os.remove(file_path)
                        config.logger.debug(f"Deleted {file_path} after successful transmission")
                except Exception as e:
                    config.logger.warning(f"[WARN] Failed to delete {file_path}: {e}")
            else:
                config.logger.error(f"[X] Failed to send {file_type} data, will retry")
                with self.queue_lock:
                    if len(self.json_send_queue) < config.MAX_SEND_QUEUE_SIZE:
                        self.json_send_queue.append((file_type, file_path, payload))
        elif result:
            config.logger.info(f"Sent {file_type} data successfully (chunked)")
            try:
                if os.path.exists(file_path):
                    os.remove(file_path)
                    config.logger.debug(f"Deleted {file_path} after successful transmission")
            except Exception as e:
                config.logger.warning(f"[WARN] Failed to delete {file_path}: {e}")
        else:
            config.logger.error(f"[X] Failed to send {file_type} data, will retry")
            with self.queue_lock:
                if len(self.json_send_queue) < config.MAX_SEND_QUEUE_SIZE:
                    self.json_send_queue.append((file_type, file_path, payload))

    def retry_pending_acks(self, lora_controller):
        """Retry sending files with exponential backoff (Thread-safe)"""
        current_time = time.time()
        to_retry = []
        
        with self.ack_lock:
            for msg_id, (timestamp, file_path, retry_count, payload) in list(self.pending_acks.items()):
                timeout = 30 * (2 ** retry_count)
                
                if current_time - timestamp > timeout:
                    if retry_count < 3:
                        to_retry.append((msg_id, file_path, retry_count, payload))
                        del self.pending_acks[msg_id]
                    else:
                        config.logger.error(f"[X] Max retries reached for {file_path}")
                        del self.pending_acks[msg_id]
        
        for msg_id, file_path, retry_count, payload in to_retry:
            config.logger.info(f"Retrying {file_path} (attempt {retry_count + 2}/4)")
            result = lora_controller.send_json(payload, to=config.BASE_NODE, require_ack=True)
            
            if isinstance(result, tuple):
                new_msg_id, _ = result
                if new_msg_id:
                    with self.ack_lock:
                        self.pending_acks[new_msg_id] = (time.time(), file_path, retry_count + 1, payload)
                    config.logger.info(f"Retry queued with msg_id {new_msg_id}")
                else:
                    config.logger.error(f"[X] Retry failed for {file_path}")
            elif result:
                config.logger.info(f"Retry succeeded for {file_path} (chunked, no ACK)")
            else:
                config.logger.error(f"[X] Retry failed for {file_path}")

    def cleanup_chunk_buffer(self, lora_controller=None):
        """Remove incomplete chunks that have timed out and send NACK for stalled sessions"""
        current_time = time.time()
        purged_count = 0
        total_chunks_lost = 0
        nacks_to_send = []
        
        with self.chunk_lock:
            to_delete = []
            for key, buffer in self.chunk_buffer.items():
                last_seen = buffer.get("last_seen", 0)
                time_idle = current_time - last_seen
                
                if time_idle > 1.5 and buffer.get("nack_attempts", 0) < config.MAX_CHUNK_RECOVERY_ATTEMPTS:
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
                                "from": config.CODENAME,
                                "msg_id": str(uuid.uuid4())[:8],
                                "type": config.MSG_TYPE_CHUNK_NACK,
                                "to": sender,
                                "parent_id": parent_id,
                                "missing_seqs": missing_seqs,
                                "ttl": config.DEFAULT_TTL,
                                "timestamp": current_time
                            }
                            nacks_to_send.append((sender, parent_id, missing_seqs, buffer["nack_attempts"], nack_packet))
                
                if time_idle > config.CHUNK_TIMEOUT:
                    to_delete.append(key)
                    chunks_received = len(buffer.get("chunks", {}))
                    total_expected = buffer.get("total", 0)
                    total_chunks_lost += (total_expected - chunks_received)
            
            for key in to_delete:
                del self.chunk_buffer[key]
                purged_count += 1
            
            if purged_count > 0:
                config.logger.warning(f"[WARN] Purged {purged_count} incomplete transmissions ({total_chunks_lost} chunks lost)")
        
        if lora_controller and nacks_to_send:
            for sender, parent_id, missing_seqs, attempt, nack_packet in nacks_to_send:
                try:
                    with lora_controller.transmission_lock:
                        lora_controller.send_packet(nack_packet)
                    config.logger.warning(f"[WARN] Sent CHUNK_NACK to {sender} for parent {parent_id}, requesting missing chunks: {missing_seqs} (attempt {attempt}/{config.MAX_CHUNK_RECOVERY_ATTEMPTS})")
                except Exception as e:
                    config.logger.error(f"[X] Failed to send CHUNK_NACK to {sender}: {e}")
        
        return purged_count

    def discover_neighbors(self, lora_controller):
        """Send ping to discover neighbors (BASE-driven only) - Uses transmission lock"""
        if config.CODENAME != config.BASE_NODE:
            return
        
        with lora_controller.transmission_lock:
            ping = {
                "from": config.CODENAME,
                "msg_id": str(uuid.uuid4())[:8],
                "type": config.MSG_TYPE_PING,
                "target": "ALL",
                "to": "ALL",
                "ttl": config.DEFAULT_TTL,
                "via": [],
                "timestamp": time.time()
            }
            lora_controller.send_packet(ping)
            config.logger.info("BASE neighbor discovery ping sent")

    def send_alive_ping(self, lora_controller):
        """Send alive ping from buoy to BASE - Uses transmission lock to prevent interference"""
        if config.CODENAME == config.BASE_NODE:
            return
        
        if self.is_receiving_chunks():
            config.logger.debug("Skipping alive ping - receiving chunks")
            return
        
        with lora_controller.transmission_lock:
            alive = {
                "from": config.CODENAME,
                "msg_id": str(uuid.uuid4())[:8],
                "type": config.MSG_TYPE_ALIVE,
                "to": config.BASE_NODE,
                "ttl": config.DEFAULT_TTL,
                "via": [],
                "timestamp": time.time()
            }
            lora_controller.send_packet(alive)
            config.logger.info("Alive ping sent to BASE")

    def cleanup_stale_neighbors(self):
        """Remove neighbors that haven't been seen recently (Thread-safe)"""
        current_time = time.time()
        with self.neighbor_lock:
            stale = [n for n, info in self.neighbor_list.items() 
                    if current_time - info["last_seen"] > config.NEIGHBOR_TIMEOUT]
            
            for n in stale:
                del self.neighbor_list[n]
                config.logger.warning(f"[WARN] Removed stale neighbor {n}")

    def print_neighbor_table(self):
        """Display current neighbor information with statistics (Thread-safe)"""
        with self.neighbor_lock:
            neighbors_snapshot = dict(self.neighbor_list)
            
        if not neighbors_snapshot:
            config.logger.info("Neighbor Table: (empty)")
            return
        
        config.logger.info("Neighbor Table:")
        current_time = time.time()
        direct_count = 0
        relay_count = 0
        
        for n, info in sorted(neighbors_snapshot.items()):
            last_seen = int(current_time - info["last_seen"])
            hops = info.get('hops', '?')
            rssi = info.get('rssi', 'N/A')
            is_direct = info.get("last_direct") is not None
            direct_indicator = "direct" if is_direct else "via relay"
            
            if is_direct:
                direct_count += 1
            else:
                relay_count += 1
            
            config.logger.info(f"  {n}: hops={hops}, last_seen={last_seen}s ago, rssi={rssi}, {direct_indicator}")
        
        config.logger.info(f"  Summary: {len(neighbors_snapshot)} total ({direct_count} direct, {relay_count} relayed)")

def send_command_status(lora_controller, sender, command_id, script_name, status, exit_code=0, message=""):
    """
    Send command status update to BASE station
    Compact packet format to stay under 255 byte LoRa limit
    """
    try:
        status_packet = {
            "from": config.CODENAME,
            "msg_id": str(uuid.uuid4())[:8],
            "type": config.MSG_TYPE_CMD_STATUS,
            "to": sender,
            "cmd_id": command_id,
            "script": script_name[:15],
            "status": status,
            "code": exit_code,
            "ttl": config.DEFAULT_TTL
        }
        
        if message and status == "error":
            status_packet["msg"] = message[:20]
        
        with lora_controller.transmission_lock:
            success = lora_controller.send_packet(status_packet)
        
        if success:
            config.logger.info(f"Sent {status} status for {script_name} to {sender}")
        else:
            config.logger.error(f"[X] Failed to send status for {script_name}")
        
        return success
    except Exception as e:
        config.logger.error(f"[X] Error sending command status: {e}")
        return False
