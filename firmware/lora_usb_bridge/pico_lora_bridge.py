"""Raspberry Pi Pico (RP2040) half-duplex LoRa-to-USB serial bridge firmware."""

import machine
import utime
import sys
import neopixel
import select
from machine import Pin, SPI

SPDT_EN = Pin(10, Pin.OUT)
SPDT_CTRL = Pin(11, Pin.OUT)
RELAY_IN1 = Pin(12, Pin.OUT)

SPI_SCK = 2
SPI_MOSI = 3
SPI_MISO = 4
LORA_CS = 5
LORA_RST = 6
LORA_DIO0 = 7

spi = SPI(0, 
          baudrate=1000000,
          polarity=0,
          phase=0,
          sck=Pin(SPI_SCK),
          mosi=Pin(SPI_MOSI),
          miso=Pin(SPI_MISO))

lora_cs = Pin(LORA_CS, Pin.OUT)
lora_rst = Pin(LORA_RST, Pin.OUT)
lora_dio0 = Pin(LORA_DIO0, Pin.IN)

np = neopixel.NeoPixel(Pin(23), 1)

current_mode = None

poll_obj = select.poll()
poll_obj.register(sys.stdin, select.POLLIN)

def init_hardware():
    """Initialize hardware in RX mode"""
    global current_mode
    
    print("INIT_START")
    
    RELAY_IN1.value(1)
    utime.sleep_ms(50)
    
    lora_rst.value(0)
    utime.sleep_ms(10)
    lora_rst.value(1)
    utime.sleep_ms(10)
    
    lora_cs.value(1)
    
    set_rx_mode()
    current_mode = 'RX'
    
    for _ in range(3):
        np[0] = (0, 255, 0)
        np.write()
        utime.sleep_ms(100)
        np[0] = (0, 0, 0)
        np.write()
        utime.sleep_ms(100)
    
    print("READY")

def set_tx_mode():
    """
    Switch to TX mode - BLOCKS RX
    CRITICAL FIX: Verify and restore LoRa mode if needed
    """
    global current_mode
    
    if current_mode == "TX":
        return True
    
    print("DEBUG:TX_MODE_START")
    
    try:
        mode_reg = lora_read_reg(0x01)
        print(f"DEBUG:INITIAL_MODE:0x{mode_reg:02X}")
        
        if (mode_reg & 0x80) == 0:
            print("WARN:NOT_IN_LORA_MODE_RESTORING")
            lora_write_reg(0x01, 0x80)
            utime.sleep_ms(20)
            mode_reg = lora_read_reg(0x01)
            print(f"DEBUG:AFTER_RESTORE:0x{mode_reg:02X}")
    except Exception as e:
        print(f"ERROR:MODE_CHECK_FAIL:{e}")
    
    try:
        lora_write_reg(0x01, 0x81)
        utime.sleep_ms(10)
        
        verify_reg = lora_read_reg(0x01)
        print(f"DEBUG:LORA_STANDBY:0x{verify_reg:02X}")
        
        if (verify_reg & 0x87) != 0x81:
            print(f"WARN:STANDBY_UNEXPECTED:0x{verify_reg:02X}")
            lora_write_reg(0x01, 0x80)
            utime.sleep_ms(10)
            lora_write_reg(0x01, 0x81)
            utime.sleep_ms(10)
            
    except Exception as e:
        print(f"ERROR:LORA_STANDBY_FAIL:{e}")
        return False
    
    SPDT_CTRL.value(0)
    SPDT_EN.value(0)
    utime.sleep_ms(50)
    print("DEBUG:RF_SWITCH_TX")
    
    RELAY_IN1.value(0)
    print("DEBUG:AMP_POWER_ON")
    utime.sleep_ms(150)
    
    utime.sleep_ms(100)
    print("DEBUG:IMPEDANCE_STABLE")
    
    current_mode = 'TX'
    np[0] = (255, 0, 0)
    np.write()
    
    print("DEBUG:TX_MODE_COMPLETE")
    return True

