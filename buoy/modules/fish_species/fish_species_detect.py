"""Fish species detection, segmentation, and DinoV2 classification pipeline."""

import os
import sys
import json
import math
import time
import shutil
import glob
import logging
import signal
import argparse
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple, Union
from pathlib import Path
from datetime import datetime
from functools import lru_cache
from concurrent.futures import ThreadPoolExecutor, as_completed

import numpy as np
import cv2
import torch
import torch.nn.functional as F
from PIL import Image
from torchvision import transforms

try:
    import albumentations as A
    from albumentations.pytorch import ToTensorV2
    _HAS_ALBUMENTATIONS = True
except ImportError:
    _HAS_ALBUMENTATIONS = False

try:
    from ultralytics import YOLO as _UltralyticsYOLO
    _HAS_ULTRALYTICS = True
except ImportError:
    _HAS_ULTRALYTICS = False

try:
    from shapely.geometry import LinearRing, MultiPolygon, Polygon as ShapelyPolygon
    _HAS_SHAPELY = True
except ImportError:
    _HAS_SHAPELY = False

logging.basicConfig(
    level=logging.INFO,
    format="[%(levelname)s] %(asctime)s - %(message)s",
    datefmt="%H:%M:%S"
)
logger = logging.getLogger("FishPipeline")

def log_info(msg: str):    logger.info(msg)
def log_warning(msg: str): logger.warning(msg)
def log_error(msg: str):   logger.error(msg)

_INTERRUPTED = False

def _signal_handler(signum, frame):
    global _INTERRUPTED
    sig_name = signal.Signals(signum).name if hasattr(signal, 'Signals') else str(signum)
    log_warning(f"Received Linux signal {sig_name}. Gracefully completing current batch and saving state...")
    _INTERRUPTED = True

try:
    signal.signal(signal.SIGINT, _signal_handler)
    signal.signal(signal.SIGTERM, _signal_handler)
except Exception:
    pass

def configure_torch_linux_optimizations(device_str: str, num_threads: Optional[int] = None):
    """Configure PyTorch runtime performance flags tailored for Linux environments."""
    if num_threads is not None and num_threads > 0:
        torch.set_num_threads(num_threads)
    elif hasattr(os, "sched_getaffinity"):
        try:
            cpus = len(os.sched_getaffinity(0))
            torch.set_num_threads(max(1, cpus))
        except Exception:
            pass

    if "cuda" in device_str and torch.cuda.is_available():
        torch.backends.cudnn.benchmark = True
        torch.backends.cuda.matmul.allow_tf32 = True
        torch.backends.cudnn.allow_tf32 = True
        if hasattr(torch, "set_float32_matmul_precision"):
            try:
                torch.set_float32_matmul_precision("high")
            except Exception:
                pass
        log_info("Linux CUDA optimizations enabled: cuDNN benchmark=True, TF32=True")

_THIS_DIR = Path(__file__).resolve().parent
_PROJECT_ROOT = _THIS_DIR.parent
_MODELS_DIR = _THIS_DIR.parent.parent / "models"

def _find_path(rel_path: str) -> str:
    p1 = _THIS_DIR / rel_path
    if p1.exists():
        return str(p1.resolve())
    p2 = _MODELS_DIR / rel_path
    if p2.exists():
        return str(p2.resolve())
    p2 = _PROJECT_ROOT / rel_path
    if p2.exists():
        return str(p2.resolve())
    return str(p1)

