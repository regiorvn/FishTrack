#!/usr/bin/env bash
set -e

if [ -d "venv" ] && [ -z "$VIRTUAL_ENV" ]; then
    source venv/bin/activate
fi

export PYTHONUNBUFFERED=1
export PYTORCH_CUDA_ALLOC_CONF="expandable_segments:True"

if [ -z "$OMP_NUM_THREADS" ] && command -v nproc &> /dev/null; then
    export OMP_NUM_THREADS=$(nproc)
    export MKL_NUM_THREADS=$(nproc)
fi

echo "======================================================================"
echo "  Starting Fish Species Classification Pipeline"
echo "======================================================================"
echo "  OMP_NUM_THREADS          : ${OMP_NUM_THREADS:-default}"
echo "  PYTORCH_CUDA_ALLOC_CONF : $PYTORCH_CUDA_ALLOC_CONF"
echo "======================================================================"

python3 fish_species_detect.py "$@"