def set_rx_mode():
    """Switch to RX mode - BLOCKS TX"""
    global current_mode
    
    if current_mode == "RX":
        return True
    
    print("DEBUG:RX_MODE_START")
    
    try:
        lora_write_reg(0x01, 0x81)
        utime.sleep_ms(10)
    except Exception:
        pass
    
    RELAY_IN1.value(1)
    print("DEBUG:AMP_POWER_OFF")
    utime.sleep_ms(100)
    
    SPDT_CTRL.value(1)
    SPDT_EN.value(0)
    utime.sleep_ms(50)
    
    try:
        lora_write_reg(0x01, 0x85)
        utime.sleep_ms(10)
    except Exception:
        pass
    
    current_mode = 'RX'
    np[0] = (0, 0, 0)
    np.write()
    
    print("DEBUG:RX_MODE_COMPLETE")
    return True

def set_all_off():
    """Safe shutdown - isolate all RF paths"""
    try:
        lora_write_reg(0x01, 0x00)
    except Exception:
        pass
    
    utime.sleep_ms(10)
    
    RELAY_IN1.value(1)
    utime.sleep_ms(50)
    
    SPDT_EN.value(1)
    utime.sleep_ms(10)
    
    np[0] = (0, 0, 0)
    np.write()

def lora_write_reg(addr, value):
    """Write to LoRa register"""
    lora_cs.value(0)
    spi.write(bytes([addr | 0x80, value]))
    lora_cs.value(1)

def lora_read_reg(addr):
    """Read from LoRa register"""
    lora_cs.value(0)
    spi.write(bytes([addr & 0x7F]))
    result = spi.read(1)
    lora_cs.value(1)
    return result[0]

def lora_init():
    """
    Initialize LoRa module
    CRITICAL FIX: Properly configure PA_BOOST for external amplifier
    """
    lora_write_reg(0x01, 0x00)
    utime.sleep_ms(10)
    
    lora_write_reg(0x01, 0x80)
    utime.sleep_ms(10)
    
    lora_write_reg(0x06, 0xE4)
    lora_write_reg(0x07, 0xC0)
    lora_write_reg(0x08, 0x00)
    
    lora_write_reg(0x4D, 0x87)
    utime.sleep_ms(5)
    print("DEBUG:PADAC_CONFIGURED")
    
    lora_write_reg(0x09, 0xFF)
    lora_write_reg(0x0B, 0x3B)
    lora_write_reg(0x0C, 0x23)
    lora_write_reg(0x1E, 0x74)
    lora_write_reg(0x1D, 0x72)
    
    lora_write_reg(0x20, 0x00)
    lora_write_reg(0x21, 0x08)
    
    lora_write_reg(0x39, 0x34)
    
    print("LORA_INIT_OK")