class Config:
    """Configuration for the Fish Classification Pipeline (v2 - Linux Optimized)."""

    def __init__(self):
        self.DETECTOR_MODEL    = _find_path("detector_v26_n3/model.pt")
        self.SEGMENTOR_MODEL   = _find_path("segmentator_fpn_res18_416_1/model.ts")
        self.CLASSIFIER_MODEL  = _find_path("classification_model_v0.10.2/model.pt")

        self.DATABASE_FILE     = _find_path("classification_model_v0.10.2/model.pt")
        self.LABELS_FILE       = _find_path("labels.json")

        self.INPUT_DIR         = str((_THIS_DIR.parent / "fish_detection" / "output").resolve())
        self.OUTPUT_DIR        = str((_THIS_DIR / "data").resolve())
        self.OUTPUT_DIR_IMAGE  = str((_THIS_DIR / "data" / "output").resolve())
        self.OUTPUT_FILE       = str((_THIS_DIR / "data" / "fish_analysis_results.json").resolve())

        self.DEVICE            = "cuda" if torch.cuda.is_available() else "cpu"
        self.USE_AMP           = torch.cuda.is_available()

        self.DETECTOR_IMG_SIZE   = 640
        self.DETECTOR_CONF       = 0.25
        self.DETECTOR_IOU        = 0.45

        self.SEGMENTOR_IMG_SIZE  = 416
        self.SEGMENTOR_THRESHOLD = 0.50
        self.SEGMENTOR_MAX_PTS   = 250

        self.CLASSIFIER_INPUT_H  = 154
        self.CLASSIFIER_INPUT_W  = 434
        self.CLASSIFIER_K_CENTERS = 3

        self.TOP_K_PREDICTIONS       = 5
        self.CONFIDENCE_THRESHOLD    = 0.10
        self.SCORING_METHOD          = "natural_centroid"
        self.NUM_WORKERS             = max(2, min(8, os.cpu_count() or 4))

        self.IMAGE_EXTENSIONS = ('.jpg', '.jpeg', '.png', '.bmp', '.tiff', '.webp')

    def apply_args(self, args: argparse.Namespace):
        """Override configuration settings from command line arguments."""
        if args.input_dir:
            self.INPUT_DIR = str(Path(args.input_dir).resolve())
        if args.output_dir:
            out_p = Path(args.output_dir).resolve()
            self.OUTPUT_DIR = str(out_p)
            self.OUTPUT_DIR_IMAGE = str(out_p / "output")
            self.OUTPUT_FILE = str(out_p / "fish_analysis_results.json")
        if args.device:
            self.DEVICE = args.device
        if args.no_fp16:
            self.USE_AMP = False
        elif args.fp16:
            self.USE_AMP = True
        if args.workers is not None:
            self.NUM_WORKERS = args.workers
        if args.conf is not None:
            self.CONFIDENCE_THRESHOLD = args.conf
        if args.detector_conf is not None:
            self.DETECTOR_CONF = args.detector_conf
        if args.method:
            self.SCORING_METHOD = args.method

@dataclass
class PredictionResult:
    """Single species prediction (mirrors old structure; extended for v2)."""
    species: str
    class_id: int
    confidence: float
    direct_score: float  = 0.0
    retrieval_score: float = 0.0
    method: str          = ""

    def to_dict(self) -> dict:
        return {
            "species":         self.species,
            "confidence":      round(self.confidence, 6),
            "direct_score":    round(self.direct_score, 6),
            "retrieval_score": round(self.retrieval_score, 6),
            "method":          self.method,
        }

@dataclass
class DetectionBox:
    """YOLO detection bounding box."""
    x1: float; y1: float; x2: float; y2: float
    confidence: float

    @property
    def bbox(self) -> List[float]:
        return [self.x1, self.y1, self.x2, self.y2]

    def crop(self, image: np.ndarray) -> np.ndarray:
        x1, y1 = max(0, int(self.x1)), max(0, int(self.y1))
        x2, y2 = min(image.shape[1], int(self.x2)), min(image.shape[0], int(self.y2))
        return image[y1:y2, x1:x2]

def load_labels(labels_file: str) -> List[str]:
    """
    Flexible JSON label loader — supports multiple formats:
      - {"0": "name", "1": "name", ...}
      - {"name": class_id, ...}
      - ["name0", "name1", ...]
      - {"labels": [...]}
      - {"classes": [...]}
    """
    labels_path = Path(labels_file)
    if not labels_path.exists():
        raise FileNotFoundError(f"Labels file not found: {labels_file}")

    with open(labels_path, "r", encoding="utf-8") as f:
        data = json.load(f)

    if isinstance(data, list):
        labels = data
    elif isinstance(data, dict):
        if data and all(k.isdigit() for k in data.keys()):
            max_id = max(int(k) for k in data.keys())
            labels = [""] * (max_id + 1)
            for k, v in data.items():
                labels[int(k)] = str(v)
        elif all(isinstance(v, int) for v in data.values()):
            max_id = max(data.values())
            labels = [""] * (max_id + 1)
            for name, idx in data.items():
                labels[idx] = name
        elif "labels" in data:
            labels = data["labels"]
        elif "classes" in data:
            labels = data["classes"]
        else:
            n = data.get("num_of_class", 866)
            labels = [f"Class_{i}" for i in range(n)]
    else:
        raise ValueError(f"Unsupported labels format in {labels_file}")

    log_info(f"Labels loaded — {len(labels)} classes from {labels_path.name}")
    return labels

def _bitmap_to_polygon(bitmap: np.ndarray):
    bitmap = np.ascontiguousarray(bitmap).astype(np.uint8)
    outs = cv2.findContours(bitmap, cv2.RETR_CCOMP, cv2.CHAIN_APPROX_NONE)
    contours = outs[-2]
    hierarchy = outs[-1]
    if hierarchy is None:
        return []
    contours = [c.reshape(-1, 2) for c in contours]
    return sorted(contours, key=len, reverse=True)

def _is_contour_valid(contour: np.ndarray) -> bool:
    if not _HAS_SHAPELY or len(contour) < 3:
        return len(contour) >= 3
    try:
        poly = ShapelyPolygon(contour)
        ring = LinearRing(contour)
        return poly.is_valid and ring.is_simple
    except Exception:
        return False

