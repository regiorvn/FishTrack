import cv2
import numpy as np
import json
import dataclasses
import os
import sys
import signal
from datetime import datetime, timedelta
from pathlib import Path
import threading
import queue
from typing import Dict, List, Tuple, Optional, Union
import torch
import atexit
import argparse
import time
import re
import subprocess

try:
    from ultralytics import YOLO
    ULTRALYTICS_AVAILABLE = True
except ImportError:
    ULTRALYTICS_AVAILABLE = False

try:
    from picamera2 import Picamera2
    PICAMERA2_AVAILABLE = True
    USING_PICAMERA2 = True
except ImportError:
    PICAMERA2_AVAILABLE = False
    USING_PICAMERA2 = False

IMAGE_EXTENSIONS = {'.jpg', '.jpeg', '.png', '.bmp', '.tiff', '.tif', '.webp'}

try:
    import gpiod
    GPIO_AVAILABLE = True
    USING_GPIOD = True
    
    GPIOD_VERSION = getattr(gpiod, '__version__', '1.0')
    GPIOD_V2 = GPIOD_VERSION.startswith('2.')
    
    print(f"gpiod library loaded (version {GPIOD_VERSION})")
except ImportError:
    try:
        import RPi.GPIO as GPIO
        GPIO_AVAILABLE = True
        USING_GPIOD = False
        GPIOD_V2 = False
        print("Using RPi.GPIO (legacy)")
    except ImportError:
        GPIO_AVAILABLE = False
        USING_GPIOD = False
        GPIOD_V2 = False
        print("No GPIO library available - relay control disabled")

IR_RELAY_PIN = 17
SUNSET_HOUR = 18
SUNRISE_HOUR = 6

chip = None
relay_line = None
relay_request = None

def find_gpiochip():
    """Auto-detect the correct gpiochip for Raspberry Pi - handles symlinks"""
    chip_names = ['gpiochip4', 'gpiochip0', 'gpiochip1', 'gpiochip2']
    
    for chip_name in chip_names:
        chip_path = f'/dev/{chip_name}'
        if os.path.exists(chip_path):
            real_path = os.path.realpath(chip_path)
            real_chip_name = os.path.basename(real_path)
            
            try:
                if GPIOD_V2:
                    test_chip = gpiod.Chip(real_path)
                    num_lines = test_chip.get_info().num_lines
                    test_chip.close()
                else:
                    test_chip = gpiod.Chip(real_chip_name)
                    num_lines = test_chip.num_lines()
                    test_chip.close()
                
                if num_lines >= 28:
                    if chip_name != real_chip_name:
                        print(f"Found GPIO chip: {chip_name} -> {real_chip_name} ({num_lines} lines)")
                    else:
                        print(f"Found GPIO chip: {chip_name} ({num_lines} lines)")
                    return real_chip_name
            except Exception as e:
                print(f"  Failed to open {chip_name}: {e}")
                continue
    
    if os.path.exists('/dev'):
        try:
            print("\nAvailable GPIO devices:")
            for item in os.listdir('/dev'):
                if item.startswith('gpiochip'):
                    real = os.path.realpath(f'/dev/{item}')
                    print(f"  - {item} -> {os.path.basename(real)}")
        except Exception:
            pass
    
    return None

@dataclasses.dataclass
class QualityReport:
    """Result of a per-frame camera quality analysis."""
    blur_score:       float
    noise_score:      float
    brightness:       float
    contrast:         float
    overexposure_pct: float
    color_cast:       str
    issues:           List[str]
    is_ok:            bool
    noir_mode:        bool

class CameraQualityAnalyzer:
    """
    Per-frame image quality checker for the IMX519 Arducam NoIR camera.

    Detects: blur, noise, darkness/murkiness, overexposure, low-contrast/fogging,
    and colour cast (algae bloom, sediment, IR saturation).

    Policy  : WARN only — inference is NEVER skipped.
    Thresholds: underwater thresholds activate automatically when NoIR night
                mode is on (darker + bluer water compensated).
    """

    STD: Dict[str, float] = dict(
        blur_threshold=80.0,
        noise_threshold=25.0,
        brightness_min=30.0,
        brightness_max=220.0,
        contrast_min=20.0,
        color_cast_ratio=1.8,
    )

    UW: Dict[str, float] = dict(
        blur_threshold=50.0,
        noise_threshold=35.0,
        brightness_min=15.0,
        brightness_max=230.0,
        contrast_min=12.0,
        color_cast_ratio=2.2,
    )

    def __init__(self):
        pass

    @staticmethod
    def _blur_score(gray: np.ndarray) -> float:
        """Laplacian variance: high=sharp, low=blurry."""
        return float(cv2.Laplacian(gray, cv2.CV_64F).var())

    @staticmethod
    def _noise_score(gray: np.ndarray) -> float:
        """Gaussian residual std dev: high=noisy."""
        blurred = cv2.GaussianBlur(gray, (5, 5), 0)
        residual = cv2.absdiff(gray, blurred)
        return float(np.std(residual))

    @staticmethod
    def _brightness(gray: np.ndarray) -> float:
        return float(np.mean(gray))

    @staticmethod
    def _contrast(gray: np.ndarray) -> float:
        return float(np.std(gray))

    @staticmethod
    def _overexposure_pct(gray: np.ndarray) -> float:
        return float(np.sum(gray >= 250) / max(gray.size, 1))

    @staticmethod
    def _color_cast(bgr: np.ndarray, ratio_threshold: float) -> str:
        b_m = float(np.mean(bgr[:, :, 0]))
        g_m = float(np.mean(bgr[:, :, 1]))
        r_m = float(np.mean(bgr[:, :, 2]))
        total = b_m + g_m + r_m
        if total < 1.0:
            return "none"
        avg = total / 3.0
        channels = {"blue": b_m, "green": g_m, "red": r_m}
        dominant = max(channels, key=channels.get)
        if channels[dominant] / max(avg, 1e-6) > ratio_threshold:
            return dominant
        return "none"

    def analyze(self, frame: np.ndarray,
                noir_mode: bool = False,
                underwater: bool = False) -> QualityReport:
        """
        Run all quality checks and return a QualityReport.
        Underwater thresholds apply automatically when noir_mode=True.
        Inference is NEVER skipped regardless of the result.
        """
        use_uw = underwater or noir_mode
        th = self.UW if use_uw else self.STD

        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)

        blur   = self._blur_score(gray)
        noise  = self._noise_score(gray)
        bright = self._brightness(gray)
        contr  = self._contrast(gray)
        overex = self._overexposure_pct(gray)
        cast   = self._color_cast(frame, th["color_cast_ratio"])

        issues: List[str] = []
        if blur   < th["blur_threshold"]:   issues.append("BLURRY")
        if noise  > th["noise_threshold"]:  issues.append("NOISY")
        if bright < th["brightness_min"]:   issues.append("DARK")
        if bright > th["brightness_max"]:   issues.append("OVEREXPOSED")
        if contr  < th["contrast_min"]:     issues.append("LOW_CONTRAST")
        if cast   != "none":                issues.append(f"COLOR_CAST_{cast.upper()}")

        return QualityReport(
            blur_score=round(blur, 2),
            noise_score=round(noise, 2),
            brightness=round(bright, 2),
            contrast=round(contr, 2),
            overexposure_pct=round(overex, 6),
            color_cast=cast,
            issues=issues,
            is_ok=(len(issues) == 0),
            noir_mode=noir_mode,
        )

    def overlay_hud(self, frame: np.ndarray, report: QualityReport) -> np.ndarray:
        """
        Draws a colour-coded quality bar on rows 35-65 of the preview frame.
          Green  = metric OK
          Red    = metric FAILED
          Blue   = informational (NoIR mode, upscale active)
          Yellow = overall WARN summary
        """
        h, w = frame.shape[:2]
        font = cv2.FONT_HERSHEY_SIMPLEX
        fs, ft = 0.42, 1
        y_top, y_bot = 35, 65

        strip = frame.copy()
        cv2.rectangle(strip, (0, y_top), (w, y_bot), (15, 15, 15), -1)
        cv2.addWeighted(strip, 0.75, frame, 0.25, 0, frame)

        GREEN  = (0, 210,  80)
        RED    = (30,  50, 220)
        YELLOW = (0,  200, 220)
        BLUE   = (220, 140,  0)

        def _ok(issue_key: str) -> Tuple[int, int, int]:
            return GREEN if issue_key not in report.issues else RED

        badges: List[Tuple[str, Tuple[int, int, int]]] = []

        badges.append(("[NoIR:NIGHT]" if report.noir_mode else "[NoIR:DAY]", BLUE))

        badges.append((f"BLR:{report.blur_score:.0f}",  _ok("BLURRY")))
        badges.append((f"NSE:{report.noise_score:.0f}", _ok("NOISY")))
        brt_issue = "DARK" if "DARK" in report.issues else "OVEREXPOSED"
        badges.append((f"BRT:{report.brightness:.0f}",  _ok(brt_issue)))
        badges.append((f"CTR:{report.contrast:.0f}",    _ok("LOW_CONTRAST")))
        if report.color_cast != "none":
            badges.append((f"CAST:{report.color_cast.upper()}", RED))

        if report.is_ok:
            badges.append(("[OK]", GREEN))
        else:
            short = ",".join(report.issues[:2])
            if len(report.issues) > 2:
                short += f"+{len(report.issues) - 2}"
            badges.append((f"[WARN:{short}]", YELLOW))

        x = 6
        for text, color in badges:
            (tw, _), _ = cv2.getTextSize(text, font, fs, ft)
            cv2.putText(frame, text, (x, y_bot - 8), font, fs, color, ft, cv2.LINE_AA)
            x += tw + 10
            if x > w - 40:
                break

        return frame

