#!/usr/bin/env bash
# 描いた絵を動画にするための準備（Wan 2.2 TI2V 5B）。
# 使い方:  bash scripts/05_install_wan_video.sh
#   先に ComfyUI を止めてから実行してください（終わったら立ち上げ直す）。
#
# すること:
#   1. ComfyUI を新しくする（Wan 2.2 の部品は新しい ComfyUI にしかない）
#   2. 動画のモデルを ComfyUI/models/ に入れる（合計 約 18GB。途中で止まっても、もう一度実行すれば続きから）
#
# 環境変数:
#   COMFY_REF=master    ComfyUI のブランチ/タグ
#   SKIP_UPDATE=1       ComfyUI を新しくしない（モデルだけ入れる）
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
export COMFY_DIR="${COMFY_DIR:-${REPO_ROOT}/ComfyUI}"
export VENV_DIR="${COMFY_VENV:-${REPO_ROOT}/venv-comfyui}"
# shellcheck source=scripts/env.sh
source "${SCRIPT_DIR}/env.sh"
COMFY_REF="${COMFY_REF:-master}"

if [[ ! -f "${COMFY_DIR}/main.py" ]]; then
  echo "ComfyUI がありません。先に  bash scripts/03_install_comfyui.sh  を実行してください。" >&2
  exit 1
fi

# --- 1. ComfyUI を新しくする ----------------------------------------------------
if [[ "${SKIP_UPDATE:-0}" != "1" ]]; then
  echo "==> ComfyUI を新しくする"
  git -C "${COMFY_DIR}" fetch --quiet origin "${COMFY_REF}" || true
  git -C "${COMFY_DIR}" checkout --quiet "${COMFY_REF}" || true
  git -C "${COMFY_DIR}" pull --quiet --ff-only origin "${COMFY_REF}" \
    || echo "    警告: ComfyUI を新しくできませんでした（手で変えたファイルがあるかもしれません）。" >&2
  if command -v uv >/dev/null 2>&1; then
    # torch 系は入れ直さない（ROCm 版が別の物に置き換わるのを防ぐ）
    filtered="$(mktemp)"
    grep -viE '^[[:space:]]*(torch|torchaudio|torchvision)([[:space:]<>=!~;\[]|$)' "${COMFY_DIR}/requirements.txt" > "${filtered}"
    uv pip install -r "${filtered}"
    rm -f "${filtered}"
    uv pip install av   # 動画の保存に使う
  else
    echo "    警告: uv がないため、ComfyUI の部品を入れ直せませんでした。" >&2
  fi
fi

# --- 2. モデル ------------------------------------------------------------------
download() {  # $1=url $2=保存先  （既にあればスキップ、途中からの再開に対応）
  if [[ -s "$2" ]]; then
    echo "    スキップ（取得済み）: ${2#"${COMFY_DIR}/"}"
    return 0
  fi
  echo "    取得: ${2#"${COMFY_DIR}/"}"
  mkdir -p "$(dirname "$2")"
  curl -fL --retry 3 -C - -o "$2.part" "$1"
  mv "$2.part" "$2"
}

M="${COMFY_DIR}/models"
HF22=https://huggingface.co/Comfy-Org/Wan_2.2_ComfyUI_Repackaged/resolve/main/split_files
HF21=https://huggingface.co/Comfy-Org/Wan_2.1_ComfyUI_repackaged/resolve/main/split_files
echo "==> 動画のモデル（Wan 2.2 TI2V 5B）"
download "${HF22}/diffusion_models/wan2.2_ti2v_5B_fp16.safetensors" "${M}/diffusion_models/wan2.2_ti2v_5B_fp16.safetensors"
download "${HF22}/vae/wan2.2_vae.safetensors" "${M}/vae/wan2.2_vae.safetensors"
download "${HF21}/text_encoders/umt5_xxl_fp8_e4m3fn_scaled.safetensors" "${M}/text_encoders/umt5_xxl_fp8_e4m3fn_scaled.safetensors"

echo
echo "完了。ComfyUI を立ち上げ直してから、動画を作ってください:"
echo "  cd ~/clode/illust && python -m illustgen video -i <絵のパス> -m \"she smiles and waves her hand\""