def _fix_contour(contour: np.ndarray) -> np.ndarray:
    if not _HAS_SHAPELY:
        return contour
    try:
        poly = ShapelyPolygon(contour)
        if poly.is_valid:
            return contour
        fixed = poly.buffer(0)
        if fixed.is_empty:
            return np.array([])
        if isinstance(fixed, ShapelyPolygon):
            return np.array(fixed.exterior.coords)
        if isinstance(fixed, MultiPolygon):
            largest = max(fixed.geoms, key=lambda p: p.area)
            return np.array(largest.exterior.coords)
    except Exception:
        pass
    return np.array([])

def _full_fix_contour(poly_list):
    if not poly_list or len(poly_list[0]) < 10:
        return np.array([]), "Empty Contour"
    contour = poly_list[0]
    if _is_contour_valid(contour):
        return contour, None
    fixed = _fix_contour(contour)
    if fixed.size > 0 and _is_contour_valid(fixed):
        return fixed, "Fixed Contour"
    return np.array([]), "Can't fix"

def _resize_mask(logits_mask: np.ndarray, width: int, height: int) -> np.ndarray:
    mask_f32 = logits_mask.astype(np.float32)
    pil_img = Image.fromarray(mask_f32)
    resized = pil_img.resize((width, height), Image.BILINEAR)
    return np.array(resized)

def _approx_polygon(poly: np.ndarray, max_points: int = 250, eps_start: float = 0.08) -> np.ndarray:
    epsilon = eps_start
    while True:
        approx = cv2.approxPolyDP(poly, epsilon, False)
        if len(approx) <= max_points:
            break
        epsilon += 0.05
    return approx.reshape(-1, 2)

@lru_cache(maxsize=4)
def _build_albu_transform(h: int, w: int):
    """Standard validation transform using albumentations."""
    if not _HAS_ALBUMENTATIONS:
        return None
    return A.Compose([
        A.Resize(height=h, width=w, interpolation=cv2.INTER_LINEAR),
        A.Normalize(mean=(0.485, 0.456, 0.406), std=(0.229, 0.224, 0.225)),
        ToTensorV2(),
    ])

def _build_torchvision_transform(h: int, w: int):
    """Fallback transform if albumentations is not installed."""
    return transforms.Compose([
        transforms.Resize((h, w)),
        transforms.ToTensor(),
        transforms.Normalize([0.485, 0.456, 0.406], [0.229, 0.224, 0.225]),
    ])

def _crop_horizontal(
    image: np.ndarray,
    bbox: Optional[List[float]],
    poly: Optional[List],
    input_size: Tuple[int, int],
) -> np.ndarray:
    """Affine-align the fish horizontally using the segmentation polygon."""
    NEUTRAL_BG = (124, 116, 104)

    def _fallback():
        if not bbox or len(bbox) != 4:
            return image
        h, w = image.shape[:2]
        x1, y1, x2, y2 = (int(v) for v in bbox)
        x1, y1 = max(0, x1), max(0, y1)
        x2, y2 = min(w, x2), min(h, y2)
        crop = image[y1:y2, x1:x2]
        return crop if crop.size > 0 else image

    if not poly or len(poly) < 3:
        return _fallback()

    try:
        poly_np = np.array(poly, dtype=np.float32).reshape(-1, 1, 2)
        rect = cv2.minAreaRect(poly_np)
        (cx, cy), _, _ = rect
        box = cv2.boxPoints(rect)

        d01 = np.linalg.norm(box[0] - box[1])
        d12 = np.linalg.norm(box[1] - box[2])
        dx, dy = (box[1] - box[0]) if d01 > d12 else (box[2] - box[1])
        if dx < 0:
            dx, dy = -dx, -dy

        angle = math.degrees(math.atan2(dy, dx))
        M = cv2.getRotationMatrix2D((cx, cy), angle, 1.0)

        rot_poly = cv2.transform(poly_np, M)
        min_x, max_x = float(rot_poly[:, 0, 0].min()), float(rot_poly[:, 0, 0].max())
        min_y, max_y = float(rot_poly[:, 0, 1].min()), float(rot_poly[:, 0, 1].max())

        rect_w, rect_h = max_x - min_x, max_y - min_y
        if rect_w < 1 or rect_h < 1:
            return _fallback()

        pad_ratio = 0.02
        tight_w = int(math.ceil(rect_w * (1 + pad_ratio * 2)))
        tight_h = int(math.ceil(rect_h * (1 + pad_ratio * 2)))
        if tight_w <= 1 or tight_h <= 1:
            return _fallback()

        cx_tight = (min_x + max_x) / 2.0
        cy_tight = (min_y + max_y) / 2.0
        M[0, 2] += tight_w / 2.0 - cx_tight
        M[1, 2] += tight_h / 2.0 - cy_tight

        tight_crop = cv2.warpAffine(
            image, M, (tight_w, tight_h),
            flags=cv2.INTER_LINEAR,
            borderMode=cv2.BORDER_CONSTANT,
            borderValue=NEUTRAL_BG,
        )
        if tight_crop.size == 0:
            return _fallback()

        target_h, target_w = input_size
        target_ar = target_w / target_h
        current_ar = tight_w / tight_h

        if current_ar > target_ar:
            final_w = tight_w
            final_h = max(2, int(round(tight_w / target_ar)))
        else:
            final_h = tight_h
            final_w = max(2, int(round(tight_h * target_ar)))

        canvas = np.full((final_h, final_w, 3), NEUTRAL_BG, dtype=np.uint8)
        x_off = (final_w - tight_w) // 2
        y_off = (final_h - tight_h) // 2
        canvas[y_off:y_off + tight_h, x_off:x_off + tight_w] = tight_crop
        return canvas

    except Exception as e:
        log_warning(f"_crop_horizontal failed ({e}); using fallback.")
        return _fallback()

