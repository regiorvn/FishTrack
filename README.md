<p align="center">
  <img src="docs/images/banner.jpg" alt="FishTrack Banner" width="100%" />
</p>

<p align="center">
  <a href="https://doi.org/10.5281/zenodo.20716345"><img src="https://img.shields.io/badge/DOI-10.5281%2Fzenodo.20716345-1682D4?style=flat-square" alt="Zenodo DOI" /></a>
  <img src="https://img.shields.io/badge/Python-3.10%2B-3776AB?style=flat-square" alt="Python 3.10+" />
  <img src="https://img.shields.io/badge/Platform-Raspberry%20Pi%205%20%7C%20RP2040%20%7C%20ATmega328P-C51A4A?style=flat-square" alt="Hardware Platforms" />
  <img src="https://img.shields.io/badge/Radio-915%20MHz%20LoRa%20Mesh-2E7D32?style=flat-square" alt="LoRa 915 MHz" />
  <img src="https://img.shields.io/badge/License-MIT-444444?style=flat-square" alt="MIT License" />
</p>

# FishTrack

FishTrack is an open-source marine telemetry network and coastal base station built to map fish aggregations and monitor offshore conditions without cellular coverage. Solar-powered floating buoys combine 200 kHz ultrasonic sonar, underwater NoIR camera vision, GNSS positioning, and 915 MHz multi-hop LoRa radio links to send field observations back to a shore-based control server.

Small-scale coastal fishers often spend significant time and fuel searching for productive fishing grounds by trial and error. FishTrack was developed and field-tested in Marinduque, Philippines, using regional species and seasonal records from the Bureau of Fisheries and Aquatic Resources (BFAR) MIMAROPA office to report verified fish detections, biomass depth profiles, and station health on a local web dashboard.

