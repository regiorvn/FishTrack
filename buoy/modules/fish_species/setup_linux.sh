#!/usr/bin/env bash
set -e

echo "======================================================================"
echo "  Setting up Fish Species Classification Pipeline on Linux"
echo "======================================================================"

if ! command -v python3 &> /dev/null; then
    echo "ERROR: python3 could not be found. Please install Python 3.8+."
    exit 1
fi

PYTHON_VER=$(python3 -c 'import sys; print(".".join(map(str, sys.version_info[:2])))')
echo "[OK] Python version detected: $PYTHON_VER"

if command -v nvidia-smi &> /dev/null; then
    echo "[OK] NVIDIA Driver detected:"
    nvidia-smi --query-gpu=name,driver_version,memory.total --format=csv,noheader || true
else
    echo "[INFO] NVIDIA driver not found. Pipeline will run in CPU mode unless PyTorch CUDA is available."
fi

VENV_DIR="venv"
if [ ! -d "$VENV_DIR" ]; then
    echo "[+] Creating Python virtual environment in ./$VENV_DIR..."
    python3 -m venv "$VENV_DIR"
fi

echo "[+] Activating virtual environment..."
source "$VENV_DIR/bin/activate"

echo "[+] Upgrading pip and wheel..."
pip install --upgrade pip wheel setuptools --quiet

echo "[+] Installing PyTorch and dependencies..."
if command -v nvidia-smi &> /dev/null; then
    pip install torch torchvision --index-url https://download.pytorch.org/whl/cu118 --quiet || pip install -r ../../requirements.txt
else
    pip install -r ../../requirements.txt
fi

echo "[+] Verifying required model files..."
MODELS=(
    "../../models/detector_v26_n3/model.pt"
    "../../models/segmentator_fpn_res18_416_1/model.ts"
    "../../models/classification_model_v0.10.2/model.pt"
    "labels.json"
)

ALL_PRESENT=true
for MODEL in "${MODELS[@]}"; do
    if [ -f "$MODEL" ]; then
        echo "  [OK] Found: $MODEL"
    else
        echo "  [MISSING] $MODEL"
        ALL_PRESENT=false
    fi
done

if [ "$ALL_PRESENT" = false ]; then
    echo "WARNING: One or more model files were not found in expected paths."
fi

echo "======================================================================"
echo "  Setup Complete. Run the pipeline with:"
echo "    source venv/bin/activate"
echo "    ./run_linux.sh"
echo "======================================================================"