def _preprocess_for_classifier(
    image_bgr: np.ndarray,
    bbox: Optional[List[float]],
    poly: Optional[List],
    input_size: Tuple[int, int],
    device: Union[str, torch.device],
) -> torch.Tensor:
    """Crop -> (H, W) -> normalise -> tensor [1, 3, H, W] on device."""
    crop = _crop_horizontal(image_bgr, bbox, poly, input_size)
    crop_rgb = cv2.cvtColor(crop, cv2.COLOR_BGR2RGB)

    if _HAS_ALBUMENTATIONS:
        transform = _build_albu_transform(input_size[0], input_size[1])
        tensor = transform(image=crop_rgb)["image"].unsqueeze(0)
    else:
        pil_img = Image.fromarray(crop_rgb)
        transform = _build_torchvision_transform(input_size[0], input_size[1])
        tensor = transform(pil_img).unsqueeze(0)

    return tensor.to(device)

class FishDetector:
    """Wraps the YOLO v26 TorchScript/PT model via Ultralytics."""

    def __init__(self, model_path: str, config: Config):
        if not _HAS_ULTRALYTICS:
            raise ImportError("ultralytics is required for the detector. pip install ultralytics")
        log_info(f"Loading detector from: {Path(model_path).name}")
        self.model = _UltralyticsYOLO(model_path)
        self.model.to(config.DEVICE)
        self.config = config
        self.device_type = "cuda" if "cuda" in str(config.DEVICE) else "cpu"

    def detect(self, image_bgr: np.ndarray) -> List[DetectionBox]:
        """Run YOLO detection with optional Linux AMP FP16 acceleration."""
        use_half = self.config.USE_AMP and self.device_type == "cuda"
        results = self.model.predict(
            source=image_bgr,
            imgsz=self.config.DETECTOR_IMG_SIZE,
            conf=self.config.DETECTOR_CONF,
            iou=self.config.DETECTOR_IOU,
            device=self.config.DEVICE,
            half=use_half,
            verbose=False,
            save=False,
        )
        boxes: List[DetectionBox] = []
        for res in results:
            for box_data in res.boxes.data.cpu().numpy():
                x1, y1, x2, y2, conf = box_data[:5]
                boxes.append(DetectionBox(float(x1), float(y1), float(x2), float(y2), float(conf)))
        boxes.sort(key=lambda b: b.confidence, reverse=True)
        return boxes

class FishSegmentor:
    """Wraps the FPN segmentation TorchScript model."""

    def __init__(self, model_path: str, config: Config):
        log_info(f"Loading segmentor from: {Path(model_path).name}")
        self.device = torch.device(config.DEVICE)
        self.device_type = "cuda" if "cuda" in str(config.DEVICE) else "cpu"
        self.model = torch.jit.load(model_path, map_location=self.device)
        self.model.eval()
        self.config = config
        self.loader = transforms.Compose([
            transforms.Resize(
                (config.SEGMENTOR_IMG_SIZE, config.SEGMENTOR_IMG_SIZE),
                interpolation=Image.BILINEAR
            ),
            transforms.ToTensor(),
            transforms.Normalize([0.485, 0.456, 0.406], [0.229, 0.224, 0.225]),
        ])

    def segment(self, image_bgr: np.ndarray) -> Optional[List]:
        """Returns the polygon in image coords or None."""
        h, w = image_bgr.shape[:2]
        pil_img = Image.fromarray(cv2.cvtColor(image_bgr, cv2.COLOR_BGR2RGB))
        tensor = self.loader(pil_img).unsqueeze(0).to(self.device)

        with torch.no_grad():
            if self.config.USE_AMP and self.device_type == "cuda":
                with torch.autocast(device_type="cuda", dtype=torch.float16):
                    logits = self.model(tensor).sigmoid()
            else:
                logits = self.model(tensor).sigmoid()

        pr_mask = logits[0, 0].cpu().numpy()
        pr_mask = _resize_mask(pr_mask, w, h)
        pr_mask = pr_mask > self.config.SEGMENTOR_THRESHOLD

        contours = _bitmap_to_polygon(pr_mask)
        poly, state = _full_fix_contour(contours)

        if len(poly) == 0:
            return None

        poly = _approx_polygon(poly.astype(np.int32), self.config.SEGMENTOR_MAX_PTS)
        return poly.tolist()