Full design details, hardware evaluations, and field results are documented in the published research paper:
**[FishTrack: Design and Deployment of a Cloud-Based SONAR Buoy Network with LoRa and GPS for Real-Time Mapping and Identification of Fish Hotspots in Coastal Waters](https://doi.org/10.5281/zenodo.20716345)** (`DOI: 10.5281/zenodo.20716345`).

---

## Table of Contents

1. [System Capabilities](#system-capabilities)
2. [System Architecture and Block Diagram](#system-architecture-and-block-diagram)
3. [Hardware Assembly](#hardware-assembly)
4. [Repository Structure](#repository-structure)
5. [Installation and Deployment](#installation-and-deployment)
6. [Communication Protocol](#communication-protocol)
7. [Field Evaluation Summary](#field-evaluation-summary)
8. [Published Research and Citation](#published-research-and-citation)
9. [Acknowledgments and Credits](#acknowledgments-and-credits)
10. [License](#license)

---

## System Capabilities

- **Multi-Hop Half-Duplex LoRa Mesh**: Nodes maintain dynamic neighbor tables, track hop counts and RSSI/SNR link quality, drop duplicate packets via bounded LRU caches, and forward frames across intermediate buoys when direct shore line-of-sight is unavailable.
- **Collision Avoidance and Selective Retransmission**: Large telemetry payloads are serialized with CBOR, compressed with `zlib`, split into CRC32-verified chunks, preceded by RTS/CTS channel reservation, and recovered with selective `CHUNK_NACK` retransmission rather than full-payload resends.
- **Two-Stage Underwater Vision Pipeline**: Motion-triggered frames from a NoIR camera pass through day/night channel compensation and CLAHE enhancement, YOLOv26 fish detection, FPN-ResNet18 contour segmentation, and a TorchScript DinoV2 + Sub-center ArcFace classifier covering 866 fish classes.
- **200 kHz Ultrasonic Sonar Profiling**: An ATmega328P + TUSS4470 analog front-end streams 1,800-sample acoustic envelopes at 250,000 baud to build waterfall echograms, estimate depth, and identify acoustic fish targets.
- **Regional Taxonomic Mapping and Forecasting**: The base station maps scientific classifications to BFAR MIMAROPA commodity profiles, combines sightings with seasonal availability windows and sonar biomass counts, and optionally queries the Gemini API for taxonomic cross-checking.
- **Offline-Ready Web Control Center**: A Flask/Waitress web server hosts live Leaflet GPS drift maps, D3 mesh topology graphs, Chart.js battery and telemetry histories, remote script dispatch, a scheduled job runner, and audit logs using locally bundled frontend libraries.

---

## System Architecture and Block Diagram

FishTrack is divided into three hardware and software tiers: autonomous floating buoy nodes (`buoy/`), microcontroller serial/RF bridges (`firmware/`), and the coastal base station (`base_station/`).

### Hardware Block Diagram

```mermaid
flowchart TB
    subgraph Buoy["Floating Buoy Node (BUOY-POSEIDON)"]
        direction TB

        subgraph Power["Power and Thermal Subsystem"]
            SOLAR["15W 12V Solar Panel"]
            MPPT["5A MPPT Solar Charger"]
            CELLS["LiFePO4 / 21700 Battery Bank"]
            UPS["Waveshare UPS HAT (E)<br/>I2C 0x2D"]
            COOL["Active-Low Cooling Relay<br/>BCM GPIO 16"]
            SOLAR --> MPPT --> CELLS --> UPS
        end

        RPI["Raspberry Pi 5 (8 GB)<br/>Buoy Mesh Daemon & Edge Inference"]
        UPS -->|5V Rail + I2C Telemetry| RPI
        RPI -->|Thermal Control| COOL

        subgraph Vision["Optical Vision Subsystem"]
            CAM["IMX519 / IMX708 NoIR Camera"]
            IRLED["10x 3W 940nm IR LED Ring<br/>BCM GPIO 17 Relay"]
            CAM -->|CSI| RPI
            RPI -->|Night Trigger| IRLED
        end

        subgraph Sonar["Acoustic Sonar Subsystem"]
            XDCR["200 kHz Ultrasonic Transducer"]
            TUSS["Arduino Uno R3 + TUSS4470 Shield"]
            XDCR <-->|Analog Pulse / Echo| TUSS
            TUSS -->|USB Serial 250000 Baud| RPI
        end

        subgraph Nav["Positioning and Wayfinder Subsystem"]
            GNSS["u-blox NEO-M8N GNSS"]
            NANO_GPS["Arduino Nano UART Bridge<br/>SoftwareSerial D4/D5"]
            NANO_LED["Arduino Nano 4-Ch Relay Bridge"]
            LEDS["3W R/G/Y/B Wayfinder Beacon"]
            GNSS -->|UART 9600 Baud| NANO_GPS -->|USB Serial| RPI
            RPI -->|USB Serial 9600 Baud| NANO_LED --> LEDS
        end

        subgraph BuoyRF["Buoy RF Front-End"]
            PICO_B["Raspberry Pi Pico (RP2040)<br/>Half-Duplex USB Bridge"]
            RFM_B["Adafruit RFM95W<br/>915 MHz, SF7, 125 kHz"]
            SPDT_B["HMC349 RF SPDT Switch"]
            PA_B["4W 915 MHz RF Power Amplifier"]
            ANT_B["915 MHz Omnidirectional Antenna"]

            RPI <-->|USB CDC 115200 Baud| PICO_B
            PICO_B <-->|SPI0| RFM_B
            PICO_B -->|GP10 / GP11| SPDT_B
            PICO_B -->|GP12 Active-Low Relay| PA_B
            RFM_B --> PA_B --> SPDT_B
            SPDT_B -->|RX Bypass| RFM_B
            SPDT_B <--> ANT_B
        end
    end

    subgraph Relay["Optional Intermediate Buoy Nodes"]
        RELAY_NODE["Peer Buoy Mesh Repeater<br/>TTL Decrement + Loop Check + Jitter Backoff"]
    end

    subgraph Base["Coastal Base Station (ATLAS - BASE_STATION)"]
        direction TB
        ANT_S["915 MHz Shore Antenna"]
        SPDT_S["HMC349 RF SPDT Switch + 4W PA"]
        RFM_S["Adafruit RFM95W Transceiver"]
        PICO_S["Raspberry Pi Pico (RP2040)<br/>Half-Duplex USB Bridge"]
        HOST["Base Station Host<br/>Python Mesh Engine & Priority TX Queue"]
        STORE["Local JSON Telemetry Store<br/>& In-Memory Bounded Deque Cache"]
        ANALYTICS["Analytics & BFAR Taxonomy Engine<br/>Heuristic Scorer + Optional Gemini API"]
        WEB["Flask / Waitress Web Server<br/>HTTP Port 8080"]

        ANT_S <--> SPDT_S <--> RFM_S <-->|SPI0| PICO_S
        PICO_S <-->|USB CDC 115200 Baud| HOST
        HOST <--> STORE
        STORE <--> ANALYTICS
        HOST <--> WEB
        ANALYTICS <--> WEB
    end

    ANT_B <-.->|915 MHz LoRa Direct Link| ANT_S
    ANT_B <-.->|Multi-Hop LoRa| RELAY_NODE
    RELAY_NODE <-.->|Multi-Hop LoRa| ANT_S
```

### Software Data Flow and Half-Duplex Mesh Sequence

Because each node uses an external 4 W RF power amplifier and an HMC349 SPDT antenna switch, radio operation is strictly half-duplex: the RP2040 bridge isolates the receiver path before energizing the TX amplifier, and powers down the amplifier before returning to continuous RX (`0x85`).

```mermaid
sequenceDiagram
    participant Op as Web Dashboard / Scheduler
    participant Base as Base Station (main.py)
    participant PicoS as Shore Pico Bridge
    participant Buoy as Buoy Node (main.py)
    participant Sub as Sensor Subprocess

    Op->>Base: Queue command (fish_detect / sonar / gps / battery)
    Base->>Base: Wait for clear channel (no active chunk RX / NAV)
    Base->>PicoS: TX -> SEND:command -> RX
    PicoS-->>Buoy: 915 MHz LoRa frame (MSG_TYPE_COMMAND)
    Buoy-->>Base: Jittered MSG_TYPE_CMD_ACK
    Buoy->>Sub: Spawn sensor pipeline subprocess
    Sub->>Sub: Capture data & write JSON output
    Sub-->>Buoy: Process exit (returncode 0)
    Buoy->>Buoy: Serialize CBOR + zlib compress + slice chunks
    Buoy-->>Base: MSG_TYPE_RTS (channel reservation duration)
    Base-->>Buoy: MSG_TYPE_CTS (set virtual carrier-sense NAV on peers)
    loop Per chunk
        Buoy-->>Base: MSG_TYPE_CHUNK (seq, total, CRC32, Base64 payload)
    end
    alt Missing chunks detected
        Base-->>Buoy: MSG_TYPE_CHUNK_NACK (missing_seqs)
        Buoy-->>Base: Selective retransmit of missing chunks
    end
    Base->>Base: Verify MD5 checksum, decompress CBOR, atomic disk write
    Base-->>Buoy: MSG_TYPE_CHUNK_ACK
    Base->>Op: Serve live telemetry & BFAR species predictions
```

---

## Hardware Assembly

The physical buoy hull is built around a sealed 40 L high-density drum stabilized by a weighted lower transducer dome and tire flotation collar, topped by a PVC mast carrying twin solar panels, dual 915 MHz antennas, and the wayfinder beacon.

| Upper Mast and RF Electronics | Hull Computing, Sonar, and Power Bay |
| :---: | :---: |
| <img src="docs/images/buoy_components_upper.png" alt="Upper Mast Components" width="100%" /> | <img src="docs/images/buoy_components_lower.png" alt="Hull Components" width="100%" /> |

| Side Structural Elevation | Underwater Camera and 200 kHz Transducer Dome |
| :---: | :---: |
| <img src="docs/images/buoy_side_elevation.png" alt="Buoy Side Elevation" width="100%" /> | <img src="docs/images/buoy_bottom_transducer.png" alt="Underwater Dome and Transducer" width="100%" /> |

---

## Repository Structure

```text
FISHTRACK/
├── base_station/                         # Shore-based control server and web dashboard
│   ├── main.py                           # Entry point: serial RX loop, maintenance, threads
│   ├── config.py                         # Serial, timing, mesh protocol, and path constants
│   ├── hardware.py                       # Half-duplex serial driver for RP2040 LoRa bridge
│   ├── logic.py                          # NetworkState, chunk reassembly, NACK/ACK routing
│   ├── scheduler.py                      # Priority TX queue and periodic command scheduler
│   ├── analytics.py                      # BFAR MIMAROPA taxonomy mapper and prediction engine
│   ├── server.py                         # Flask REST API and Waitress production server
│   ├── utils.py                          # Checksums, compression helpers, atomic JSON I/O
│   ├── requirements.txt                  # Python dependencies for the base station
│   ├── data/                             # Species profiles, taxonomy bridge, received logs
│   └── web/                              # HTML templates, CSS stylesheets, and JS modules
├── buoy/                                 # Raspberry Pi 5 edge daemon and sensor pipelines
│   ├── main.py                           # Buoy mesh controller and command dispatcher
│   ├── config.py                         # Node codename, serial device paths, and registry
│   ├── hardware.py                       # LoRa bridge, wayfinder relay, and I2C UPS readers
│   ├── mesh.py                           # Multi-hop forwarding, LRU dedup, chunk assembly
│   ├── executor.py                       # Subprocess runner and telemetry auto-dispatch
│   ├── requirements.txt                  # Python dependencies for the buoy node
│   ├── models/                           # Shared TorchScript and Ultralytics weights (Git LFS)
│   │   ├── detector_v26_n3/              # YOLOv26 fish object detector
│   │   ├── segmentator_fpn_res18_416_1/  # FPN-ResNet18 fish contour segmentor
│   │   ├── classification_model_v0.10.2/ # 866-class DinoV2 + Sub-center ArcFace classifier
│   │   └── sonar_detector/               # Echogram YOLO target detector
│   └── modules/
│       ├── cooling/                      # GPIO thermal fan/radiator relay daemon
│       ├── fish_detection/               # Motion-triggered NoIR capture + YOLO inference
│       ├── fish_species/                 # Segmentation + DinoV2 species classification
│       ├── fish_compile/                 # Merges detection counts and species labels
│       ├── gps/                          # NMEA-0183 GGA/RMC serial fix reader
│       ├── sonar/                        # 250k-baud TUSS4470 waterfall & acoustic detector
│       └── ups/                          # Waveshare UPS HAT (E) CLI and tray monitors
├── firmware/                             # Microcontroller firmware
│   ├── lora_usb_bridge/                  # MicroPython RP2040 LoRa + SPDT + PA controller
│   ├── gps_uart_bridge/                  # Arduino Nano SoftwareSerial GNSS bridge
│   └── led_relay_bridge/                 # Arduino Nano 4-channel wayfinder relay bridge
├── hardware/
│   └── led_driver_pcb/                   # Gerber fabrication archive and SVG layout for LED PCB
└── docs/
    ├── udev_serial_setup.md              # Linux udev rules guide for persistent USB naming
    └── images/                           # Hardware assembly diagrams and field capture samples
```

---

## Installation and Deployment

### Prerequisites

- **Git LFS** (required to pull `.pt` and `.ts` neural network weights in `buoy/models/`):
  ```bash
  git lfs install
  git lfs pull
  ```
- **Base Station**: Python 3.10+ on Linux, Windows, or macOS, with one Raspberry Pi Pico + RFM95W USB bridge attached.
- **Buoy Node**: Raspberry Pi 5 running 64-bit Raspberry Pi OS (Bookworm) with I2C enabled (`sudo raspi-config` -> Interface Options -> I2C), camera interface enabled, and Python 3.10+.

### 1. Flash Microcontroller Firmware

1. **LoRa USB Bridge (Base Station and Buoy)**: Copy [`firmware/lora_usb_bridge/pico_lora_bridge.py`](firmware/lora_usb_bridge/pico_lora_bridge.py) onto each RP2040 board as `main.py` using `mpremote` or Thonny.
2. **GPS UART Bridge (Buoy)**: Compile and upload [`firmware/gps_uart_bridge/gps_uart_bridge.ino`](firmware/gps_uart_bridge/gps_uart_bridge.ino) to the GPS Arduino Nano (`9600` baud).
3. **Wayfinder Relay Bridge (Buoy)**: Compile and upload [`firmware/led_relay_bridge/led_relay_bridge.ino`](firmware/led_relay_bridge/led_relay_bridge.ino) to the lighting Arduino Nano (`9600` baud).
4. **Persistent Device Paths (Linux)**: Follow [`docs/udev_serial_setup.md`](docs/udev_serial_setup.md) so USB serial ports remain fixed across reboots.

### 2. Set Up and Run the Base Station

```bash
cd base_station
python -m venv .venv
```

Activate the virtual environment and install dependencies:

```bash
# Linux / macOS
source .venv/bin/activate

# Windows PowerShell
.venv\Scripts\Activate.ps1

pip install -r requirements.txt
```

Optional: set `GEMINI_API_KEY` in your environment if you want Gemini taxonomic cross-checking and narrative insights enabled alongside the local BFAR heuristic scorer:

```bash
# Linux / macOS
export GEMINI_API_KEY="your_api_key_here"

# Windows PowerShell
$env:GEMINI_API_KEY="your_api_key_here"
```

Start the base station, specifying the serial port connected to the shore RP2040 LoRa bridge:

```bash
python main.py --port COM3 --web-port 8080
```

On Linux, pass the corresponding serial device (for example `--port /dev/ttyACM0`). Open `http://localhost:8080` in a browser to access the dashboard.

To preview the dashboard without attached LoRa hardware:

```bash
python server.py
```

### 3. Set Up and Run a Buoy Node

```bash
cd buoy
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

Verify `SERIAL_PORT` and `LIGHT_PORT` in [`buoy/config.py`](buoy/config.py), then start the buoy controller:

```bash
python3 main.py --port /dev/ttyACM0 --codename BUOY-POSEIDON
```

Individual sensor pipelines can also be invoked standalone for bench testing:

```bash
# Run fish detection on a directory of test images
python3 modules/fish_detection/fish_detect.py --input-folder ./samples --preview off

# Run sonar interface in simulation mode
python3 modules/sonar/echo_interface.py --simulate --preview off --time 30s

# Acquire a single GPS fix
python3 modules/gps/gps_reader.py /dev/ttyUSB0

# Start the CPU temperature cooling relay daemon
python3 modules/cooling/cooling_relay.py
```

---

## Communication Protocol

All LoRa packets are transmitted at `915 MHz` (`SF7`, `125 kHz` bandwidth, coding rate `4/5`, sync word `0x34`, `+20 dBm` `PA_BOOST` feeding the external 4 W amplifier) within the 255-byte SX1276/RFM95 FIFO limit.

| Packet Type | `type` Value | Purpose |
| :--- | :--- | :--- |
| Discovery Ping | `ping` | Broadcast by the base station to map reachable direct and relayed buoys. |
| Heartbeat | `alive` | Periodic buoy beacon reporting liveness when idle. |
| Acknowledgement | `ack` / `cmd_ack` | Confirms single-packet data receipt or remote command acceptance. |
| Channel Reservation | `rts` / `cts` | Reserves airtime prior to multi-chunk bursts and sets peer NAV timers. |
| Command Dispatch | `command` | Triggers `fish_detect`, `sonar`, `gps`, or `battery` jobs on a target buoy. |
| Shell Dispatch | `linux_cmd` | Executes an administrative command on a buoy with a 300 s timeout. |
| Command Status | `cmd_status` | Reports `running`, `completed`, or `error` state and exit code. |
| Single-Frame Data | `data` | Carries compact CBOR+zlib payloads that fit in a single LoRa frame. |
| Chunked Stream | `chunk` | Carries indexed Base64 slices with per-chunk `crc` and parent MD5 `checksum`. |
| Chunk Feedback | `chunk_ack` / `chunk_nack` | Confirms full reassembly or requests specific `missing_seqs` indices. |

---

## Field Evaluation Summary

During a 72-hour continuous coastal deployment in Marinduque, Philippines (`13.4821° N, 122.0533° E`), the prototype buoy maintained 9 to 10 tracked GNSS satellites with sub-meter horizontal drift stability and sustained power via its solar-charged LiFePO4 battery pack.

### Sample Edge Vision Identifications

<p align="center">
  <img src="docs/images/underwater_capture_sample.png" alt="Underwater Camera Sample Capture" width="640" />
</p>

| Capture File | UTC Time | Fish Count | Top Predicted Species | Combined Confidence | Direct Score | Retrieval Score |
| :--- | :---: | :---: | :--- | :---: | :---: | :---: |
| `19_02_2026_19_55_48.png` | `19:55` | 1 | *Bagre marinus* | 71.53% | 0.6382 | 0.7924 |
| `19_02_2026_08_35_16.png` | `08:35` | 2 | *Tylosurus crocodilus* | 70.70% | 0.6121 | 0.8018 |
| `20_02_2026_07_58_52.png` | `07:58` | 1 | *Salmo salar* | 67.23% | 0.5926 | 0.7519 |
| `17_02_2026_18_18_28.png` | `18:18` | 2 | *Anguilla rostrata* | 65.05% | 0.5944 | 0.7066 |
| `18_02_2026_08_29_08.png` | `08:29` | 1 | *Caranx hippos* | 64.59% | 0.5496 | 0.7422 |

### Sonar Depth Calibration

For the 200 kHz transducer sampled at $t_{\text{sample}} = 13.2\ \mu\text{s}$ with sound speed $v_{\text{sound}} = 1500\text{ m/s}$ in seawater, per-sample range resolution is:

$$\Delta d = \frac{v_{\text{sound}} \cdot t_{\text{sample}}}{2} = 0.99\text{ cm}$$

giving a 1,800-sample envelope window of $17.82\text{ m}$, evaluated against measured reference depths via:

$$\text{Absolute Error} = |D_{\text{measured}} - D_{\text{sonar}}|, \qquad \text{Relative Error (\%)} = \frac{|D_{\text{measured}} - D_{\text{sonar}}|}{D_{\text{measured}}} \times 100$$

---

## Published Research and Citation

If you use FishTrack, its hardware designs, or its mesh telemetry code in academic or applied fisheries work, please cite the published paper:

> Regio, E. J. P., Laureles, C. V., Rioveros, D. R., Quing, C. J. G., Panuelos, R. P. R., Pardilla, A. P., Mantala, K. M. P., & Manlapaz, P. A. C. (2026). *FishTrack: Design and Deployment of a Cloud-Based SONAR Buoy Network with LoRa and GPS for Real-Time Mapping and Identification of Fish Hotspots in Coastal Waters*. Zenodo. https://doi.org/10.5281/zenodo.20716345

```bibtex
@article{regio2026fishtrack,
  title   = {FishTrack: Design and Deployment of a Cloud-Based SONAR Buoy Network with LoRa and GPS for Real-Time Mapping and Identification of Fish Hotspots in Coastal Waters},
  author  = {Regio, Ervin James P. and Laureles, Charlouel V. and Rioveros, Dyanna R. and Quing, Christel Joy G. and Panuelos, Renz Paul R. and Pardilla, Althea P. and Mantala, Kirk Mathew P. and Manlapaz, Perry Angelo C.},
  year    = {2026},
  publisher = {Zenodo},
  doi     = {10.5281/zenodo.20716345},
  url     = {https://doi.org/10.5281/zenodo.20716345}
}
```

---

## Acknowledgments and Credits

- **Bureau of Fisheries and Aquatic Resources (BFAR) MIMAROPA**: Regional species commodity lists, seasonal availability records, and municipal distribution data provided by the Department of Agriculture - BFAR Regional Fisheries Office MIMAROPA, Provincial Fishery Office, Boac, Marinduque (Noted by Joel G. Malabana, OIC, PFO).
- **Open Echo Project**: Ultrasonic TUSS4470 envelope acquisition and serial framing adapted from [Neumi/open_echo](https://github.com/Neumi/open_echo).
- **Fishial.AI**: Open-source fish segmentation and metric-learning classification models adapted from [fishial/fish-identification](https://github.com/fishial/fish-identification).

---

## License

Released under the [MIT License](LICENSE).
