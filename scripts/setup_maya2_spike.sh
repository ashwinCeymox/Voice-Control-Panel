#!/usr/bin/env bash
set -euo pipefail

if [ -n "${POD_CACHE_DIR:-}" ]; then
    export HF_HOME="${HF_HOME:-${POD_CACHE_DIR}/huggingface}"
    MAYA_DIR="${POD_CACHE_DIR}/maya2"
else
    MAYA_DIR="/agent/maya2"
fi
REPO_DIR="${MAYA_DIR}/maya2-native"
VENV_DIR="${MAYA_DIR}/.venv"
REPO_URL="https://github.com/MayaResearch/maya2-native.git"
TAG="v1.0"

echo "=== GPU memory BEFORE Maya 2 setup ==="
if command -v nvidia-smi >/dev/null 2>&1; then
    nvidia-smi --query-gpu=memory.used,memory.total --format=csv
else
    echo "nvidia-smi not found"
fi

mkdir -p "${MAYA_DIR}"

if [ -d "${REPO_DIR}/.git" ]; then
    CURRENT_TAG=$(git -C "${REPO_DIR}" describe --tags --exact-match 2>/dev/null || true)
    if [ "${CURRENT_TAG}" = "${TAG}" ]; then
        echo "[OK] ${REPO_DIR} already at tag ${TAG}, skipping clone."
    else
        echo "[INFO] Updating ${REPO_DIR} to tag ${TAG}..."
        git -C "${REPO_DIR}" fetch --tags --depth 1 origin "refs/tags/${TAG}:refs/tags/${TAG}"
        git -C "${REPO_DIR}" checkout -f "tags/${TAG}"
    fi
else
    echo "[INFO] Cloning ${REPO_URL} (${TAG}) into ${REPO_DIR}..."
    git clone --branch "${TAG}" --depth 1 "${REPO_URL}" "${REPO_DIR}"
fi

if [ ! -d "${VENV_DIR}" ]; then
    echo "[INFO] Creating isolated venv at ${VENV_DIR}..."
    python3 -m venv "${VENV_DIR}"
else
    echo "[OK] Isolated venv already exists at ${VENV_DIR}."
fi

echo "[INFO] Installing maya3[server], fastapi, uvicorn, numpy with CUDA 12.8 torch index inside ${VENV_DIR} ONLY..."
"${VENV_DIR}/bin/pip" install --upgrade pip
"${VENV_DIR}/bin/pip" install -e "${REPO_DIR}[server]" fastapi uvicorn numpy --extra-index-url https://download.pytorch.org/whl/cu128

echo "=== Isolated venv PyTorch / CUDA / server check ==="
"${VENV_DIR}/bin/python" -c "import torch, fastapi, uvicorn, numpy, maya3; print('torch:', torch.__version__, 'cuda_available:', torch.cuda.is_available())"

echo "=== GPU memory AFTER Maya 2 setup ==="
if command -v nvidia-smi >/dev/null 2>&1; then
    nvidia-smi --query-gpu=memory.used,memory.total --format=csv
fi

echo ""
echo "[DONE] Maya 2 isolated setup complete."
echo "Run the spike with:"
echo "  ${VENV_DIR}/bin/python scripts/spike_maya2.py"