class FishClassifier:
    """Loads TorchScript classification model and runs inference with AMP FP16."""

    def __init__(self, model_path: str, labels: List[str], config: Config):
        log_info(f"Loading classifier from: {Path(model_path).name}")
        self.config = config
        self.labels = labels
        self.device = torch.device(config.DEVICE)
        self.device_type = "cuda" if "cuda" in str(config.DEVICE) else "cpu"
        self.input_size = (config.CLASSIFIER_INPUT_H, config.CLASSIFIER_INPUT_W)

        self.model = torch.jit.load(model_path, map_location=self.device)
        self.model.eval()

        self._natural_centroids: Optional[torch.Tensor] = None
        self._natural_labels: Optional[torch.Tensor] = None
        self._arcface_centroids: Optional[torch.Tensor] = None
        self._class_mapping: Dict[int, dict] = {}
        self.method = config.SCORING_METHOD

        self._load_embedded_data()
        log_info(
            f"Classifier ready. Method: {self.method} | "
            f"AMP FP16: {config.USE_AMP and self.device_type == 'cuda'} | "
            f"classes: {len(self.labels)}"
        )

    def _load_embedded_data(self):
        try:
            self._natural_centroids = self.model.natural_centroids.to(self.device).float()
            self._natural_labels   = self.model.natural_labels.to(self.device).long()
            log_info(f"  Embedded natural centroids: {self._natural_centroids.shape}")
        except AttributeError:
            log_warning("  No embedded natural centroids — falling back to arcface_logits.")
            if self.method == "natural_centroid":
                self.method = "arcface_logits"

        try:
            self._arcface_centroids = F.normalize(
                self.model.arcface_centroids.to(self.device), p=2, dim=1
            )
            log_info(f"  Embedded ArcFace centroids: {self._arcface_centroids.shape}")
        except AttributeError:
            pass

        try:
            import json as _json
            if hasattr(self.model, "class_mapping_json_bytes"):
                raw = bytes(self.model.class_mapping_json_bytes.cpu().tolist())
                self._class_mapping = {int(k): v for k, v in _json.loads(raw.decode()).items()}
                log_info(f"  Embedded class mapping: {len(self._class_mapping)} entries")
        except Exception:
            pass

    def _label_name(self, class_id: int) -> str:
        if class_id in self._class_mapping:
            info = self._class_mapping[class_id]
            return info.get("label", info.get("name", f"Class_{class_id}"))
        if 0 <= class_id < len(self.labels):
            return self.labels[class_id]
        return f"Class_{class_id}"

    @torch.no_grad()
    def predict(
        self,
        image_bgr: np.ndarray,
        bbox: Optional[List[float]] = None,
        poly: Optional[List] = None,
        top_k: Optional[int] = None,
    ) -> List[PredictionResult]:
        if top_k is None:
            top_k = self.config.TOP_K_PREDICTIONS

        tensor = _preprocess_for_classifier(
            image_bgr, bbox, poly, self.input_size, self.device
        )

        if self.config.USE_AMP and self.device_type == "cuda":
            with torch.autocast(device_type="cuda", dtype=torch.float16):
                outputs = self.model(tensor)
        else:
            outputs = self.model(tensor)

        emb_t   = F.normalize(outputs[0].float(), p=2, dim=1)
        logits_t = outputs[1].float()

        if self.method == "arcface_logits":
            return self._score_arcface_logits(emb_t, logits_t, top_k)
        elif self.method == "natural_centroid" and self._natural_centroids is not None:
            return self._score_natural_centroid(emb_t, top_k)
        else:
            return self._score_arcface_logits(emb_t, logits_t, top_k)

    def _score_arcface_logits(
        self,
        emb_t: torch.Tensor,
        logits_t: torch.Tensor,
        top_k: int,
    ) -> List[PredictionResult]:
        probs = F.softmax(logits_t, dim=-1)
        vals, idxs = torch.topk(probs, k=min(top_k, probs.shape[-1]), dim=1)
        vals  = vals[0].cpu().numpy()
        idxs  = idxs[0].cpu().numpy()

        results = []
        for score, idx in zip(vals, idxs):
            name = self._label_name(int(idx))
            results.append(PredictionResult(
                species        = name,
                class_id       = int(idx),
                confidence     = float(score),
                direct_score   = float(score),
                retrieval_score= 0.0,
                method         = "arcface_logits",
            ))
        return results

    def _score_natural_centroid(
        self,
        emb_norm: torch.Tensor,
        top_k: int,
    ) -> List[PredictionResult]:
        sims = torch.mm(emb_norm, self._natural_centroids.t())

        num_classes_label  = len(self.labels)
        num_classes_label2 = int(self._natural_labels.max().item()) + 1
        if self._class_mapping:
            num_classes_map = max(self._class_mapping.keys()) + 1
        else:
            num_classes_map = 0
        num_classes = max(num_classes_label, num_classes_label2, num_classes_map)

        class_sims = torch.full((1, num_classes), float("-inf"), device=self.device)
        lbl_exp    = self._natural_labels.unsqueeze(0).expand(1, -1)
        try:
            class_sims.scatter_reduce_(1, lbl_exp, sims, reduce="amax", include_self=False)
        except (AttributeError, RuntimeError):
            for i in range(num_classes):
                mask = (self._natural_labels == i)
                if mask.any():
                    class_sims[0, i] = sims[0, mask].max()

        class_sims[class_sims == float("-inf")] = -1.0

        vals, idxs = torch.topk(class_sims, k=min(top_k, num_classes), dim=1, largest=True)
        vals  = vals[0].cpu().numpy()
        idxs  = idxs[0].cpu().numpy()

        results = []
        for score, idx in zip(vals, idxs):
            name = self._label_name(int(idx))
            results.append(PredictionResult(
                species         = name,
                class_id        = int(idx),
                confidence      = float(score),
                direct_score    = 0.0,
                retrieval_score = float(score),
                method          = "natural_centroid",
            ))
        return results