class NoIRProcessor:
    """
    IMX519 Arducam NoIR camera correction pipeline (always-on).

    Automatically switches between night (IR-LED active) and day pipelines
    based on the relay state passed to process().

    Night pipeline : channel remap  ->  CLAHE  ->  bilateral denoise
    Day pipeline   : light channel remap  ->  CLAHE
    """

    def __init__(self, clahe_clip: float = 2.0, clahe_grid: int = 8):
        self.clahe = cv2.createCLAHE(
            clipLimit=clahe_clip,
            tileGridSize=(clahe_grid, clahe_grid)
        )
        print("NoIR processor initialised (IMX519 Arducam, always-on)")

    def process(self, frame: np.ndarray, is_night: bool = False) -> np.ndarray:
        """Apply full NoIR correction. is_night=True selects the IR-LED pipeline."""
        if is_night:
            frame = self._remap_night(frame)
            frame = self._apply_clahe(frame)
            frame = self._denoise_ir(frame)
        else:
            frame = self._remap_day(frame)
            frame = self._apply_clahe(frame)
        return frame

    @staticmethod
    def _remap_night(frame: np.ndarray) -> np.ndarray:
        """IR LEDs active: suppress IR-blown red channel, boost green visibility."""
        b, g, r = cv2.split(frame.astype(np.float32))
        r = np.clip(r * 0.50, 0, 255)
        g = np.clip(g * 1.20, 0, 255)
        return cv2.merge([b, g, r]).astype(np.uint8)

    @staticmethod
    def _remap_day(frame: np.ndarray) -> np.ndarray:
        """Daytime: compensate the pinkish tint caused by missing IR-cut filter."""
        b, g, r = cv2.split(frame.astype(np.float32))
        r = np.clip(r * 0.85, 0, 255)
        g = np.clip(g * 1.05, 0, 255)
        b = np.clip(b * 1.10, 0, 255)
        return cv2.merge([b, g, r]).astype(np.uint8)

    def _apply_clahe(self, frame: np.ndarray) -> np.ndarray:
        """CLAHE on the luminance channel (YCrCb colour space)."""
        ycrcb = cv2.cvtColor(frame, cv2.COLOR_BGR2YCrCb)
        y, cr, cb = cv2.split(ycrcb)
        y_eq = self.clahe.apply(y)
        return cv2.cvtColor(cv2.merge([y_eq, cr, cb]), cv2.COLOR_YCrCb2BGR)

    @staticmethod
    def _denoise_ir(frame: np.ndarray) -> np.ndarray:
        """Bilateral filter: removes IR sensor grain while preserving edges."""
        return cv2.bilateralFilter(frame, 9, 75, 75)

