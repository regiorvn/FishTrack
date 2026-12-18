"""Merge object detection counts with fine-grained species classifications."""

import json
from collections import defaultdict
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DETECT_PATH = BASE_DIR.parent / "fish_detection" / "data" / "fish_detect_results.json"
ANALYSIS_PATH = BASE_DIR.parent / "fish_species" / "data" / "fish_analysis_results.json"
OUTPUT_PATH = BASE_DIR / "data" / "compiled_fish_results.json"


def load_json(path: Path, default):
    if not path.exists():
        return default
    with open(path, "r", encoding="utf-8") as handle:
        return json.load(handle)


def safe_delete(path: Path) -> None:
    try:
        if path.exists():
            path.unlink()
            print(f"[CLEANUP] Deleted: {path}")
    except Exception as exc:
        print(f"[WARN] Failed to delete {path}: {exc}")


def main() -> None:
    detect_data = load_json(DETECT_PATH, {"detections": []})
    analysis_data = load_json(ANALYSIS_PATH, [])

    detection_counter = defaultdict(lambda: {"count": 0, "timestamp": None})

    for det in detect_data.get("detections", []):
        img = det["Image Name"]
        detection_counter[img]["count"] += 1
        detection_counter[img]["timestamp"] = det.get("Timestamp")

    species_map = {}
    if isinstance(analysis_data, list):
        for entry in analysis_data:
            if not isinstance(entry, dict) or "Image Name" not in entry:
                continue
            img_name = entry["Image Name"]
            species_list = []
            if "Species Detected" in entry:
                for sp in entry.get("Species Detected", []):
                    species_list.append(
                        {
                            "species": sp.get("species"),
                            "confidence": sp.get("confidence"),
                            "direct_score": sp.get("direct_score", 0.0),
                            "retrieval_score": sp.get("retrieval_score", 0.0),
                        }
                    )
            elif "Species Predicted" in entry:
                species_list.append(
                    {
                        "species": entry.get("Species Predicted"),
                        "confidence": entry.get("Confidence Score", 0.0),
                        "direct_score": 0.0,
                        "retrieval_score": entry.get("Confidence Score", 0.0),
                    }
                )
            species_map[img_name] = species_list

    merged_results = [
        {
            "Image Name": image_name,
            "Timestamp": info["timestamp"],
            "Fish Detected": info["count"],
            "Species Detected": species_map.get(image_name, []),
        }
        for image_name, info in detection_counter.items()
    ]

    OUTPUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(OUTPUT_PATH, "w", encoding="utf-8") as handle:
        json.dump(merged_results, handle, indent=2)

    print(f"[OK] Merged results saved to: {OUTPUT_PATH}")
    safe_delete(DETECT_PATH)
    safe_delete(ANALYSIS_PATH)


if __name__ == "__main__":
    main()