class FishPipeline:
    """End-to-end classification pipeline for Linux hardware."""

    def __init__(self, config: Config):
        self.config = config
        print("=" * 70)
        print("  Fish Species Classification Pipeline  v2.0 (Linux Optimized)")
        print("=" * 70)

        configure_torch_linux_optimizations(config.DEVICE, config.NUM_WORKERS)

        self.labels = load_labels(config.LABELS_FILE)
        self.num_classes = len(self.labels)

        self.detector   = self._init_detector()
        self.segmentor  = self._init_segmentor()
        self.classifier = FishClassifier(config.CLASSIFIER_MODEL, self.labels, config)

        print("=" * 70)
        print(f"  Device     : {config.DEVICE}")
        print(f"  AMP (FP16) : {config.USE_AMP}")
        print(f"  Classes    : {self.num_classes}")
        print(f"  Input dir  : {config.INPUT_DIR}")
        print(f"  Workers    : {config.NUM_WORKERS}")
        print("=" * 70)

    def _init_detector(self) -> Optional[FishDetector]:
        try:
            return FishDetector(self.config.DETECTOR_MODEL, self.config)
        except Exception as e:
            log_warning(f"Detector unavailable ({e}). Will classify full images.")
            return None

    def _init_segmentor(self) -> Optional[FishSegmentor]:
        try:
            return FishSegmentor(self.config.SEGMENTOR_MODEL, self.config)
        except Exception as e:
            log_warning(f"Segmentor unavailable ({e}). Will skip polygon alignment.")
            return None

    def process_loaded_image(self, image_path: str, image_bgr: np.ndarray) -> dict:
        """Process pre-loaded image array."""
        filename = Path(image_path).name

        detections: List[DetectionBox] = []
        if self.detector is not None:
            try:
                detections = self.detector.detect(image_bgr)
            except Exception as e:
                log_warning(f"Detector failed on {filename}: {e}")

        if not detections:
            h, w = image_bgr.shape[:2]
            detections = [DetectionBox(0.0, 0.0, float(w), float(h), 1.0)]

        all_predictions: List[PredictionResult] = []

        for det in detections:
            crop_bgr = det.crop(image_bgr)

            poly = None
            if self.segmentor is not None:
                try:
                    poly = self.segmentor.segment(crop_bgr)
                except Exception as e:
                    log_warning(f"Segmentor failed: {e}")

            try:
                preds = self.classifier.predict(
                    crop_bgr,
                    bbox=None,
                    poly=poly,
                    top_k=self.config.TOP_K_PREDICTIONS,
                )
                all_predictions.extend(preds)
            except Exception as e:
                log_warning(f"Classifier failed on crop from {filename}: {e}")

        best: Dict[str, PredictionResult] = {}
        for p in all_predictions:
            if p.species not in best or p.confidence > best[p.species].confidence:
                best[p.species] = p

        merged = sorted(best.values(), key=lambda x: x.confidence, reverse=True)
        filtered = [
            p for p in merged
            if p.confidence >= self.config.CONFIDENCE_THRESHOLD
        ][:self.config.TOP_K_PREDICTIONS]

        if len(filtered) == 1:
            result = {
                "Image Name":       filename,
                "Species Predicted": filtered[0].species,
                "Confidence Score":  round(filtered[0].confidence, 6),
            }
        elif len(filtered) > 1:
            result = {
                "Image Name":      filename,
                "Species Count":   len(filtered),
                "Species Detected": [p.to_dict() for p in filtered],
            }
        else:
            top1 = merged[0] if merged else None
            if top1:
                result = {
                    "Image Name":       filename,
                    "Species Predicted": top1.species,
                    "Confidence Score":  round(top1.confidence, 6),
                    "note":             "below_threshold",
                }
            else:
                result = {
                    "Image Name": filename,
                    "error":      "No predictions returned",
                }

        return result