def lora_send_immediate(data):
    """
    Send data IMMEDIATELY via LoRa
    BLOCKING operation - waits for TX complete
    Returns: True if sent successfully
    
    CRITICAL FIX: Properly maintain LoRa mode bit when switching to TX
    """
    try:
        print("DEBUG:SEND_START")
        
        if isinstance(data, str):
            data = data.encode('utf-8')
        
        if len(data) > 255:
            print("ERROR:TX_TOO_LONG")
            return False
        
        if current_mode != 'TX':
            print("ERROR:NOT_IN_TX_MODE")
            return False
        
        print(f"DEBUG:DATA_LEN:{len(data)}")
        
        current_reg = lora_read_reg(0x01)
        print(f"DEBUG:CURRENT_MODE_REG:0x{current_reg:02X}")
        
        if (current_reg & 0x80) == 0:
            print("DEBUG:RESTORING_LORA_MODE")
            lora_write_reg(0x01, 0x80)
            utime.sleep_ms(10)
            current_reg = lora_read_reg(0x01)
            print(f"DEBUG:AFTER_LORA_RESTORE:0x{current_reg:02X}")
        
        lora_write_reg(0x01, 0x81)
        utime.sleep_ms(10)
        print("DEBUG:STANDBY_SET")
        
        verify_reg = lora_read_reg(0x01)
        print(f"DEBUG:STANDBY_VERIFY:0x{verify_reg:02X}")
        if (verify_reg & 0x87) != 0x81:
            print(f"ERROR:STANDBY_FAILED:0x{verify_reg:02X}")
            lora_write_reg(0x01, 0x80)
            utime.sleep_ms(20)
            lora_write_reg(0x01, 0x81)
            utime.sleep_ms(10)
            verify_reg = lora_read_reg(0x01)
            print(f"DEBUG:RECOVERY_ATTEMPT:0x{verify_reg:02X}")
        
        lora_write_reg(0x0D, 0x00)
        lora_write_reg(0x0E, 0x00)
        lora_write_reg(0x22, len(data))
        print("DEBUG:FIFO_CONFIG")
        
        lora_cs.value(0)
        spi.write(bytes([0x80]))
        spi.write(data)
        lora_cs.value(1)
        print("DEBUG:DATA_WRITTEN")
        
        lora_write_reg(0x12, 0xFF)
        utime.sleep_ms(5)
        
        utime.sleep_ms(30)
        print("DEBUG:AMP_READY")
        
        mode_reg = lora_read_reg(0x01)
        print(f"DEBUG:MODE_REG_BEFORE_TX:0x{mode_reg:02X}")
        
        lora_write_reg(0x01, 0x83)
        utime.sleep_ms(15)
        
        mode_reg = lora_read_reg(0x01)
        print(f"DEBUG:MODE_REG_AFTER_TX:0x{mode_reg:02X}")
        
        if (mode_reg & 0x83) != 0x83:
            print(f"ERROR:MODE_NOT_TX:0x{mode_reg:02X}")
            print(f"ERROR:EXPECTED:0x83_GOT:0x{mode_reg:02X}")
            
            print("DEBUG:RETRY_TX_MODE")
            lora_write_reg(0x01, 0x81)
            utime.sleep_ms(20)
            lora_write_reg(0x01, 0x83)
            utime.sleep_ms(20)
            mode_reg = lora_read_reg(0x01)
            print(f"DEBUG:RETRY_RESULT:0x{mode_reg:02X}")
            
            if (mode_reg & 0x83) != 0x83:
                print(f"ERROR:TX_MODE_RETRY_FAILED:0x{mode_reg:02X}")
                return False
        
        print("DEBUG:TX_STARTED")
        
        timeout = 0
        last_flags = 0
        while timeout < 5000:
            flags = lora_read_reg(0x12)
            
            if flags != last_flags:
                print(f"DEBUG:FLAGS_CHANGED:0x{flags:02X}")
                last_flags = flags
            
            if flags & 0x08:
                print("DEBUG:TX_DONE_FLAG")
                break
            
            utime.sleep_ms(10)
            timeout += 10
            
            if timeout % 500 == 0:
                print(f"DEBUG:TX_WAIT:{timeout}ms:FLAGS:0x{flags:02X}")
        
        lora_write_reg(0x12, 0xFF)
        
        lora_write_reg(0x01, 0x81)
        
        if timeout >= 5000:
            print("ERROR:TX_TIMEOUT")
            final_flags = lora_read_reg(0x12)
            final_mode = lora_read_reg(0x01)
            final_padac = lora_read_reg(0x4D)
            final_paconfig = lora_read_reg(0x09)
            print(f"DEBUG:FINAL_FLAGS:0x{final_flags:02X}")
            print(f"DEBUG:FINAL_MODE:0x{final_mode:02X}")
            print(f"DEBUG:FINAL_PADAC:0x{final_padac:02X}")
            print(f"DEBUG:FINAL_PACONFIG:0x{final_paconfig:02X}")
            return False
        
        print(f"DEBUG:TX_COMPLETE:{timeout}ms")
        return True
        
    except Exception as e:
        print(f"ERROR:TX_EXCEPTION:{e}")
        return False

def lora_receive_check():
    """
    Check for received data (non-blocking)
    Returns: dict with data/rssi/snr or None
    """
    try:
        if current_mode != 'RX':
            return None
        
        lora_write_reg(0x01, 0x85)
        
        flags = lora_read_reg(0x12)
        
        if flags & 0x40:
            if flags & 0x20:
                lora_write_reg(0x12, 0xFF)
                print("DEBUG:RX_CRC_ERROR")
                return None
            
            rssi_value = lora_read_reg(0x1A)
            rssi = -157 + rssi_value
            
            snr_value = lora_read_reg(0x19)
            if snr_value & 0x80:
                snr = -((~snr_value + 1) & 0xFF) / 4.0
            else:
                snr = snr_value / 4.0
            
            length = lora_read_reg(0x13)
            fifo_addr = lora_read_reg(0x10)
            lora_write_reg(0x0D, fifo_addr)
            
            lora_cs.value(0)
            spi.write(bytes([0x00]))
            data = spi.read(length)
            lora_cs.value(1)
            
            lora_write_reg(0x12, 0xFF)
            
            return {
                'data': data,
                'rssi': rssi,
                'snr': snr
            }
        
        return None
        
    except Exception as e:
        print(f"ERROR:RX_EXCEPTION:{e}")
        return None