class EnhancedRelayControl:
    """Enhanced relay control with clear active-low logic"""
    
    def __init__(self):
        self.relay_state = None
        self.gpio_available = GPIO_AVAILABLE
        self.using_gpiod = USING_GPIOD
        self.gpiod_v2 = GPIOD_V2
        
    def relay_setup(self):
        """Setup GPIO relay - Works with gpiod v1.x, v2.x, and RPi.GPIO"""
        global chip, relay_line, relay_request
        
        if not self.gpio_available:
            print("GPIO not available - skipping relay setup")
            return False
        
        try:
            if self.using_gpiod:
                chip_name = find_gpiochip()
                
                if not chip_name:
                    raise Exception("No suitable gpiochip found")
                
                if self.gpiod_v2:
                    from gpiod.line import Direction, Value
                    relay_request = gpiod.request_lines(
                        f"/dev/{chip_name}",
                        consumer="fishtrack",
                        config={
                            IR_RELAY_PIN: gpiod.LineSettings(
                                direction=Direction.OUTPUT,
                                output_value=Value.ACTIVE
                            )
                        }
                    )
                    self.relay_state = False
                    print(f"GPIO relay initialized on pin {IR_RELAY_PIN} using {chip_name} (gpiod v2)")
                    print(f"  Initial state: OFF (GPIO HIGH)")
                    
                else:
                    chip = gpiod.Chip(chip_name)
                    relay_line = chip.get_line(IR_RELAY_PIN)
                    relay_line.request(
                        consumer="fishtrack",
                        type=gpiod.LINE_REQ_DIR_OUT,
                        default_vals=[1]
                    )
                    self.relay_state = False
                    print(f"GPIO relay initialized on pin {IR_RELAY_PIN} using {chip_name} (gpiod v1)")
                    print(f"  Initial state: OFF (GPIO HIGH)")
            else:
                GPIO.setmode(GPIO.BCM)
                GPIO.setup(IR_RELAY_PIN, GPIO.OUT)
                GPIO.output(IR_RELAY_PIN, GPIO.HIGH)
                self.relay_state = False
                print(f"GPIO relay initialized on pin {IR_RELAY_PIN} (RPi.GPIO)")
                print(f"  Initial state: OFF (GPIO HIGH)")
            
            return True
        
        except Exception as e:
            print(f"GPIO initialization failed: {e}")
            print("  Running without relay control")
            self.gpio_available = False
            return False

    def relay_on(self):
        """Turn relay ON (Active-Low: GPIO LOW)"""
        global relay_line, relay_request
        
        if not self.gpio_available or self.relay_state is True:
            return
        
        try:
            if self.using_gpiod:
                if self.gpiod_v2:
                    from gpiod.line import Value
                    if relay_request:
                        relay_request.set_value(IR_RELAY_PIN, Value.INACTIVE)
                        self.relay_state = True
                        print("IR LED RELAY -> ON (GPIO LOW)")
                else:
                    if relay_line:
                        relay_line.set_value(0)
                        self.relay_state = True
                        print("IR LED RELAY -> ON (GPIO LOW)")
            else:
                GPIO.output(IR_RELAY_PIN, GPIO.LOW)
                self.relay_state = True
                print("IR LED RELAY -> ON (GPIO LOW)")
                
        except Exception as e:
            print(f"Failed to turn relay ON: {e}")
            self.relay_state = None

    def relay_off(self):
        """Turn relay OFF (Active-Low: GPIO HIGH)"""
        global relay_line, relay_request
        
        if not self.gpio_available or self.relay_state is False:
            return
        
        try:
            if self.using_gpiod:
                if self.gpiod_v2:
                    from gpiod.line import Value
                    if relay_request:
                        relay_request.set_value(IR_RELAY_PIN, Value.ACTIVE)
                        self.relay_state = False
                        print("IR LED RELAY -> OFF (GPIO HIGH)")
                else:
                    if relay_line:
                        relay_line.set_value(1)
                        self.relay_state = False
                        print("IR LED RELAY -> OFF (GPIO HIGH)")
            else:
                GPIO.output(IR_RELAY_PIN, GPIO.HIGH)
                self.relay_state = False
                print("IR LED RELAY -> OFF (GPIO HIGH)")
                
        except Exception as e:
            print(f"Failed to turn relay OFF: {e}")
            self.relay_state = None

    def relay_cleanup(self):
        """Cleanup GPIO resources and ensure relay is OFF"""
        global chip, relay_line, relay_request
        
        if not self.gpio_available:
            return
        
        try:
            self.relay_off()
            
            if self.using_gpiod:
                if self.gpiod_v2:
                    if relay_request:
                        relay_request.release()
                        relay_request = None
                        print("GPIO cleaned up (gpiod v2)")
                else:
                    if relay_line:
                        relay_line.release()
                        relay_line = None
                    if chip:
                        chip.close()
                        chip = None
                    print("GPIO cleaned up (gpiod v1)")
            else:
                GPIO.cleanup()
                print("GPIO cleaned up (RPi.GPIO)")
            
            self.relay_state = None
            
        except Exception as e:
            print(f"Error during GPIO cleanup: {e}")

    def get_relay_status(self) -> str:
        """Get human-readable relay status"""
        if not self.gpio_available:
            return "UNAVAILABLE"
        elif self.relay_state is True:
            return "ON (GPIO LOW)"
        elif self.relay_state is False:
            return "OFF (GPIO HIGH)"
        else:
            return "UNKNOWN"