def load_existing_results(output_file: str) -> list:
    out_p = Path(output_file)
    if out_p.exists():
        try:
            with open(out_p, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            log_warning(f"Could not load existing results: {e}")
    return []

def save_results_atomic(output_file: str, results: list):
    """Write output file atomically using temporary file swap (Linux safe)."""
    out_p = Path(output_file)
    out_p.parent.mkdir(parents=True, exist_ok=True)
    tmp_p = out_p.with_suffix(f".tmp.{os.getpid()}")
    try:
        with open(tmp_p, "w", encoding="utf-8") as f:
            json.dump(results, f, indent=2, ensure_ascii=False)
        os.replace(tmp_p, out_p)
    except Exception as e:
        log_error(f"Failed atomic write to {output_file}: {e}")
        if tmp_p.exists():
            try:
                tmp_p.unlink()
            except Exception:
                pass

def image_already_processed(image_path: str, existing_results: list) -> bool:
    rel = Path(image_path).name
    return any(
        r.get("Image Name") == rel or r.get("Image Path") == rel
        for r in existing_results
    )

def move_analyzed_image(image_path: str, output_dir: str) -> Path:
    """
    After FISHSPECIES processes an image:
    1. Delete the unannotated image from FISHDETECTION/output/.
    2. Move the corresponding annotated image from FISHDETECTION/output_annotated/
       to FISHSPECIES/data/output/.
    """
    src_path = Path(image_path)
    filename = src_path.name

    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)
    dst = out / filename
    if dst.exists():
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        dst = out / f"{src_path.stem}_{ts}{src_path.suffix}"

    if src_path.parent.name.endswith("_annotated"):
        annotated_src = src_path
        unannotated_dir = src_path.parent.parent / src_path.parent.name.replace("_annotated", "")
        unannotated_src = unannotated_dir / filename
    else:
        unannotated_src = src_path
        annotated_dir = src_path.parent.parent / f"{src_path.parent.name}_annotated"
        annotated_src = annotated_dir / filename

    if annotated_src.exists():
        shutil.move(str(annotated_src), str(dst))
        log_info(f"  -> Moved annotated image: {annotated_src} -> {dst}")
        if unannotated_src.exists():
            try:
                unannotated_src.unlink()
                log_info(f"  -> Deleted unannotated input: {unannotated_src}")
            except Exception as e:
                log_warning(f"Could not delete unannotated image {unannotated_src}: {e}")
    else:
        if unannotated_src.exists():
            shutil.move(str(unannotated_src), str(dst))
            log_info(f"  -> Moved image: {unannotated_src} -> {dst}")

    return dst

def cleanup_output_files(input_dir: str):
    """
    Deletes any remaining output files in FISHDETECTION/output/ and FISHDETECTION/output_annotated/
    after fish_species_detect.py has completed analysis.
    """
    input_path = Path(input_dir).resolve()
    dirs_to_clean = []

    if input_path.exists() and input_path.is_dir():
        dirs_to_clean.append(input_path)

    if input_path.name == "output":
        annotated_dir = input_path.parent / "output_annotated"
        if annotated_dir.exists() and annotated_dir.is_dir():
            dirs_to_clean.append(annotated_dir)
    elif input_path.name == "output_annotated":
        unannotated_dir = input_path.parent / "output"
        if unannotated_dir.exists() and unannotated_dir.is_dir():
            dirs_to_clean.append(unannotated_dir)

    deleted_count = 0
    for d in dirs_to_clean:
        for ext in ('.jpg', '.jpeg', '.png', '.bmp', '.tiff', '.webp'):
            for img_file in d.glob(f"*{ext}"):
                try:
                    img_file.unlink()
                    deleted_count += 1
                    log_info(f"  -> Cleaned up remaining file: {img_file}")
                except Exception as e:
                    log_warning(f"Could not delete file {img_file}: {e}")
            for img_file in d.glob(f"*{ext.upper()}"):
                try:
                    if img_file.exists():
                        img_file.unlink()
                        deleted_count += 1
                        log_info(f"  -> Cleaned up remaining file: {img_file}")
                except Exception as e:
                    log_warning(f"Could not delete file {img_file}: {e}")

    if deleted_count > 0:
        log_info(f"Post-analysis cleanup: Deleted {deleted_count} remaining file(s) from FISHDETECTION output folder(s).")

def _async_load_image(path_str: str) -> Tuple[str, Optional[np.ndarray]]:
    """Helper function for multithreaded image decoding."""
    img = cv2.imread(path_str)
    return path_str, img

