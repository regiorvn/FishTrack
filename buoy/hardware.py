import serial
import time
import json
import zlib
import base64
import hashlib
import uuid
import threading
from datetime import datetime
import config

try:
    import cbor2
except ImportError:
    cbor2 = None

try:
    import smbus
except ImportError:
    smbus = None

class LightRelayController:
    def __init__(self, port=config.LIGHT_PORT, baudrate=9600):
        self.ser = serial.Serial(port, baudrate, timeout=1)
        time.sleep(2)

    def red_on(self): 
        self._send("R1")
    
    def red_off(self): 
        self._send("R0")
    
    def green_on(self): 
        self._send("G1")
    
    def green_off(self): 
        self._send("G0")
    
    def yellow_on(self): 
        self._send("Y1")
    
    def yellow_off(self): 
        self._send("Y0")
    
    def blue_on(self): 
        self._send("B1")
    
    def blue_off(self): 
        self._send("B0")
    
    def all_on(self): 
        self._send("ALL1")
    
    def all_off(self): 
        self._send("ALL0")

    def _send(self, cmd):
        self.ser.write(f"{cmd}\n".encode())
        time.sleep(0.05)

    def creative_sequence(self, delay=0.5):
        """
        Creative LED sequence with thermal management.
        For 3W LEDs without heatsink:
        - Max ON time: 3-5 seconds
        - Cooldown time: 10-15 seconds between activations
        """
        lights = [
            (self.blue_on, self.blue_off),
            (self.green_on, self.green_off),
            (self.yellow_on, self.yellow_off),
            (self.red_on, self.red_off)
        ]
        
        for i, (on, _) in enumerate(lights):
            on()
            time.sleep(delay * 0.8)
        
        time.sleep(delay)
        self.all_off()
        time.sleep(12)
        
        for on, off in lights:
            on()
            time.sleep(delay * 6)
            off()
            time.sleep(12)
        
        for on, off in lights:
            on()
            time.sleep(delay * 2)
            off()
            time.sleep(delay * 2)
        
        time.sleep(10)
        
        for _ in range(2):
            self.all_on()
            time.sleep(delay * 2)
            self.all_off()
            time.sleep(delay * 4)
        
        time.sleep(15)
        
        for on, off in reversed(lights):
            on()
            time.sleep(delay * 4)
            off()
            time.sleep(10)
        
        self.blue_on()
        self.red_on()
        time.sleep(delay * 6)
        self.all_off()
        time.sleep(12)
        
        self.green_on()
        self.yellow_on()
        time.sleep(delay * 6)
        self.all_off()
        time.sleep(12)
        
        self.all_on()
        time.sleep(delay * 6)
        self.all_off()
    
    def is_night_time(self):
        """Return True if current local time is night (18:00-06:00)"""
        hour = datetime.now().hour
        return hour >= 18 or hour < 6

    def night_controller(self, repeat_interval=900):
        """
        Night-only LED controller
        Increased interval to 900s (15 min) for thermal safety
        """
        was_night = False
        last_run = 0

        while True:
            try:
                now = time.time()
                night = self.is_night_time()

                if night and not was_night:
                    config.logger.info("Night mode activated")
                    self.creative_sequence()
                    last_run = now

                elif night and (now - last_run >= repeat_interval):
                    self.creative_sequence()
                    last_run = now

                elif not night and was_night:
                    self.all_off()
                    config.logger.info("Day mode -> LEDs released")

                was_night = night
                time.sleep(5)

            except Exception as e:
                config.logger.error(f"LED error: {e}")
                time.sleep(5)

    def startup_blink(self, success=True, duration=30, interval=3):
        """
        Blink LEDs on startup regardless of day/night
        Thermal-safe parameters:
        - 3s ON / 15s OFF cycle (1:5 duty cycle)
        - Total duration: 30s for safety
        """
        end_time = time.time() + duration
        action_on = self.green_on if success else self.red_on
        action_off = self.green_off if success else self.red_off

        while time.time() < end_time:
            action_on()
            time.sleep(interval)
            action_off()
            time.sleep(interval * 5)