class MotionDetector:
    """
    Handles image input and motion detection filtering.
    Supports folder mode (--input-folder) and live camera mode.
    """
    def __init__(self, capture_folder: str = "captures",
                 motion_threshold: int = 5000,
                 min_area: int = 500,
                 sensitivity: int = 25,
                 camera_mode: str = "IMX519",
                 preview_enabled: bool = True,
                 input_folder: Optional[str] = None):
        self.capture_folder = Path(capture_folder)
        self.capture_folder.mkdir(exist_ok=True)
        self.motion_threshold = motion_threshold
        self.min_area = min_area
        self.sensitivity = sensitivity
        self.camera_mode = camera_mode
        self.preview_enabled = preview_enabled
        self.previous_frame = None
        self.camera = None
        self.capture_paused = False

        self.input_folder = Path(input_folder) if input_folder else None
        self.folder_images: List[Path] = []
        self.folder_index: int = 0

    def initialize_camera(self) -> bool:
        if self.input_folder is not None:
            return self._initialize_folder()
        return self._initialize_picamera()

    def _initialize_folder(self) -> bool:
        if not self.input_folder.exists():
            print(f"Error: input folder does not exist: {self.input_folder}")
            return False

        self.folder_images = sorted([
            p for p in self.input_folder.iterdir()
            if p.is_file() and p.suffix.lower() in IMAGE_EXTENSIONS
        ])

        if not self.folder_images:
            print(f"Error: no images found in {self.input_folder}")
            print(f"  Supported formats: {', '.join(sorted(IMAGE_EXTENSIONS))}")
            return False

        print(f"Folder input mode: found {len(self.folder_images)} image(s) in {self.input_folder}")
        self.folder_index = 0
        return True

    def _initialize_picamera(self) -> bool:
        if PICAMERA2_AVAILABLE:
            try:
                self.camera = Picamera2()
                config = self.camera.create_preview_configuration(
                    main={"size": (640, 480), "format": "RGB888"},
                    controls={"FrameRate": 30}
                )
                self.camera.configure(config)
                self.camera.start()
                time.sleep(2)
                print(f"Camera initialised: IMX519 Arducam NoIR ({self.camera_mode} mode)")
                return True
            except Exception as e:
                print(f"Error initialising Picamera2: {e}")

        try:
            self.camera = cv2.VideoCapture(0)
            if self.camera.isOpened():
                print("Camera initialised: OpenCV VideoCapture(0)")
                return True
            else:
                print("Error: Could not open VideoCapture device")
                return False
        except Exception as e:
            print(f"Error initialising OpenCV VideoCapture: {e}")
            return False

    def read_frame(self) -> Tuple[bool, Optional[np.ndarray]]:
        if self.input_folder is not None:
            return self._read_folder_frame()
        return self._read_camera_frame()

    def _read_folder_frame(self) -> Tuple[bool, Optional[np.ndarray]]:
        if self.folder_index >= len(self.folder_images):
            return False, None

        img_path = self.folder_images[self.folder_index]
        self.folder_index += 1

        frame = cv2.imread(str(img_path))
        if frame is None:
            print(f"Warning: could not read image {img_path} — skipping")
            return self._read_folder_frame()

        print(f"[{self.folder_index}/{len(self.folder_images)}] Reading: {img_path.name}")
        return True, frame

    def _read_camera_frame(self) -> Tuple[bool, Optional[np.ndarray]]:
        if PICAMERA2_AVAILABLE and isinstance(self.camera, Picamera2):
            try:
                frame = self.camera.capture_array()
                frame_bgr = cv2.cvtColor(frame, cv2.COLOR_RGB2BGR)
                return True, frame_bgr
            except Exception as e:
                print(f"Error reading camera frame: {e}")
                return False, None
        elif isinstance(self.camera, cv2.VideoCapture):
            ret, frame = self.camera.read()
            return ret, frame
        return False, None

    def detect_motion(self, frame: np.ndarray) -> Tuple[bool, np.ndarray]:
        if self.input_folder is not None:
            return True, frame

        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        gray = cv2.GaussianBlur(gray, (21, 21), 0)

        if self.previous_frame is None:
            self.previous_frame = gray
            return False, frame

        frame_delta = cv2.absdiff(self.previous_frame, gray)
        thresh = cv2.threshold(frame_delta, self.sensitivity, 255, cv2.THRESH_BINARY)[1]
        thresh = cv2.dilate(thresh, None, iterations=2)

        contours, _ = cv2.findContours(thresh.copy(),
                                       cv2.RETR_EXTERNAL,
                                       cv2.CHAIN_APPROX_SIMPLE)

        motion_detected = False
        for contour in contours:
            if cv2.contourArea(contour) < self.min_area:
                continue
            motion_detected = True
            break

        self.previous_frame = gray
        return motion_detected, frame

    def capture_snapshot(self, frame: np.ndarray,
                         source_name: Optional[str] = None) -> str:
        timestamp = datetime.now().strftime("%d_%m_%Y_%H_%M_%S_%f")

        if self.input_folder is not None and source_name:
            stem = Path(source_name).stem
            suffix = Path(source_name).suffix or '.jpg'
            filename = f"{timestamp}_{stem}{suffix}"
        else:
            filename = f"{timestamp}.jpg"

        filepath = self.capture_folder / filename
        cv2.imwrite(str(filepath), frame)
        return filename

    def release(self):
        if self.camera:
            try:
                if PICAMERA2_AVAILABLE and isinstance(self.camera, Picamera2):
                    self.camera.stop()
                    self.camera.close()
                elif isinstance(self.camera, cv2.VideoCapture):
                    self.camera.release()
                print("Camera released")
            except Exception:
                pass