def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Fish Species Classification Pipeline v2 (Linux Optimized)",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("-i", "--input-dir", type=str, help="Input directory containing fish images")
    parser.add_argument("-o", "--output-dir", type=str, help="Output directory for JSON and moved images")
    parser.add_argument("-d", "--device", type=str, help="Inference device: 'cuda', 'cuda:0', or 'cpu'")
    parser.add_argument("--fp16", action="store_true", help="Enable Automatic Mixed Precision (AMP FP16)")
    parser.add_argument("--no-fp16", action="store_true", help="Disable Automatic Mixed Precision (force FP32)")
    parser.add_argument("-w", "--workers", type=int, help="Number of multithreaded image loading workers")
    parser.add_argument("-c", "--conf", type=float, help="Classification confidence threshold (0.0 to 1.0)")
    parser.add_argument("--detector-conf", type=float, help="YOLO detector confidence threshold")
    parser.add_argument("-m", "--method", choices=["natural_centroid", "arcface_logits"], help="Classification scoring method")
    return parser.parse_args()

def main():
    args = parse_args()
    config = Config()
    config.apply_args(args)

    Path(config.OUTPUT_DIR).mkdir(parents=True, exist_ok=True)

    try:
        pipeline = FishPipeline(config)
    except Exception as e:
        log_error(f"Failed to initialise pipeline: {e}")
        import traceback; traceback.print_exc()
        sys.exit(1)

    existing_results = load_existing_results(config.OUTPUT_FILE)
    log_info(f"Loaded {len(existing_results)} existing result(s)")

    input_path = Path(config.INPUT_DIR)
    if not input_path.exists():
        log_error(f"Input directory does not exist: {config.INPUT_DIR}")
        sys.exit(1)

    image_files = []
    for ext in config.IMAGE_EXTENSIONS:
        image_files.extend(glob.glob(str(input_path / f"*{ext}")))
        image_files.extend(glob.glob(str(input_path / f"*{ext.upper()}")))
    image_files = sorted(set(image_files))

    if not image_files:
        log_info(f"No images found to process in: {config.INPUT_DIR}")
        return

    log_info(f"Found {len(image_files)} image(s) in {config.INPUT_DIR}")

    unprocessed_files = [
        f for f in image_files if not image_already_processed(f, existing_results)
    ]
    skipped = len(image_files) - len(unprocessed_files)

    if skipped > 0:
        log_info(f"Skipping {skipped} image(s) already processed")

    if not unprocessed_files:
        log_info("All images already processed.")
        cleanup_output_files(config.INPUT_DIR)
        return

    processed = 0
    errors    = 0
    start     = time.time()

    with ThreadPoolExecutor(max_workers=config.NUM_WORKERS) as pool:
        future_map = {
            pool.submit(_async_load_image, img_path): (idx, img_path)
            for idx, img_path in enumerate(unprocessed_files, 1)
        }

        for future in as_completed(future_map):
            if _INTERRUPTED:
                log_warning("Halting image processing loop due to signal.")
                break

            idx, image_path = future_map[future]
            filename = Path(image_path).name
            prefix = f"[{idx}/{len(unprocessed_files)}]"

            try:
                _, image_bgr = future.result()
                if image_bgr is None:
                    raise ValueError(f"Could not decode image file: {image_path}")

                print(f"{prefix} Processing: {filename}")
                result = pipeline.process_loaded_image(image_path, image_bgr)
                existing_results.append(result)
                processed += 1

                if "Species Detected" in result:
                    for p in result["Species Detected"]:
                        print(
                            f"  - {p['species']:<35} "
                            f"conf={p['confidence']:6.2%}  "
                            f"method={p.get('method','')}"
                        )
                elif "Species Predicted" in result:
                    conf = result.get("Confidence Score", 0)
                    print(f"  - {result['Species Predicted']:<35} conf={conf:6.2%}")
                else:
                    print(f"  - {result}")

                moved = move_analyzed_image(image_path, config.OUTPUT_DIR_IMAGE)
                print(f"  -> Moved to: {moved}")

            except Exception as e:
                log_error(f"Error processing {filename}: {e}")
                import traceback; traceback.print_exc()
                errors += 1

            save_results_atomic(config.OUTPUT_FILE, existing_results)

    elapsed = time.time() - start
    print("=" * 70)
    print(f"  Analysis complete!")
    print(f"  Processed : {processed}")
    print(f"  Skipped   : {skipped}")
    print(f"  Errors    : {errors}")
    print(f"  Total     : {len(existing_results)} result(s) in output JSON")
    print(f"  Elapsed   : {elapsed:.2f}s"
          + (f"  ({elapsed/processed:.2f}s/img)" if processed > 0 else ""))
    print(f"  Output    : {config.OUTPUT_FILE}")
    print("=" * 70)

    cleanup_output_files(config.INPUT_DIR)

if __name__ == "__main__":
    main()