class LoRaController:
    """
    LoRa hardware controller - HALF DUPLEX operation
    Must explicitly switch between TX and RX modes
    Pico does NOT queue messages - sends immediately
    """
    
    def __init__(self, port=config.SERIAL_PORT, baudrate=config.BAUD_RATE):
        self.port = port
        self.baudrate = baudrate
        self.ser = None
        self.current_mode = "RX"
        self.lock = threading.RLock()
        self.rx_buffer = ""
        self.read_line_buffer = ""
        self.connection_healthy = False
        self.initialized = False
        self.is_reconnecting = False
        self.transmission_lock = threading.Lock()
        self.nav_until = 0.0

    def is_nav_active(self):
        """Check if Virtual Carrier Sense NAV timer is active"""
        return time.time() < self.nav_until

    def set_nav_reservation(self, duration_sec):
        """Reserve channel for virtual carrier sensing"""
        self.nav_until = time.time() + duration_sec
        config.logger.info(f"NAV reservation set for {duration_sec:.1f}s (channel reserved)")

    
    def _read_line_internal(self, timeout=1.0):
        """Read a single line from Pico."""
        start_time = time.time()
        
        while time.time() - start_time < timeout:
            try:
                if '\n' in self.read_line_buffer:
                    line, self.read_line_buffer = self.read_line_buffer.split('\n', 1)
                    line = line.strip()
                    if line:
                        return line
                
                if self.ser and self.ser.is_open and self.ser.in_waiting:
                    chunk = self.ser.read(self.ser.in_waiting).decode('utf-8', errors='replace')
                    self.read_line_buffer += chunk
                    
                    if '\n' in self.read_line_buffer:
                        line, self.read_line_buffer = self.read_line_buffer.split('\n', 1)
                        line = line.strip()
                        if line:
                            return line
            except Exception as e:
                config.logger.debug(f"[!] Read error: {e}")
                return None
            
            time.sleep(0.01)
        
        return None
    
    def _wait_for_response(self, expected_prefix, timeout=2.0, skip_debug=True):
        """
        Wait for a specific response from Pico
        """
        start_time = time.time()
        
        while time.time() - start_time < timeout:
            line = self._read_line_internal(timeout=0.5)
            if line:
                if skip_debug and line.startswith("DEBUG:"):
                    config.logger.debug(f"[PICO-DEBUG] {line}")
                    continue
                
                config.logger.debug(f"[PICO] {line}")
                if line.startswith(expected_prefix):
                    return line
            time.sleep(0.01)
        
        return None
    
    def _flush_buffers(self):
        """Flush serial buffers"""
        try:
            if self.ser and self.ser.is_open:
                self.ser.reset_input_buffer()
                self.ser.reset_output_buffer()
                self.read_line_buffer = ""
                time.sleep(0.05)
        except Exception as e:
            config.logger.debug(f"[!] Flush error: {e}")
    
    def connect(self):
        """Connect to Pico with initialization"""
        with self.lock:
            self.is_reconnecting = True
            attempt = 0
            
            while attempt < 5:
                try:
                    if self.ser and self.ser.is_open:
                        try:
                            self.ser.close()
                        except Exception:
                            pass
                        time.sleep(0.5)
                    
                    config.logger.info(f"[>] Connecting to {self.port} (attempt {attempt + 1}/5)...")
                    self.ser = serial.Serial(
                        self.port, 
                        self.baudrate, 
                        timeout=0.1,
                        write_timeout=1.0
                    )
                    
                    config.logger.info("[>] Waiting for Pico initialization...")
                    time.sleep(1.0)
                    
                    config.logger.debug("[>] Consuming Pico startup messages...")
                    startup_timeout = time.time() + 4.0
                    startup_messages = []
                    
                    while time.time() < startup_timeout:
                        if self.ser.in_waiting:
                            try:
                                chunk = self.ser.read(self.ser.in_waiting).decode('utf-8', errors='replace')
                                if chunk:
                                    lines = chunk.strip().split('\n')
                                    for line in lines:
                                        line = line.strip()
                                        if line:
                                            startup_messages.append(line)
                                            config.logger.debug(f"[PICO-STARTUP] {line}")
                                            if line.startswith("RX:"):
                                                config.logger.info(f"[+] Early RX message detected")
                            except Exception as e:
                                config.logger.debug(f"[!] Startup read error: {e}")
                        time.sleep(0.05)
                    
                    if startup_messages:
                        config.logger.info(f"[+] Pico sent {len(startup_messages)} startup messages")
                    else:
                        config.logger.warning("[!] No startup messages (Pico may have been running)")
                    
                    self._flush_buffers()
                    time.sleep(0.1)
                    
                    config.logger.debug("[>] Sending STATUS command...")
                    self.ser.write(b"STATUS\n")
                    self.ser.flush()
                    
                    response = self._wait_for_response("MODE:", timeout=3.0, skip_debug=True)
                    
                    if response and response.startswith("MODE:"):
                        config.logger.info(f"[+] Connected to {self.port}")
                        config.logger.info(f"[+] Pico status: {response}")
                        
                        try:
                            self.current_mode = response.split(':')[1].strip()
                            config.logger.info(f"[+] Current mode: {self.current_mode}")
                        except Exception:
                            self.current_mode = "RX"
                        
                        self.connection_healthy = True
                        self.initialized = True
                        self.is_reconnecting = False
                        config.stats["reconnections"] += attempt
                        return True
                    else:
                        raise Exception(f"Pico not responding to STATUS - got: {response}")
                        
                except Exception as e:
                    attempt += 1
                    config.logger.error(f"[X] Connection attempt {attempt}/5 failed: {e}")
                    if attempt < 5:
                        config.logger.info(f"[>] Retrying in 2 seconds...")
                        time.sleep(2)
                    else:
                        config.logger.error(f"[X] All connection attempts failed")
            
            self.connection_healthy = False
            self.initialized = False
            self.is_reconnecting = False
            return False
    
    def reconnect(self):
        """Reconnect to Pico"""
        config.logger.warning("[!] Attempting to reconnect...")
        self.connection_healthy = False
        self.initialized = False
        return self.connect()
    
    def is_connected(self):
        """Check connection health"""
        with self.lock:
            return (self.ser is not None and 
                    self.ser.is_open and 
                    self.connection_healthy and 
                    self.initialized and
                    not self.is_reconnecting)
    
    def set_tx_mode(self):
        """
        Switch to TX mode (HALF DUPLEX - blocks RX)
        Must be called BEFORE sending
        """
        with self.lock:
            if not self.is_connected():
                return False
                
            if self.current_mode == "TX":
                return True
            
            try:
                config.logger.debug("[>] Switching to TX mode...")
                self.ser.write(b"TX\n")
                self.ser.flush()
                
                response = self._wait_for_response("OK:TX", timeout=1.0)
                
                if response == "OK:TX":
                    self.current_mode = "TX"
                    config.logger.debug("[+] TX mode active (RX blocked)")
                    time.sleep(0.05)
                    return True
                else:
                    config.logger.warning(f"[X] TX mode failed: {response}")
                    self.connection_healthy = False
                    return False
                    
            except Exception as e:
                config.logger.error(f"[X] TX mode error: {e}")
                self.connection_healthy = False
                return False
    
    def set_rx_mode(self):
        """
        Switch to RX mode (HALF DUPLEX - blocks TX)
        Call AFTER sending to resume receiving
        """
        with self.lock:
            if not self.is_connected():
                return False
                
            if self.current_mode == "RX":
                return True
            
            try:
                config.logger.debug("[>] Switching to RX mode...")
                self.ser.write(b"RX\n")
                self.ser.flush()
                
                response = self._wait_for_response("OK:RX", timeout=1.0)
                
                if response == "OK:RX":
                    self.current_mode = "RX"
                    config.logger.debug("[+] RX mode active (TX blocked)")
                    time.sleep(0.05)
                    return True
                else:
                    config.logger.warning(f"[X] RX mode failed: {response}")
                    self.connection_healthy = False
                    return False
                    
            except Exception as e:
                config.logger.error(f"[X] RX mode error: {e}")
                self.connection_healthy = False
                return False
    
    def send_message(self, message):
        """
        Send message via LoRa - BLOCKING operation
        Handles full TX cycle: switch to TX -> send -> switch to RX
        """
        if not self.is_connected():
            if not self.reconnect():
                config.stats["send_failures"] += 1
                return False
            if not self.is_connected():
                config.stats["send_failures"] += 1
                return False
        
        with self.lock:
            if not self.is_connected():
                config.stats["send_failures"] += 1
                return False
            
            import random
            if self.is_nav_active() and getattr(config, "MSG_TYPE_RTS", "rts") not in message and getattr(config, "MSG_TYPE_CTS", "cts") not in message:
                wait_nav = self.nav_until - time.time()
                if wait_nav > 0:
                    config.logger.info(f"NAV active: deferring TX for {wait_nav:.2f}s...")
                    time.sleep(min(wait_nav, 2.0))

            if self.ser and self.ser.is_open and self.ser.in_waiting:
                carrier_backoff = random.uniform(0.05, 0.25)
                config.logger.debug(f"Channel activity detected on serial: backing off {carrier_backoff:.2f}s")
                time.sleep(carrier_backoff)

            try:
                if not self.set_tx_mode():
                    config.logger.error("[X] Failed to enter TX mode")
                    config.stats["send_failures"] += 1
                    return False

                
                cmd = f"SEND:{message}\n"
                config.logger.info(f"[>] Transmitting ({len(message)} bytes): {message[:50]}...")
                
                self.ser.write(cmd.encode())
                self.ser.flush()
                
                start_time = time.time()
                success = False
                
                while time.time() - start_time < 5.0:
                    line = self._read_line_internal(timeout=0.2)
                    if line:
                        config.logger.debug(f"[PICO] {line}")
                        
                        if line == "OK:SENT":
                            config.logger.info(f"[+] Transmission confirmed")
                            success = True
                            break
                        elif line.startswith("ERROR:"):
                            config.logger.error(f"[X] TX error: {line}")
                            success = False
                            break
                    
                    time.sleep(0.05)
                
                if not success:
                    config.logger.warning(f"[X] TX timeout or failed")
                    config.stats["send_failures"] += 1
                else:
                    config.stats["packets_sent"] += 1
                
                self.set_rx_mode()
                return success
                    
            except Exception as e:
                config.logger.error(f"[X] Send error: {e}")
                self.connection_healthy = False
                config.stats["send_failures"] += 1
                try:
                    self.set_rx_mode()
                except Exception:
                    pass
                return False
    
    def receive_message(self, timeout=0.5):
        """
        Receive message from LoRa (only works in RX mode)
        Non-blocking with timeout
        """
        if not self.is_connected():
            return None
        
        try:
            with self.lock:
                if not self.is_connected():
                    return None
                
                if self.current_mode != "RX":
                    return None
                
                start_time = time.time()
                line = None
                json_part = None
                
                while time.time() - start_time < timeout:
                    line = self._read_line_internal(timeout=0.1)
                    
                    if line:
                        if line.startswith("RX:"):
                            content = line[3:]
                            
                            if (content.startswith("DEBUG:") or 
                                content.startswith("ERROR:") or 
                                content.startswith("STATUS:") or
                                content.startswith("CRC_ERROR") or
                                content.startswith("TIMEOUT")):
                                config.logger.debug(f"[PICO-RX] {content}")
                                continue
                            
                            parts = content.split('|')
                            json_part = parts[0].strip()
                            
                            if not json_part.startswith('{'):
                                config.logger.warning(f"[!] RX message not JSON-formatted: {json_part[:50]}")
                                continue
                            
                            if len(json_part) < 2 or not json_part.endswith('}'):
                                config.logger.warning(f"[!] RX message incomplete: {json_part[:50]}")
                                continue
                            
                            try:
                                packet = json.loads(json_part)
                                
                                for p in parts[1:]:
                                    p = p.strip()
                                    if p.startswith("RSSI:"):
                                        try:
                                            packet["rssi"] = int(p.split(":")[1])
                                        except (ValueError, IndexError):
                                            config.logger.debug(f"[!] Invalid RSSI format: {p}")
                                    elif p.startswith("SNR:"):
                                        try:
                                            packet["snr"] = float(p.split(":")[1])
                                        except (ValueError, IndexError):
                                            config.logger.debug(f"[!] Invalid SNR format: {p}")
                                
                                return packet
                                
                            except json.JSONDecodeError as e:
                                config.logger.error(f"[X] JSON parse error: {e}")
                                config.logger.error(f"[X] Line number: {e.lineno}, Column: {e.colno}")
                                config.logger.error(f"[X] Problematic content: {json_part[:200]}")
                                if len(json_part) < 500:
                                    config.logger.error(f"[X] Full content: {json_part}")
                                continue
                    
                    time.sleep(0.01)
                
                return None
                
        except json.JSONDecodeError as e:
            config.logger.error(f"[X] JSON decode error in receive_message: {e}")
            config.logger.error(f"[X] Error position: line {e.lineno}, column {e.colno}")
            if line:
                config.logger.error(f"[X] Raw line: {line}")
            if json_part:
                config.logger.error(f"[X] JSON part: {json_part[:200]}")
            return None
            
        except Exception as e:
            config.logger.error(f"[X] Unexpected RX error: {type(e).__name__}: {e}")
            if line:
                config.logger.error(f"[X] Raw line was: {line}")
            self.connection_healthy = False
            return None
    
    def close(self):
        """Close serial connection"""
        with self.lock:
            try:
                if self.ser and self.ser.is_open:
                    self.ser.close()
                    config.logger.info("[>] LoRa connection closed")
            except Exception:
                pass
    
    def send_packet(self, packet_dict):
        """Send a packet with auto-populated fields"""
        if "msg_id" not in packet_dict:
            packet_dict["msg_id"] = str(uuid.uuid4())[:8]
        
        if "from" not in packet_dict:
            packet_dict["from"] = config.CODENAME
        
        if "ttl" not in packet_dict:
            packet_dict["ttl"] = config.DEFAULT_TTL
        
        if "via" not in packet_dict:
            packet_dict["via"] = []
        
        json_str = json.dumps(packet_dict, separators=(',', ':'))
        return self.send_message(json_str), packet_dict["msg_id"]
    
    def _send_chunk(self, packet):
        """
        Send chunk without waiting for ACK (fire-and-forget)
        Retries only on transmission failure
        """
        seq = packet["seq"]
        total = packet["total"]
        retry_count = 0
        
        while retry_count <= config.MAX_CHUNK_RETRIES:
            config.logger.info(f"Sending chunk {seq+1}/{total} (attempt {retry_count+1}/{config.MAX_CHUNK_RETRIES+1})...")
            success, _ = self.send_packet(packet)
            
            if success:
                config.logger.info(f"Chunk {seq+1}/{total} transmitted successfully")
                return True
            
            config.logger.error(f"[ERROR] TX FAILED for chunk {seq+1}/{total}")
            retry_count += 1
            
            if retry_count <= config.MAX_CHUNK_RETRIES:
                delay = config.CHUNK_RETRY_DELAY * (2 ** (retry_count - 1))
                config.logger.warning(f"Retrying in {delay}s...")
                time.sleep(delay)
        
        config.logger.error(f"[ERROR] CHUNK {seq+1}/{total} FAILED AFTER {config.MAX_CHUNK_RETRIES+1} ATTEMPTS")
        return False

    def send_json(self, json_obj, to=None, require_ack=False, compress=True, use_base64=True):
        """
        Send JSON data with simple chunk handling (no chunk ACKs)
        Uses global transmission lock to prevent interference
        Added 'to' parameter to specify destination
        """
        with self.transmission_lock:
            json_str = json.dumps(json_obj, separators=(',', ':'))
            original_size = len(json_str.encode())
            
            if compress and cbor2 is not None:
                cbor_bytes = cbor2.dumps(json_obj)
                cbor_size = len(cbor_bytes)
                compressed_bytes = zlib.compress(cbor_bytes, level=config.COMPRESSION_LEVEL)
                compressed_size = len(compressed_bytes)
                compression_ratio = (1 - compressed_size / original_size) * 100
                config.logger.info(f"JSON: {original_size}B, CBOR: {cbor_size}B, Compressed: {compressed_size}B ({compression_ratio:.1f}% reduction)")
                data_bytes = compressed_bytes
            else:
                data_bytes = json_str.encode()
            
            checksum = hashlib.md5(data_bytes).hexdigest()[:8]
            msg_id = str(uuid.uuid4())[:8]
            
            MAX_PACKET_SIZE = 255
            CHUNK_OVERHEAD_ESTIMATE = 235
            chunk_payload_size = ((MAX_PACKET_SIZE - CHUNK_OVERHEAD_ESTIMATE) * 3) // 4
            chunks = [data_bytes[i:i+chunk_payload_size] 
                    for i in range(0, len(data_bytes), chunk_payload_size)]
            
            if len(chunks) == 1:
                packet_data = base64.b64encode(chunks[0]).decode() if use_base64 else chunks[0]
                
                packet = {
                    "from": config.CODENAME,
                    "msg_id": msg_id,
                    "type": config.MSG_TYPE_DATA,
                    "to": to if to else config.BASE_NODE,
                    "ttl": config.DEFAULT_TTL,
                    "via": [],
                    "checksum": checksum,
                    "compressed": compress and (cbor2 is not None),
                    "b64": use_base64,
                    "data": packet_data
                }
                success, _ = self.send_packet(packet)
                if require_ack:
                    return (msg_id, [packet]) if success else (None, [])
                return success
            else:
                packets_dict = {}
                failed_chunks = []
                
                dest = to if to else config.BASE_NODE
                if getattr(config, "RTS_CTS_ENABLED", True) and len(chunks) > 1:
                    est_sec = len(chunks) * 0.5 + 3.0
                    rts_pkt = {
                        "from": config.CODENAME,
                        "msg_id": str(uuid.uuid4())[:8],
                        "type": getattr(config, "MSG_TYPE_RTS", "rts"),
                        "to": dest,
                        "parent_id": msg_id,
                        "total": len(chunks),
                        "res_sec": est_sec,
                        "ttl": config.DEFAULT_TTL
                    }
                    config.logger.info(f"Sending RTS to {dest} for parent {msg_id} (requesting {est_sec:.1f}s reservation)...")
                    self.send_packet(rts_pkt)
                    self.set_rx_mode()
                    start_cts = time.time()
                    cts_received = False
                    while time.time() - start_cts < 1.0:
                        cts = self.receive_message(timeout=0.2)
                        if cts and isinstance(cts, dict) and cts.get("type") == getattr(config, "MSG_TYPE_CTS", "cts") and cts.get("parent_id") == msg_id:
                            config.logger.info(f"CTS received from {cts.get('from')} for parent {msg_id}!")
                            cts_received = True
                            break
                    if not cts_received:
                        config.logger.warning(f"[WARN] No CTS received for parent {msg_id}, proceeding with fall-back transmission...")

                config.logger.info(f"Sending {len(chunks)} chunks (total {len(data_bytes)} bytes)")
                config.logger.info(f"Starting chunked transmission (parent_id: {msg_id})")

                for idx, chunk in enumerate(chunks):
                    chunk_id = f"{msg_id}_{idx}"
                    chunk_data = base64.b64encode(chunk).decode() if use_base64 else chunk
                    chunk_crc = zlib.crc32(chunk) & 0xFFFFFFFF
                    
                    packet = {
                        "from": config.CODENAME,
                        "msg_id": chunk_id,
                        "type": config.MSG_TYPE_CHUNK,
                        "to": dest,
                        "ttl": config.DEFAULT_TTL,
                        "via": [],
                        "seq": idx,
                        "total": len(chunks),
                        "parent_id": msg_id,
                        "checksum": checksum,
                        "compressed": compress and (cbor2 is not None),
                        "b64": use_base64,
                        "crc": chunk_crc,
                        "data": chunk_data
                    }
                    packets_dict[idx] = packet
                    
                    config.logger.info(f"Chunk {idx+1}/{len(chunks)}: {len(chunk)} bytes")
                    success = self._send_chunk(packet)
                    
                    if not success:
                        failed_chunks.append(idx)
                        config.logger.error(f"[X] Failed to send chunk {idx+1}/{len(chunks)} after retries")
                    
                    if idx < len(chunks) - 1:
                        inter_chunk_delay = 0.2
                        config.logger.debug(f"Waiting {inter_chunk_delay}s before next chunk (listening for RX)...")
                        self.set_rx_mode()
                        rx_early = self.receive_message(timeout=inter_chunk_delay)
                        if rx_early and isinstance(rx_early, dict):
                            p_type = rx_early.get("type")
                            p_parent = rx_early.get("parent_id")
                            if p_parent == msg_id and p_type == getattr(config, "MSG_TYPE_CHUNK_ACK", "chunk_ack"):
                                config.logger.info(f"Early CHUNK_ACK confirmation for {msg_id}")

                if failed_chunks:
                    config.logger.error(f"[X] Transmission incomplete - failed initial sending for chunks: {failed_chunks}")

                config.logger.info(f"Waiting for reception feedback / CHUNK_ACK for parent_id {msg_id}...")
                rtt_estimate = 2.5
                recovery_deadline = time.time() + max(3.5, len(chunks) * 0.5 + rtt_estimate)
                recovery_attempts = 0
                
                while time.time() < recovery_deadline and recovery_attempts < config.MAX_CHUNK_RECOVERY_ATTEMPTS:
                    self.set_rx_mode()
                    rx_packet = self.receive_message(timeout=0.6)
                    
                    if rx_packet and isinstance(rx_packet, dict):
                        p_type = rx_packet.get("type")
                        p_parent = rx_packet.get("parent_id")
                        
                        if p_parent == msg_id:
                            if p_type == config.MSG_TYPE_CHUNK_ACK:
                                config.logger.info(f"Received CHUNK_ACK confirmation for {msg_id}")
                                return True
                            elif p_type == config.MSG_TYPE_CHUNK_NACK:
                                missing_seqs = rx_packet.get("missing_seqs", [])
                                if missing_seqs:
                                    recovery_attempts += 1
                                    config.logger.warning(f"[WARN] Received CHUNK_NACK for {msg_id}. Retransmitting {len(missing_seqs)} missing chunks: {missing_seqs} (attempt {recovery_attempts}/{config.MAX_CHUNK_RECOVERY_ATTEMPTS})")
                                    
                                    for m_seq in missing_seqs:
                                        if m_seq in packets_dict:
                                            config.logger.info(f"Selective retransmit of chunk {m_seq+1}/{len(chunks)}...")
                                            self._send_chunk(packets_dict[m_seq])
                                            time.sleep(0.3)
                                    
                                    recovery_deadline = time.time() + 3.5
                                else:
                                    break

                config.logger.info(f"All {len(chunks)} chunks sent for parent {msg_id}")
                return len(failed_chunks) == 0