class YOLOAnalyzer:
    """Handles YOLO Object Detection supporting Ultralytics YOLO & TorchScript models."""
    
    def __init__(self, model_path: str, labels_path: str, info_path: str = "info.json",
                 capture_folder: str = "captures",
                 output_folder: str = "output",
                 data_json_path: str = "data/fish_detect_results.json",
                 confidence_threshold: float = 0.25,
                 input_size: int = 640):
        self.capture_folder = Path(capture_folder)
        self.output_folder = Path(output_folder)
        self.output_folder.mkdir(parents=True, exist_ok=True)
        self.annotated_folder = self.output_folder.parent / (self.output_folder.name + "_annotated")
        self.annotated_folder.mkdir(parents=True, exist_ok=True)
        self.data_json_path = Path(data_json_path)
        if self.data_json_path.parent != Path('.'):
            self.data_json_path.parent.mkdir(parents=True, exist_ok=True)
            
        self.confidence_threshold = confidence_threshold
        self.input_size = input_size
        self.device = 'cuda' if torch.cuda.is_available() else 'cpu'
        self.data_lock = threading.Lock()
        
        self.model_info = self._load_info_json(info_path)
        self.input_size = self.model_info.get("input_img_size", input_size)
        self.model_name = self.model_info.get("model", "YOLO26 nano")
        self.version = self.model_info.get("version", 3)
        
        self._initialize_data_json()
        
        self.labels = self._load_labels(labels_path)
        print(f"Loaded {len(self.labels)} class labels: {self.labels}")
        
        self.model_type = None
        self.model = self._load_model(model_path)
        self.color_palette = self._generate_color_palette()

    def _load_info_json(self, info_path: str) -> Dict:
        p = Path(info_path)
        if not p.exists() and (Path(__file__).parent / "info.json").exists():
            p = Path(__file__).parent / "info.json"
        
        if p.exists():
            try:
                with open(p, 'r') as f:
                    return json.load(f)
            except Exception as e:
                print(f"Warning: could not read info.json: {e}")
        return {"version": 3, "model": "YOLO26 nano", "input_img_size": 640}

    def _load_labels(self, labels_path: str) -> Dict[str, str]:
        p = Path(labels_path)
        if not p.exists() and (Path(__file__).parent / "labels.json").exists():
            p = Path(__file__).parent / "labels.json"
            
        if p.exists():
            try:
                with open(p, 'r') as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    return data
                elif isinstance(data, list):
                    return {str(i): label for i, label in enumerate(data)}
            except Exception as e:
                print(f"Warning: could not parse {p}: {e}")
        return {"0": "Fish"}

    def _safe_delete(self, path: Path):
        try:
            if path.exists():
                path.unlink()
                print(f"Deleted: {path}")
        except Exception as e:
            print(f"Failed to delete {path}: {e}")
    
    def _initialize_data_json(self):
        if not self.data_json_path.exists():
            initial_data = {
                "Version": self.version,
                "Model": self.model_name,
                "Input Img Size": self.input_size,
                "detections": []
            }
            with open(self.data_json_path, 'w') as f:
                json.dump(initial_data, f, indent=2)
            print(f"Created results json at {self.data_json_path}")
    
    def _load_model(self, model_path: str):
        p = Path(model_path)
        if not p.exists():
            script_relative = Path(__file__).parent / model_path
            if script_relative.exists():
                p = script_relative
            else:
                default_loc = Path(__file__).resolve().parent.parent.parent / "models" / "detector_v26_n3" / "model.pt"
                if default_loc.exists():
                    p = default_loc
        
        model_str = str(p)
        print(f"Loading model from: {model_str}")
        
        if ULTRALYTICS_AVAILABLE:
            try:
                model = YOLO(model_str)
                self.model_type = 'ultralytics'
                print(f"Loaded Ultralytics YOLO model on device '{self.device}'")
                return model
            except Exception as e:
                print(f"Ultralytics load notice: {e}, attempting TorchScript JIT fallback...")

        try:
            model = torch.jit.load(model_str, map_location=self.device)
            model.eval()
            self.model_type = 'torchscript'
            print(f"Loaded TorchScript model on device '{self.device}'")
            return model
        except Exception as e:
            print(f"Failed to load model from {model_str}: {e}")
            return None

    def _preprocess_image(self, img: np.ndarray) -> torch.Tensor:
        """Preprocess image for TorchScript YOLO inference."""
        img_resized = cv2.resize(img, (self.input_size, self.input_size))
        img_rgb = cv2.cvtColor(img_resized, cv2.COLOR_BGR2RGB)
        img_tensor = torch.from_numpy(img_rgb).float() / 255.0
        img_tensor = img_tensor.permute(2, 0, 1).unsqueeze(0)
        return img_tensor.to(self.device)

    def _postprocess_detections(self, output, orig_shape: Tuple[int, int]) -> List[Dict]:
        """Post-process TorchScript YOLO model output tensor."""
        detections = []
        orig_h, orig_w = orig_shape[:2]

        if isinstance(output, (tuple, list)):
            output = output[0]
        if isinstance(output, torch.Tensor):
            output = output.cpu().numpy()
        if len(output.shape) == 3:
            output = output[0]

        if output.shape[1] >= 6:
            confidences = output[:, 4]
            mask = confidences > self.confidence_threshold
            filtered = output[mask]

            for det in filtered:
                x1, y1, x2, y2, conf, cls = det[:6]
                x1 = max(0, min(orig_w, int(round(x1 * orig_w / self.input_size))))
                y1 = max(0, min(orig_h, int(round(y1 * orig_h / self.input_size))))
                x2 = max(0, min(orig_w, int(round(x2 * orig_w / self.input_size))))
                y2 = max(0, min(orig_h, int(round(y2 * orig_h / self.input_size))))

                class_id = int(cls)
                label = self.labels.get(str(class_id), f"class_{class_id}")

                detections.append({
                    "label": label,
                    "confidence_score": float(round(conf, 4)),
                    "bounding_box": [x1, y1, max(0, x2 - x1), max(0, y2 - y1)]
                })

        return detections

    def _generate_color_palette(self) -> Dict[str, Tuple[int, int, int]]:
        colors = {}
        np.random.seed(42)
        for label_id, label_name in self.labels.items():
            colors[label_name] = tuple(np.random.randint(50, 255, 3).tolist())
        if "Fish" not in colors:
            colors["Fish"] = (0, 255, 0)
        return colors

    def _append_to_data_json(self, detection_entry: Dict):
        with self.data_lock:
            try:
                data = {}
                if self.data_json_path.exists():
                    with open(self.data_json_path, 'r') as f:
                        data = json.load(f)
                
                if "Version" not in data:
                    data["Version"] = self.version
                if "Model" not in data:
                    data["Model"] = self.model_name
                if "Input Img Size" not in data:
                    data["Input Img Size"] = self.input_size
                if "detections" not in data:
                    data["detections"] = []
                
                data["detections"].append(detection_entry)
                
                with open(self.data_json_path, 'w') as f:
                    json.dump(data, f, indent=2)
            except Exception as e:
                print(f"Error updating data.json: {e}")

    def analyze_image(self, image_name: str, frame_meta: Optional[Dict] = None) -> Optional[Dict]:
        image_path = self.capture_folder / image_name
        
        if not image_path.exists():
            print(f"Image not found: {image_name}")
            self._safe_delete(image_path)
            return None

        if self.model is None:
            print(f"Model not loaded, skipping {image_name}")
            self._safe_delete(image_path)
            return None
        
        original_img = cv2.imread(str(image_path))
        if original_img is None:
            print(f"Failed to read image: {image_name}")
            self._safe_delete(image_path)
            return None
        
        orig_h, orig_w = original_img.shape[:2]
        detections = []

        try:
            if self.model_type == 'ultralytics':
                results = self.model.predict(
                    source=original_img,
                    imgsz=self.input_size,
                    conf=self.confidence_threshold,
                    device=self.device,
                    verbose=False
                )
                
                if len(results) > 0 and results[0].boxes is not None:
                    boxes_data = results[0].boxes.data.cpu().numpy()
                    for box in boxes_data:
                        x1, y1, x2, y2, conf, cls = box[:6]
                        class_id = int(cls)
                        label = self.labels.get(str(class_id), f"class_{class_id}")
                        
                        ix1, iy1 = int(round(x1)), int(round(y1))
                        iw, ih = int(round(x2 - x1)), int(round(y2 - y1))
                        
                        detections.append({
                            "label": label,
                            "confidence_score": float(round(conf, 4)),
                            "bounding_box": [ix1, iy1, iw, ih]
                        })
                        
            elif self.model_type == 'torchscript':
                img_tensor = self._preprocess_image(original_img)
                with torch.no_grad():
                    output = self.model(img_tensor)
                detections = self._postprocess_detections(output, (orig_h, orig_w))

            print(f"Detected {len(detections)} object(s) in {image_name}")

        except Exception as e:
            print(f"Error during inference on {image_name}: {e}")
            import traceback
            traceback.print_exc()
            self._safe_delete(image_path)
            return None

        annotated_img = original_img.copy()
        
        for idx, detection in enumerate(detections):
            x, y, width, height = detection["bounding_box"]
            label = detection["label"]
            confidence = detection["confidence_score"]
            color = self.color_palette.get(label, (0, 255, 0))
            
            cv2.rectangle(annotated_img, (x, y), (x + width, y + height), color, 3)
            
            label_text = f"{label} {confidence:.1%}"
            font = cv2.FONT_HERSHEY_SIMPLEX
            font_scale = 0.6
            font_thickness = 2
            
            (text_w, text_h), baseline = cv2.getTextSize(
                label_text, font, font_scale, font_thickness
            )
            
            cv2.rectangle(annotated_img, 
                          (x, max(0, y - text_h - baseline - 8)),
                          (x + text_w + 8, max(text_h + baseline + 8, y)),
                          color, -1)
            
            cv2.putText(annotated_img, label_text,
                        (x + 4, max(text_h + 4, y - 4)), 
                        font, font_scale, (255, 255, 255), font_thickness)
            
            cv2.circle(annotated_img, (x + max(15, width - 15), y + 15), 12, color, -1)
            cv2.putText(annotated_img, str(idx + 1),
                        (x + max(10, width - 20), y + 20),
                        font, 0.5, (255, 255, 255), 2)
        
        timestamp = datetime.now().strftime("%d/%m/%Y %H:%M")
        info_text = f"Objects: {len(detections)} | {timestamp}"
        
        overlay = annotated_img.copy()
        cv2.rectangle(overlay, (0, 0), (orig_w, 35), (0, 0, 0), -1)
        cv2.addWeighted(overlay, 0.7, annotated_img, 0.3, 0, annotated_img)
        cv2.putText(annotated_img, info_text, (10, 22),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.6, (0, 255, 0), 2)
        
        output_path = self.output_folder / image_name
        annotated_path = self.annotated_folder / image_name

        if len(detections) > 0:
            cv2.imwrite(str(output_path), original_img)
            print(f"Saved unannotated image for FISHSPECIES: {output_path}")

            cv2.imwrite(str(annotated_path), annotated_img)
            print(f"Saved annotated image: {annotated_path}")

            for detection in detections:
                detection_entry = {
                    "Image Name": image_name,
                    "Timestamp": timestamp,
                    "Label": detection["label"],
                    "Confidence Score": detection["confidence_score"],
                    "Bounding Box": detection["bounding_box"]
                }
                if frame_meta:
                    detection_entry["frame_processing"] = {
                        "noir_mode": "night" if frame_meta.get("noir_mode") else "day",
                        "noir_corrected": True,
                        "quality": frame_meta.get("quality"),
                    }
                self._append_to_data_json(detection_entry)
        else:
            print("No objects detected — image will NOT be saved")

        original_path = self.capture_folder / image_name
        self._safe_delete(original_path)

        if len(detections) == 0:
            if output_path.exists():
                self._safe_delete(output_path)
            if annotated_path.exists():
                self._safe_delete(annotated_path)
        
        return {
            "image_name": image_name,
            "timestamp": timestamp,
            "total_detections": len(detections),
            "detections": detections,
        }