def process_command(cmd):
    """
    Process USB command IMMEDIATELY
    No queueing, no delays
    """
    cmd = cmd.strip()
    
    if not cmd:
        return
    
    print(f"DEBUG:CMD_RECEIVED:{cmd[:20]}")
    
    if cmd == 'TX':
        if set_tx_mode():
            print("OK:TX")
        else:
            print("ERROR:TX_MODE_FAIL")
    
    elif cmd == 'RX':
        if set_rx_mode():
            print("OK:RX")
        else:
            print("ERROR:RX_MODE_FAIL")
    
    elif cmd == 'ALLOFF':
        set_all_off()
        print("OK:ALLOFF")
    
    elif cmd.startswith('SEND:'):
        message = cmd[5:]
        
        print(f"DEBUG:SEND_CMD_LEN:{len(message)}")
        
        if current_mode != 'TX':
            print("ERROR:NOT_IN_TX_MODE")
            return
        
        success = lora_send_immediate(message)
        
        if success:
            print("OK:SENT")
        else:
            print("ERROR:SEND_FAILED")
    
    elif cmd == 'STATUS':
        print(f"MODE:{current_mode}")
        print(f"RELAY:{RELAY_IN1.value()}")
        print(f"SPDT_EN:{SPDT_EN.value()}")
        print(f"SPDT_CTRL:{SPDT_CTRL.value()}")
        try:
            lora_mode = lora_read_reg(0x01)
            lora_flags = lora_read_reg(0x12)
            lora_padac = lora_read_reg(0x4D)
            lora_paconfig = lora_read_reg(0x09)
            print(f"LORA_MODE:0x{lora_mode:02X}")
            print(f"LORA_FLAGS:0x{lora_flags:02X}")
            print(f"LORA_PADAC:0x{lora_padac:02X}")
            print(f"LORA_PACONFIG:0x{lora_paconfig:02X}")
        except Exception:
            print("LORA_READ_ERROR")
    
    elif cmd == 'RESET':
        machine.reset()
    
    else:
        print(f"ERROR:UNKNOWN_CMD:{cmd[:20]}")

def main_loop():
    """
    Main loop - HALF DUPLEX operation
    Either TX or RX, never both
    """
    usb_buffer = ""
    
    print("BRIDGE_READY")
    
    while True:
        try:
            poll_result = poll_obj.poll(0)
            
            if poll_result:
                try:
                    char = sys.stdin.read(1)
                    
                    if char:
                        if char == '\n' or char == '\r':
                            if usb_buffer:
                                process_command(usb_buffer)
                                usb_buffer = ""
                        else:
                            usb_buffer += char
                            
                            if len(usb_buffer) > 1024:
                                print("ERROR:BUFFER_OVERFLOW")
                                usb_buffer = ""
                
                except Exception as e:
                    print(f"ERROR:STDIN:{e}")
                    usb_buffer = ""
            
            if current_mode == 'RX':
                rx_result = lora_receive_check()
                if rx_result:
                    try:
                        try:
                            msg = rx_result['data'].decode('utf-8')
                        except Exception:
                            msg = ''.join(['%02x' % b for b in rx_result['data']])
                        
                        print(f"RX:{msg}|RSSI:{rx_result['rssi']}|SNR:{rx_result['snr']:.1f}")
                    except Exception as e:
                        print(f"ERROR:DECODE:{type(e).__name__}:{e}")
            
            utime.sleep_ms(5)
            
        except Exception as e:
            print(f"ERROR:LOOP:{e}")
            utime.sleep_ms(100)

try:
    print("\n" + "="*50)
    print("PICO LORA BRIDGE - STARTING")
    print("VERSION: 1.1")
    print("="*50)
    
    init_hardware()
    lora_init()
    
    print("="*50)
    print("INIT_COMPLETE")
    print("="*50 + "\n")
    
    utime.sleep_ms(100)
    
    main_loop()
    
except KeyboardInterrupt:
    print("SHUTDOWN")
    set_all_off()
    
except Exception as e:
    print(f"FATAL_ERROR:{e}")
    try:
        set_all_off()
    except Exception:
        pass