def read_battery_status():
    """
    Read battery data over I2C and return structured JSON-safe dict.
    Compatible with BASE station display format.
    """
    if smbus is None:
        config.logger.error("Battery read error: smbus module is not available (run on Linux/Raspberry Pi)")
        return {
            "type": "battery",
            "error": "smbus module not available",
            "timestamp": time.time()
        }
        
    try:
        bus = smbus.SMBus(config.I2C_BUS_ID)

        status_reg = bus.read_i2c_block_data(config.BATTERY_I2C_ADDR, 0x02, 1)[0]

        if status_reg & 0x40:
            charge_state = "fast_charging"
        elif status_reg & 0x80:
            charge_state = "charging"
        elif status_reg & 0x20:
            charge_state = "discharging"
        else:
            charge_state = "idle"

        vbus = bus.read_i2c_block_data(config.BATTERY_I2C_ADDR, 0x10, 6)
        
        batt = bus.read_i2c_block_data(config.BATTERY_I2C_ADDR, 0x20, 12)
        
        cells = bus.read_i2c_block_data(config.BATTERY_I2C_ADDR, 0x30, 8)

        battery_current = batt[2] | batt[3] << 8
        if battery_current > 0x7FFF:
            battery_current -= 0xFFFF

        cell1_mv = cells[0] | cells[1] << 8
        cell2_mv = cells[2] | cells[3] << 8
        cell3_mv = cells[4] | cells[5] << 8
        cell4_mv = cells[6] | cells[7] << 8

        low_voltage = any(
            v < config.LOW_VOL for v in [cell1_mv, cell2_mv, cell3_mv, cell4_mv]
        )

        payload = {
            "from": config.CODENAME,
            "type": "battery",
            "timestamp": time.time(),
            "charge_state": charge_state,
            "voltage_v": (batt[0] | batt[1] << 8) / 1000,
            "current_ma": battery_current,
            "percent": batt[4] | batt[5] << 8,
            "remaining_mah": batt[6] | batt[7] << 8,
            "time_to_empty_min": (batt[8] | batt[9] << 8) if battery_current < 0 else None,
            "time_to_full_min": (batt[10] | batt[11] << 8) if battery_current >= 0 else None,
            "low_voltage": low_voltage,
            "vbus_voltage_v": (vbus[0] | vbus[1] << 8) / 1000,
            "cells": {
                "cell1": cell1_mv,
                "cell2": cell2_mv,
                "cell3": cell3_mv,
                "cell4": cell4_mv
            },
            "vbus": {
                "voltage_mv": vbus[0] | vbus[1] << 8,
                "current_ma": vbus[2] | vbus[3] << 8,
                "power_mw": vbus[4] | vbus[5] << 8
            },
            "battery": {
                "voltage_mv": batt[0] | batt[1] << 8,
                "current_ma": battery_current,
                "percent": batt[4] | batt[5] << 8,
                "remaining_mah": batt[6] | batt[7] << 8,
                "time_to_empty_min": (batt[8] | batt[9] << 8) if battery_current < 0 else None,
                "time_to_full_min": (batt[10] | batt[11] << 8) if battery_current >= 0 else None
            },
            "cells_mv": {
                "cell1": cell1_mv,
                "cell2": cell2_mv,
                "cell3": cell3_mv,
                "cell4": cell4_mv
            }
        }

        return payload

    except Exception as e:
        config.logger.error(f"Battery read error: {e}")
        return {
            "type": "battery",
            "error": str(e),
            "timestamp": time.time()
        }