class MotionYOLOSystem:
    """Main system orchestrating motion detection, queuing, and YOLO inference threads."""
    
    def __init__(self, model_path: str, labels_path: str, info_path: str = "info.json",
                 capture_folder: str = "captures",
                 output_folder: str = "output",
                 max_queue_size: int = 40,
                 motion_sensitivity: int = 25,
                 camera_mode: str = "IMX519",
                 preview_enabled: bool = True,
                 duration_seconds: Optional[int] = None,
                 interval_seconds: Optional[int] = None,
                 kill_switch_path: str = "/tmp/stop_now",
                 input_folder: Optional[str] = None):

        self.input_folder = input_folder

        self.noir_processor   = NoIRProcessor()
        self.quality_analyzer = CameraQualityAnalyzer()

        self.motion_detector = MotionDetector(
            capture_folder,
            sensitivity=motion_sensitivity,
            camera_mode=camera_mode,
            preview_enabled=preview_enabled,
            input_folder=input_folder,
        )
        self.yolo_analyzer = YOLOAnalyzer(
            model_path=model_path,
            labels_path=labels_path,
            info_path=info_path,
            capture_folder=capture_folder,
            output_folder=output_folder
        )
        self.analysis_queue = queue.Queue(maxsize=max_queue_size)
        self.max_queue_size = max_queue_size
        self.running = False
        self.threads = []
        self.shutdown_event = threading.Event()
        self.cleanup_done = False
        self.capture_paused = False
        
        self.relay_control = EnhancedRelayControl()
        
        self.duration_seconds = duration_seconds
        self.interval_seconds = interval_seconds
        self.start_time = None
        self.end_time = None
        
        self.kill_switch_path = Path(kill_switch_path)
        self.kill_switch_active = True
        
        signal.signal(signal.SIGINT, self._signal_handler)
        signal.signal(signal.SIGTERM, self._signal_handler)
        atexit.register(self._emergency_cleanup)
    
    def _signal_handler(self, signum, frame):
        if not self.shutdown_event.is_set():
            print("\n" + "=" * 70)
            print("Shutdown signal received - stopping all threads...")
            print("=" * 70)
            self.running = False
            self.shutdown_event.set()
    
    def _emergency_cleanup(self):
        if not self.cleanup_done:
            try:
                cv2.destroyAllWindows()
                if self.motion_detector.camera:
                    self.motion_detector.release()
            except Exception:
                pass
    
    def _check_kill_switch(self):
        if self.kill_switch_path.exists():
            print(f"\nKill switch detected: {self.kill_switch_path}")
            self.running = False
            self.shutdown_event.set()
            return True
        return False
    
    def _check_timer(self):
        if self.duration_seconds and self.end_time:
            if datetime.now() >= self.end_time:
                print(f"\nTimer expired ({self.duration_seconds}s) - pausing motion detection")
                self.capture_paused = True
                self.running = False
                return True
        return False
    
    def motion_detection_thread(self):
        print("Motion detection thread started")
        folder_mode = self.input_folder is not None
        window_name = 'Motion Detection - Press Q to Quit'

        try:
            while self.running and not self.shutdown_event.is_set():
                if self.is_night_time():
                    self.relay_on()
                else:
                    self.relay_off()

                if self.kill_switch_active and self._check_kill_switch():
                    break

                if not folder_mode and self._check_timer():
                    break

                try:
                    if folder_mode:
                        while self.analysis_queue.qsize() >= self.max_queue_size and self.running and not self.shutdown_event.is_set():
                            time.sleep(0.1)

                    ret, frame = self.motion_detector.read_frame()

                    if folder_mode and (not ret or frame is None):
                        print("All folder images have been processed — stopping motion thread.")
                        break

                    if not folder_mode and (not ret or frame is None):
                        print("Failed to read frame")
                        break

                    if not folder_mode:
                        _is_night = self.is_night_time()
                        frame = self.noir_processor.process(frame, is_night=_is_night)
                    else:
                        _is_night = False

                    queue_size = self.analysis_queue.qsize()

                    if queue_size >= self.max_queue_size:
                        if not self.capture_paused:
                            self.capture_paused = True
                            print(f"Queue full ({queue_size}/{self.max_queue_size}) - PAUSING")
                        status_color = (0, 0, 255)
                    elif self.capture_paused and queue_size > 0:
                        status_color = (0, 165, 255)
                    elif self.capture_paused and queue_size == 0:
                        self.capture_paused = False
                        print("Queue empty - RESUMING")
                        status_color = (0, 255, 0)
                    else:
                        status_color = (0, 255, 0)

                    if not folder_mode and self.motion_detector.preview_enabled:
                        overlay_frame = frame.copy()
                        _q_prev = self.quality_analyzer.analyze(
                            overlay_frame,
                            noir_mode=_is_night,
                        )
                        status_text = (
                            f"PAUSED - Queue: {queue_size}/{self.max_queue_size} | Press Q to quit"
                            if self.capture_paused else
                            f"ACTIVE | Queue: {queue_size}/{self.max_queue_size} | Press Q to quit"
                        )
                        if self.duration_seconds and self.end_time:
                            remaining = (self.end_time - datetime.now()).total_seconds()
                            if remaining > 0:
                                status_text = f"{status_text} | Time: {int(remaining)}s"
                        cv2.rectangle(overlay_frame, (0, 0),
                                     (overlay_frame.shape[1], 35), (0, 0, 0), -1)
                        cv2.putText(overlay_frame, status_text, (10, 22),
                                   cv2.FONT_HERSHEY_SIMPLEX, 0.6, status_color, 2)
                        overlay_frame = self.quality_analyzer.overlay_hud(overlay_frame, _q_prev)
                        cv2.imshow(window_name, overlay_frame)

                    if not self.capture_paused or folder_mode:
                        if folder_mode:
                            source_name = self.motion_detector.folder_images[
                                self.motion_detector.folder_index - 1
                            ].name
                            filename = self.motion_detector.capture_snapshot(
                                frame, source_name=source_name
                            )
                            try:
                                self.analysis_queue.put(filename, block=True, timeout=5.0)
                            except queue.Full:
                                print(f"Queue full, skipping {filename}")
                        else:
                            motion_detected, processed_frame = \
                                self.motion_detector.detect_motion(frame)
                            if motion_detected:
                                _q_cap = self.quality_analyzer.analyze(
                                    processed_frame,
                                    noir_mode=_is_night,
                                )
                                if not _q_cap.is_ok:
                                    print(f"[WARN] Quality warning {_q_cap.issues} "
                                          f"- inference will still run")
                                print("Motion detected! Capturing...")
                                filename = self.motion_detector.capture_snapshot(processed_frame)
                                print(f"Captured: {filename}")
                                _queue_item = {
                                    "filename": filename,
                                    "noir_mode": _is_night,
                                    "quality": dataclasses.asdict(_q_cap),
                                }
                                try:
                                    self.analysis_queue.put(_queue_item, block=False)
                                except queue.Full:
                                    print(f"Queue full, skipping {filename}")
                                    self.capture_paused = True

                    if not folder_mode and self.motion_detector.preview_enabled:
                        key = cv2.waitKey(30) & 0xFF
                        if key == ord('q') or key == ord('Q'):
                            print("\nQuit key pressed")
                            self.running = False
                            self.shutdown_event.set()
                            break
                    elif not folder_mode:
                        time.sleep(0.03)

                except Exception as e:
                    if self.running:
                        print(f"Error in motion detection loop: {e}")
                    break

        finally:
            try:
                if not folder_mode and self.motion_detector.preview_enabled:
                    cv2.destroyWindow(window_name)
                    cv2.destroyAllWindows()
                    cv2.waitKey(1)
            except Exception:
                pass
            print("Motion detection thread stopped")
    
    def analysis_thread(self):
        print("Analysis thread started")
        try:
            while not self.shutdown_event.is_set():
                try:
                    item = self.analysis_queue.get(timeout=0.5)
                except queue.Empty:
                    if not self.running and self.analysis_queue.empty():
                        break
                    continue

                if isinstance(item, dict):
                    image_name = item["filename"]
                    frame_meta = item
                else:
                    image_name = item
                    frame_meta = None

                try:
                    if self.shutdown_event.is_set():
                        print(f"Skipping analysis of {image_name} (shutting down)")
                        self.yolo_analyzer._safe_delete(self.yolo_analyzer.capture_folder / image_name)
                        break

                    print(f"Analyzing: {image_name} (Queue: {self.analysis_queue.qsize()})")
                    result = self.yolo_analyzer.analyze_image(image_name, frame_meta=frame_meta)

                    if result:
                        print(f"Found {result['total_detections']} object(s):")
                        for det in result['detections']:
                            print(f"  - {det['label']}: {det['confidence_score']:.1%}")
                    else:
                        print(f"  No objects detected in {image_name}")

                except Exception as e:
                    if not self.shutdown_event.is_set():
                        print(f"Analysis error on {image_name}: {e}")
                finally:
                    self.analysis_queue.task_done()

        finally:
            print("Analysis thread stopped")
    
    def _execute_post_processing_scripts(self):
        """Execute fish species detection and results compilation scripts in clean subprocesses."""
        print("\n" + "=" * 70)
        print("Starting post-processing scripts...")
        print("=" * 70)

        scripts = [
            ("../fish_species/fish_species_detect.py", "Fish Species Detection"),
            ("../fish_compile/fish_compile_results.py", "Fish Results Compilation")
        ]

        for script_rel_path, script_name in scripts:
            script_path = (Path(__file__).parent / script_rel_path).resolve()

            if not script_path.exists():
                print(f"{script_name} not found: {script_path}")
                continue

            print(f"\nExecuting {script_name}...")
            print(f"Path: {script_path}")

            try:
                script_dir = script_path.parent
                res = subprocess.run([sys.executable, script_path.name], cwd=script_dir, check=False)
                if res.returncode == 0:
                    print(f"{script_name} completed successfully")
                else:
                    print(f"{script_name} exited with return code {res.returncode}")
            except Exception as e:
                print(f"Error executing {script_name}: {e}")
                import traceback
                traceback.print_exc()

        print("\n" + "=" * 70)
        print("Post-processing completed")
        print("=" * 70)

    def is_night_time(self):
        now = datetime.now().hour
        return now >= SUNSET_HOUR or now < SUNRISE_HOUR
    
    def relay_setup(self):
        return self.relay_control.relay_setup()

    def relay_on(self):
        self.relay_control.relay_on()

    def relay_off(self):
        self.relay_control.relay_off()
    
    def _cleanup(self):
        if self.cleanup_done:
            return
        
        print("\n" + "=" * 70)
        print("Cleaning up...")
        
        try:
            try:
                cv2.destroyAllWindows()
                cv2.waitKey(1)
            except Exception:
                pass
            
            self.motion_detector.release()
            
            if GPIO_AVAILABLE:
                self.relay_control.relay_cleanup()
            
            if self.kill_switch_path.exists():
                self.kill_switch_path.unlink()
                print(f"Removed kill switch file: {self.kill_switch_path}")
            
            remaining = self.analysis_queue.qsize()
            if remaining > 0:
                print(f"{remaining} images were not processed")
            
            self.cleanup_done = True
            
        except Exception as e:
            print(f"Error during cleanup: {e}")
        
        print("=" * 70)
        print("System stopped successfully")
        print("=" * 70)
    
    def start(self):
        print("=" * 70)
        print("Motion Detection & YOLO Fish Detection System ")
        print("=" * 70)
        
        if not self.motion_detector.initialize_camera():
            return

        self.relay_setup()

        if self.is_night_time():
            self.relay_on()
        else:
            self.relay_off()

        print(f"Captures: {self.motion_detector.capture_folder}")
        print(f"Output: {self.yolo_analyzer.output_folder}")
        print(f"Data JSON: {self.yolo_analyzer.data_json_path}")
        print(f"Device: {self.yolo_analyzer.device}")
        if self.input_folder:
            print(f"Input mode: FOLDER ({self.input_folder})")
            print(f"Images found: {len(self.motion_detector.folder_images)}")
        else:
            print(f"Input mode: CAMERA ({self.motion_detector.camera_mode})")
            print(f"Preview: {'enabled' if self.motion_detector.preview_enabled else 'disabled'}")
        print(f"Confidence: {self.yolo_analyzer.confidence_threshold}")
        print(f"Max queue: {self.max_queue_size}")
        print(f"Motion sensitivity: {self.motion_detector.sensitivity}")
        
        if self.duration_seconds:
            print(f"Duration: {self.duration_seconds}s")
        if self.interval_seconds:
            print(f"Interval: {self.interval_seconds}s")
        if self.kill_switch_active:
            print(f"Kill switch: {self.kill_switch_path}")
        
        print("=" * 70)
        
        self.running = True
        
        if self.duration_seconds:
            self.start_time = datetime.now()
            self.end_time = self.start_time + timedelta(seconds=self.duration_seconds)
            print(f"Timer set: {self.start_time.strftime('%H:%M:%S')} -> "
                  f"{self.end_time.strftime('%H:%M:%S')}")
        
        motion_thread = threading.Thread(target=self.motion_detection_thread, 
                                         daemon=False, name="MotionDetection")
        analysis_thread = threading.Thread(target=self.analysis_thread, 
                                           daemon=False, name="YOLOAnalysis")
        
        self.threads = [motion_thread, analysis_thread]
        
        motion_thread.start()
        analysis_thread.start()
        
        print("System running! Processing frames...")
        print("=" * 70)
        
        try:
            motion_thread.join()
            self.running = False
            
            try:
                if not self.analysis_queue.empty():
                    remaining = self.analysis_queue.qsize()
                    print(f"{remaining} images pending analysis... waiting for completion.")
                    self.analysis_queue.join()
                    print("All queued images analyzed.")
                else:
                    print("No pending analyses.")
            except KeyboardInterrupt:
                print("\nForced shutdown during final analysis — stopping early.")

            self.shutdown_event.set()
            analysis_thread.join(timeout=10)
            if analysis_thread.is_alive():
                print("Analysis thread still active after timeout.")
            
        except KeyboardInterrupt:
            print("\nForce shutdown requested")
            self.shutdown_event.set()
            self.running = False
        finally:
            self._cleanup()

def parse_duration(duration_str: str) -> int:
    duration_str = duration_str.lower().strip()
    match = re.match(r'^(\d+)(s|sec|m|min|h|hr|hour)s?$', duration_str)
    
    if not match:
        raise ValueError(f"Invalid duration format: {duration_str}. Use format like: 30s, 15min, 2h")
    
    value = int(match.group(1))
    unit = match.group(2)
    
    if unit in ['s', 'sec']:
        return value
    elif unit in ['m', 'min']:
        return value * 60
    elif unit in ['h', 'hr', 'hour']:
        return value * 3600
    
    raise ValueError(f"Unknown time unit: {unit}")

def main():
    parser = argparse.ArgumentParser(
        description='Fish Detection System with Motion Detection and YOLO Analysis',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  python fish_detect.py --input-folder ./samples
  python fish_detect.py --input-folder ./samples --model ../../models/detector_v26_n3/model.pt --conf 0.3
        """
    )
    
    parser.add_argument('--model', type=str, default=str(Path(__file__).resolve().parent.parent.parent / 'models' / 'detector_v26_n3' / 'model.pt'),
                        help='Path to YOLO model file (.pt or .ts)')
    parser.add_argument('--labels', type=str, default='labels.json',
                        help='Path to labels JSON file')
    parser.add_argument('--info', type=str, default='info.json',
                        help='Path to info JSON file')
    parser.add_argument('--conf', type=float, default=0.25,
                        help='Confidence threshold (default: 0.25)')
    parser.add_argument('--time', type=str, metavar='DURATION',
                        help='Run for specified duration (e.g., 15min, 2h, 30s)')
    parser.add_argument('--interval', type=str, metavar='DURATION',
                        help='Interval between cycles (requires --time, e.g., 20min)')
    parser.add_argument('--preview', type=str, choices=['on', 'off'], default='off',
                        help='Enable or disable live video preview (default: off)')
    parser.add_argument('--kill-switch', type=str, metavar='PATH', default='/tmp/stop_now',
                        help='Path to kill switch file')
    parser.add_argument('--input-folder', type=str, metavar='PATH',
                        help='Process images from a folder instead of the camera')
    parser.add_argument('--no-kill-switch', action='store_true',
                        help='Disable kill switch monitoring')
    parser.add_argument('--no-post-process', action='store_true',
                        help='Disable post-processing script execution')
    
    args = parser.parse_args()
    
    if args.interval and not args.time:
        parser.error("--interval requires --time to be specified")
    
    duration_seconds = None
    interval_seconds = None
    
    try:
        if args.time:
            duration_seconds = parse_duration(args.time)
        if args.interval:
            interval_seconds = parse_duration(args.interval)
    except ValueError as e:
        parser.error(str(e))
    
    preview_enabled = (args.preview == 'on')
    kill_switch_active = not args.no_kill_switch
    
    cycle_count = 0

    try:
        while True:
            cycle_count += 1

            if args.interval:
                print("\n" + "=" * 70)
                print(f"CYCLE {cycle_count}")
                print("=" * 70)

            system = MotionYOLOSystem(
                model_path=args.model,
                labels_path=args.labels,
                info_path=args.info,
                capture_folder="captures",
                output_folder="output",
                max_queue_size=40,
                motion_sensitivity=70,
                preview_enabled=preview_enabled,
                duration_seconds=duration_seconds,
                interval_seconds=interval_seconds,
                kill_switch_path=args.kill_switch,
                input_folder=args.input_folder,
            )

            system.start()

            if Path(args.kill_switch).exists() and kill_switch_active:
                print("Kill switch detected - exiting loop")
                if Path(args.kill_switch).exists():
                    Path(args.kill_switch).unlink()
                break

            if not args.no_post_process:
                system._execute_post_processing_scripts()

            if not args.interval:
                break

            print("\n" + "=" * 70)
            print(f"INTERVAL - Waiting {interval_seconds}s before next cycle...")
            print(f"   Next cycle starts at: {(datetime.now() + timedelta(seconds=interval_seconds)).strftime('%H:%M:%S')}")
            print(f"   Press Ctrl+C to stop")
            print("=" * 70)

            try:
                interval_end = datetime.now() + timedelta(seconds=interval_seconds)
                while datetime.now() < interval_end:
                    if Path(args.kill_switch).exists() and kill_switch_active:
                        print("\nKill switch detected during interval - exiting")
                        if Path(args.kill_switch).exists():
                            Path(args.kill_switch).unlink()
                        return 0

                    remaining = (interval_end - datetime.now()).total_seconds()
                    if remaining > 0:
                        time.sleep(min(1, remaining))
                    else:
                        break
            except KeyboardInterrupt:
                print("\nInterval interrupted - exiting")
                break

    except KeyboardInterrupt:
        print("\nInterrupted by user")
        return 130
    except Exception as e:
        print(f"Fatal error: {e}")
        import traceback
        traceback.print_exc()
        return 1

    return 0

if __name__ == "__main__":
    sys.exit(main())
