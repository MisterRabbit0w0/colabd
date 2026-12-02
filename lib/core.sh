#!/usr/bin/env bash
# ==============================================================================
# colabd - Core configuration, state paths, multi-account CLI wrapper, metadata
# Compatible with Bash 3.2+ (macOS and Linux)
# ==============================================================================

COLABD_VERSION="0.1.0"

CONFIG_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/colabd"
ACCOUNTS_DIR="${CONFIG_DIR}/accounts"
COLAB_CLI_CONFIG_DIR="${COLAB_CLI_CONFIG_DIR:-$HOME/.config/colab-cli}"
LEGACY_CONFIG_FILE="${XDG_CONFIG_HOME:-$HOME/.config}/colab-maya/config.env"
CONFIG_FILE="${CONFIG_DIR}/config.env"

STATE_DIR="$(mktemp -d "${TMPDIR:-/tmp}/colabd.XXXXXX")"
RUNNER_PY="${STATE_DIR}/session_runner.py"
REMOTE_LOG="${STATE_DIR}/remote.log"
SSH_LOG="${STATE_DIR}/ssh.log"

EXEC_PID=""
SSH_PID=""
MANAGED_SESSION=0
ACTIVE_SESSION_NAME=""
ACTIVE_SESSION_HAS_OWNER=0
ACTIVE_SESSION_ACCOUNT=""
ACTIVE_SESSION_AUTH_MODE=""

# Signal-safe OAuth2 keyring swap recovery state (restored by cleanup_on_exit on Ctrl+C)
OAUTH_SWAP_ACTIVE=0
OAUTH_SWAP_BACKUP_FILE=""
OAUTH_SWAP_HAD_PREV=0

# Auth probe cache: missing_cli | unauth | insufficient_scope | ok | unknown
AUTH_STATE="unknown"
AUTH_DETAIL=""
AUTH_EMAIL=""
AUTH_NOTE=""
AUTH_MISSING_REQ_SCOPES=""
AUTH_MISSING_OPT_SCOPES=""

ADC_SCOPES="openid,https://www.googleapis.com/auth/cloud-platform,https://www.googleapis.com/auth/userinfo.email,https://www.googleapis.com/auth/colaboratory"
ADC_FULL_DRIVE_SCOPES="${ADC_SCOPES},https://www.googleapis.com/auth/drive"
FIELD_SEP=$'\037'

if [[ -t 1 && -z "${NO_COLOR:-}" ]]; then
  C_RESET=$'\033[0m'
  C_BOLD=$'\033[1m'
  C_DIM=$'\033[2m'
  C_CYAN=$'\033[36m'
  C_GREEN=$'\033[32m'
  C_YELLOW=$'\033[33m'
  C_RED=$'\033[31m'
else
  C_RESET="" C_BOLD="" C_DIM="" C_CYAN="" C_GREEN="" C_YELLOW="" C_RED=""
fi

generate_api_key() {
  if command -v openssl >/dev/null 2>&1; then
    echo "sk-colabd-$(openssl rand -hex 16)"
  else
    echo "sk-colabd-$(date +%s)-$RANDOM$RANDOM"
  fi
}

reset_defaults() {
  SESSION_NAME="colabd-llm"
  ACTIVE_ACCOUNT=""                            # Canonical account ID: <email> (oauth2) or adc:<email> (adc)
  COLAB_AUTH_MODE="oauth2"                     # oauth2 | adc
  AUTO_ADOPT_EXTERNAL="1"                      # 1: auto-adopt pre-existing external login; 0 after explicit logout/remove
  AUTO_GCP_AUTH="0"                            # 1: run `colab auth` on session start
  GPU_TYPE="G4"                                # G4 (RTX PRO 6000 96GB) | H100 | A100 | L4 | T4
  HIGH_MEM="1"                                 # 1: pass --high-mem, 0: standard RAM (required for Free T4)
  ENGINE_TYPE="auto"                           # auto | strata | maya
  MODEL_PRESET="ds4-abliterated-128g"          # Default preset ID (switch via 'colabd use' or Settings)
  CUSTOM_HF_REPO=""                            # Custom HF repo for custom presets
  CUSTOM_HF_FILE=""                            # Custom HF filename (.strata / .gguf) or catalog model tag
  CUSTOM_ENGINE_FAMILY="inkling-2-mini"        # Engine model family or custom model argument
  MAYA_CONTEXT="65536"                         # 32768 | 65536 | 131072 | 262144
  MAYA_DRAFTING="on"                           # on | off | measure
  STRATA_KV_FORMAT="auto"                      # auto | int8 | k8v4 | q4_0 | fp8 | fp16 | <custom>
  STRATA_PARALLEL="1"                          # 1..64 concurrent slots
  STRATA_BUILD_FALLBACK="auto"                 # auto | prebuilt | source
  MAYA_ABLATION="on"                           # on | off (--ablation flag for Project Maya)
  MAYA_ABLATE_DEFAULT="off"                    # on | off (patch --ablate-default in maya-*.json)

  STORAGE_MODE="auto"                          # auto | nvme_engram | drive_engram | drive_full | local_nvme
  HF_DOWNLOAD_CONCURRENCY="8"                  # 1..16 concurrent HTTP Range workers for local NVMe HF downloads
  DRIVE_WRITE_MODE="auto"                      # auto | api_stream | fuse (Direct-to-Drive write transport)
  DRIVE_MOUNT_MODE="auto"                      # auto | rclone | colab (Google Drive mount backend)
  DRIVE_QUOTA_PROJECT=""                       # Optional GCP quota project ID (X-Goog-User-Project for default 764086051850 client)
  EXPERT_RAM_POLICY="auto"                     # auto | force_ram | allow_disk

  CUSTOM_MODELS_DIR="/content/maya-models"
  DRIVE_CACHE_DIR="/content/drive/MyDrive/maya-models"

  TUNNEL_MODE="cf_quick"                       # cf_quick | cf_named | ssh
  CF_TUNNEL_TOKEN=""
  CF_PUBLIC_HOSTNAME=""
  HF_TOKEN="${HF_TOKEN:-}"
  MAYA_API_KEY="$(generate_api_key)"
  MAYA_PORT="8081"
  LOCAL_BIND="127.0.0.1"
  NO_VISION="0"
  WEB_UI="1"
}

save_config() {
  mkdir -p "$CONFIG_DIR"
  chmod 700 "$CONFIG_DIR" 2>/dev/null || true
  local tmp_cfg="${CONFIG_FILE}.tmp.$$"
  (
    umask 077
    {
      echo "# colabd local configuration (mode 0600, do not commit)"
      printf 'SESSION_NAME=%q\n' "$SESSION_NAME"
      printf 'ACTIVE_ACCOUNT=%q\n' "$ACTIVE_ACCOUNT"
      printf 'COLAB_AUTH_MODE=%q\n' "$COLAB_AUTH_MODE"
      printf 'AUTO_ADOPT_EXTERNAL=%q\n' "$AUTO_ADOPT_EXTERNAL"
      printf 'AUTO_GCP_AUTH=%q\n' "$AUTO_GCP_AUTH"
      printf 'GPU_TYPE=%q\n' "$GPU_TYPE"
      printf 'HIGH_MEM=%q\n' "$HIGH_MEM"
      printf 'ENGINE_TYPE=%q\n' "$ENGINE_TYPE"
      printf 'MODEL_PRESET=%q\n' "$MODEL_PRESET"
      printf 'CUSTOM_HF_REPO=%q\n' "$CUSTOM_HF_REPO"
      printf 'CUSTOM_HF_FILE=%q\n' "$CUSTOM_HF_FILE"
      printf 'CUSTOM_ENGINE_FAMILY=%q\n' "$CUSTOM_ENGINE_FAMILY"
      printf 'MAYA_CONTEXT=%q\n' "$MAYA_CONTEXT"
      printf 'MAYA_DRAFTING=%q\n' "$MAYA_DRAFTING"
      printf 'STRATA_KV_FORMAT=%q\n' "$STRATA_KV_FORMAT"
      printf 'STRATA_PARALLEL=%q\n' "$STRATA_PARALLEL"
      printf 'STRATA_BUILD_FALLBACK=%q\n' "$STRATA_BUILD_FALLBACK"
      printf 'MAYA_ABLATION=%q\n' "$MAYA_ABLATION"
      printf 'MAYA_ABLATE_DEFAULT=%q\n' "$MAYA_ABLATE_DEFAULT"
      printf 'STORAGE_MODE=%q\n' "$STORAGE_MODE"
      printf 'HF_DOWNLOAD_CONCURRENCY=%q\n' "$HF_DOWNLOAD_CONCURRENCY"
      printf 'DRIVE_WRITE_MODE=%q\n' "$DRIVE_WRITE_MODE"
      printf 'DRIVE_MOUNT_MODE=%q\n' "$DRIVE_MOUNT_MODE"
      printf 'DRIVE_QUOTA_PROJECT=%q\n' "$DRIVE_QUOTA_PROJECT"
      printf 'EXPERT_RAM_POLICY=%q\n' "$EXPERT_RAM_POLICY"
      printf 'CUSTOM_MODELS_DIR=%q\n' "$CUSTOM_MODELS_DIR"
      printf 'DRIVE_CACHE_DIR=%q\n' "$DRIVE_CACHE_DIR"
      printf 'TUNNEL_MODE=%q\n' "$TUNNEL_MODE"
      printf 'CF_TUNNEL_TOKEN=%q\n' "$CF_TUNNEL_TOKEN"
      printf 'CF_PUBLIC_HOSTNAME=%q\n' "$CF_PUBLIC_HOSTNAME"
      printf 'HF_TOKEN=%q\n' "$HF_TOKEN"
      printf 'MAYA_API_KEY=%q\n' "$MAYA_API_KEY"
      printf 'MAYA_PORT=%q\n' "$MAYA_PORT"
      printf 'LOCAL_BIND=%q\n' "$LOCAL_BIND"
      printf 'NO_VISION=%q\n' "$NO_VISION"
      printf 'WEB_UI=%q\n' "$WEB_UI"
    } > "$tmp_cfg"
  )
  chmod 600 "$tmp_cfg" 2>/dev/null || true
  mv "$tmp_cfg" "$CONFIG_FILE"
}

load_config() {
  reset_defaults
  if [[ ! -f "$CONFIG_FILE" && -f "$LEGACY_CONFIG_FILE" ]]; then
    mkdir -p "$CONFIG_DIR"
    chmod 700 "$CONFIG_DIR" 2>/dev/null || true
    cp "$LEGACY_CONFIG_FILE" "$CONFIG_FILE"
    chmod 600 "$CONFIG_FILE" 2>/dev/null || true
  fi
  if [[ -f "$CONFIG_FILE" ]]; then
    chmod 600 "$CONFIG_FILE" 2>/dev/null || true
    # shellcheck disable=SC1090
    source "$CONFIG_FILE"
    case "$STORAGE_MODE" in
      drive_hybrid) STORAGE_MODE="nvme_engram" ;;
      custom_ssd)   STORAGE_MODE="local_nvme" ;;
    esac
    case "${DRIVE_WRITE_MODE:-auto}" in
      auto|api_stream|fuse) ;;
      *) DRIVE_WRITE_MODE="auto" ;;
    esac
    case "${DRIVE_MOUNT_MODE:-auto}" in
      auto|rclone|colab) ;;
      *) DRIVE_MOUNT_MODE="auto" ;;
    esac
    if [[ ! "${HF_DOWNLOAD_CONCURRENCY:-8}" =~ ^[0-9]+$ || "${HF_DOWNLOAD_CONCURRENCY:-8}" -lt 1 || "${HF_DOWNLOAD_CONCURRENCY:-8}" -gt 16 ]]; then
      HF_DOWNLOAD_CONCURRENCY="8"
    fi
    STRATA_KV_FORMAT="$(normalize_kv_format "${STRATA_KV_FORMAT:-auto}")"
    if [[ -z "$STRATA_KV_FORMAT" ]]; then
      STRATA_KV_FORMAT="auto"
    fi
  else
    save_config
  fi
}

normalize_kv_format() {
  local raw="${1:-}"
  printf '%s' "$raw" | sed 's/^[[:space:]]*//;s/[[:space:]]*$//' | tr '[:upper:]' '[:lower:]'
}

is_valid_kv_format() {
  local val="${1:-}"
  [[ -n "$val" && "$val" =~ ^[A-Za-z0-9._+-]+$ ]]
}

set_kv_format_validated() {
  local norm=""
  norm="$(normalize_kv_format "${1:-}")"
  if ! is_valid_kv_format "$norm"; then
    return 1
  fi
  STRATA_KV_FORMAT="$norm"
  return 0
}

account_dir_path() {
  local acct="${1-}"
  [[ -z "$acct" ]] && return 1
  account_store path "$ACCOUNTS_DIR" "$acct" 2>/dev/null
}

colab_session_config_path() {
  local acct="${1-}"
  if [[ -n "$acct" ]]; then
    local pdir=""
    if pdir="$(account_dir_path "$acct")"; then
      echo "${pdir}/sessions.json"
      return 0
    fi
  fi
  echo "${COLAB_CLI_CONFIG_DIR}/sessions.json"
}

# Strictly resolves ADC credentials path.
# When an explicit managed account ID is supplied, NEVER silently falls back to host global ADC!
colab_adc_credentials_path() {
  local acct="${1-}"
  if [[ -n "$acct" ]]; then
    local pdir=""
    if pdir="$(account_dir_path "$acct")" && [[ -f "${pdir}/adc.json" ]]; then
      echo "${pdir}/adc.json"
      return 0
    fi
    return 1
  fi
  echo "${GOOGLE_APPLICATION_CREDENTIALS:-${CLOUDSDK_CONFIG:-$HOME/.config/gcloud}/application_default_credentials.json}"
  return 0
}

resolve_colab_vm_auth_python() {
  local colab_bin="${1:-}"
  if [[ -z "$colab_bin" ]]; then
    colab_bin="$(resolve_colab_bin 2>/dev/null || true)"
  fi
  [[ -z "$colab_bin" || ! -f "$colab_bin" || ! -f "${COLABD_LIB_DIR}/colab_vm_auth.py" ]] && return 1
  grep -q 'colab_cli' "$colab_bin" 2>/dev/null || return 1

  local colab_dir=""
  colab_dir="$(dirname "$colab_bin")"
  if [[ -x "${colab_dir}/python" ]] && "${colab_dir}/python" -c "import colab_cli" >/dev/null 2>&1; then
    echo "${colab_dir}/python"
    return 0
  elif [[ -x "${colab_dir}/python3" ]] && "${colab_dir}/python3" -c "import colab_cli" >/dev/null 2>&1; then
    echo "${colab_dir}/python3"
    return 0
  fi

  local shebang_py=""
  shebang_py="$(resolve_colab_python "$colab_bin" 2>/dev/null || true)"
  if [[ -n "$shebang_py" && -x "$shebang_py" ]] && "$shebang_py" -c "import colab_cli" >/dev/null 2>&1; then
    echo "$shebang_py"
    return 0
  fi
  return 1
}

_run_colab_vm_auth() {
  local auth_mode="$1"
  local acct="$2"
  shift 2

  local colab_bin=""
  colab_bin="$(resolve_colab_bin 2>/dev/null || true)"
  local vm_auth_py=""
  if ! vm_auth_py="$(resolve_colab_vm_auth_python "$colab_bin" 2>/dev/null)"; then
    return 127
  fi

  local sess_cfg=""
  if [[ -n "$acct" ]]; then
    sess_cfg="$(colab_session_config_path "$acct")"
  elif [[ "$COLAB_CLI_CONFIG_DIR" != "$HOME/.config/colab-cli" ]]; then
    sess_cfg="${COLAB_CLI_CONFIG_DIR}/sessions.json"
  fi

  local adc_override=""
  if [[ "$auth_mode" == "adc" && -n "$acct" ]]; then
    adc_override="$(colab_adc_credentials_path "$acct" 2>/dev/null || true)"
    [[ -z "$adc_override" ]] && return 4
  fi

  local subcmd="$1"
  shift
  local vm_args=("$subcmd" --auth "$auth_mode")
  [[ -n "$sess_cfg" ]] && vm_args+=(--config "$sess_cfg")
  vm_args+=("$@")

  if [[ -n "$adc_override" ]]; then
    COLAB_CLI_CONFIG_DIR="$COLAB_CLI_CONFIG_DIR" \
      COLABD_DRIVE_QUOTA_PROJECT="${DRIVE_QUOTA_PROJECT:-${COLABD_DRIVE_QUOTA_PROJECT:-}}" \
      GOOGLE_APPLICATION_CREDENTIALS="$adc_override" \
      "$vm_auth_py" "${COLABD_LIB_DIR}/colab_vm_auth.py" "${vm_args[@]}"
  else
    COLAB_CLI_CONFIG_DIR="$COLAB_CLI_CONFIG_DIR" \
      COLABD_DRIVE_QUOTA_PROJECT="${DRIVE_QUOTA_PROJECT:-${COLABD_DRIVE_QUOTA_PROJECT:-}}" \
      "$vm_auth_py" "${COLABD_LIB_DIR}/colab_vm_auth.py" "${vm_args[@]}"
  fi
}

colab_cli_for() {
  local auth_mode="$1"
  local acct="$2"
  shift 2

  local colab_bin=""
  if ! colab_bin="$(resolve_colab_bin 2>/dev/null)"; then
    echo "${C_RED}[错误] 未找到 colab 命令，请运行 'colabd env setup' 初始化独立 uv 运行环境。${C_RESET}" >&2
    return 127
  fi

  local sess_cfg=""
  if [[ -n "$acct" ]]; then
    sess_cfg="$(colab_session_config_path "$acct")"
    mkdir -p "$(dirname "$sess_cfg")"
    chmod 700 "$(dirname "$sess_cfg")" 2>/dev/null || true
  elif [[ "$COLAB_CLI_CONFIG_DIR" != "$HOME/.config/colab-cli" ]]; then
    sess_cfg="${COLAB_CLI_CONFIG_DIR}/sessions.json"
    mkdir -p "$(dirname "$sess_cfg")"
  fi

  local adc_override=""
  if [[ "$auth_mode" == "adc" && -n "$acct" ]]; then
    if ! adc_override="$(colab_adc_credentials_path "$acct")"; then
      echo "${C_RED}[错误] 账号 '${acct}' 缺少本地 ADC 凭证文件 (adc.json)，已拒绝回退至宿主机全局 ADC（防止串号）。请运行 'colabd auth refresh ${acct}'。${C_RESET}" >&2
      return 1
    fi
  fi

  # Dispatch `colab_cli auth` through lib/colab_vm_auth.py (supports silent provisioning from single local login
  # and works around google-colab-cli v0.8.0's broken `colab auth` stdin_hook).
  if [[ "${1:-}" == "auth" && "${COLABD_USE_NATIVE_COLAB_AUTH:-0}" != "1" ]]; then
    local vm_auth_py=""
    if vm_auth_py="$(resolve_colab_vm_auth_python "$colab_bin" 2>/dev/null)"; then
      shift
      _run_colab_vm_auth "$auth_mode" "$acct" auth "$@"
      return $?
    fi
  fi

  if [[ -n "$adc_override" && -n "$sess_cfg" ]]; then
    GOOGLE_APPLICATION_CREDENTIALS="$adc_override" "$colab_bin" --config "$sess_cfg" --auth "$auth_mode" "$@"
  elif [[ -n "$adc_override" ]]; then
    GOOGLE_APPLICATION_CREDENTIALS="$adc_override" "$colab_bin" --auth "$auth_mode" "$@"
  elif [[ -n "$sess_cfg" ]]; then
    "$colab_bin" --config "$sess_cfg" --auth "$auth_mode" "$@"
  else
    "$colab_bin" --auth "$auth_mode" "$@"
  fi
}

colab_cli() {
  colab_cli_for "$COLAB_AUTH_MODE" "$ACTIVE_ACCOUNT" "$@"
}

colab_vm_drive_auth_ready() {
  local sess="$1"
  _run_colab_vm_auth "$COLAB_AUTH_MODE" "$ACTIVE_ACCOUNT" check -s "$sess" >/dev/null 2>&1
}

colab_vm_provision_drive_auth() {
  local sess="$1"
  shift
  _run_colab_vm_auth "$COLAB_AUTH_MODE" "$ACTIVE_ACCOUNT" provision -s "$sess" "$@"
}

colab_vm_mount_drive_rclone() {
  local sess="$1"
  shift
  _run_colab_vm_auth "$COLAB_AUTH_MODE" "$ACTIVE_ACCOUNT" mount-drive -s "$sess" "$@"
}

format_account_label() {
  local acct="${1-}"
  local mode="${2:-$COLAB_AUTH_MODE}"
  local note="${3-}"
  if [[ -n "$acct" ]]; then
    if [[ -n "$note" ]]; then
      echo "${acct} (${mode} | ${note})"
    else
      echo "${acct} (${mode})"
    fi
  else
    echo "未登录 (${mode})"
  fi
}

mask_secret() {
  local s="${1:-}"
  local len=${#s}
  if [[ $len -eq 0 ]]; then
    echo "(未配置)"
  elif [[ $len -le 8 ]]; then
    echo "****"
  else
    echo "${s:0:4}****${s:$((len - 4)):4}"
  fi
}

model_registry() {
  local host_py=""
  host_py="$(resolve_host_python 2>/dev/null || command -v python3 2>/dev/null || true)"
  if [[ -z "$host_py" ]]; then
    return 127
  fi
  COLABD_ENGINE_TYPE="${ENGINE_TYPE:-auto}" \
    COLABD_CUSTOM_HF_REPO="${CUSTOM_HF_REPO:-}" \
    COLABD_CUSTOM_HF_FILE="${CUSTOM_HF_FILE:-}" \
    COLABD_CUSTOM_ENGINE_FAMILY="${CUSTOM_ENGINE_FAMILY:-}" \
    "$host_py" "${COLABD_LIB_DIR}/model_registry.py" "$@"
}

resolve_effective_engine() {
  local preset="${1:-$MODEL_PRESET}"
  local out=""
  out="$(model_registry field "$preset" engine 2>/dev/null || true)"
  if [[ -n "$out" ]]; then
    echo "$out"
  elif [[ "$ENGINE_TYPE" == "strata" || "$ENGINE_TYPE" == "maya" ]]; then
    echo "$ENGINE_TYPE"
  else
    echo "maya"
  fi
}

engine_label() {
  case "${1:-$(resolve_effective_engine)}" in
    strata) echo "Strata (Niko1221/Strata)" ;;
    maya)   echo "Project Maya (mw00/project-maya)" ;;
    *)      echo "${1:-maya}" ;;
  esac
}

model_title() {
  local out=""
  out="$(model_registry field "${1:-$MODEL_PRESET}" title 2>/dev/null || true)"
  echo "${out:-$1}"
}

model_desc() {
  local out=""
  out="$(model_registry field "${1:-$MODEL_PRESET}" desc 2>/dev/null || true)"
  echo "${out:-$1}"
}

model_tier() {
  local out=""
  out="$(model_registry field "${1:-$MODEL_PRESET}" tier 2>/dev/null || true)"
  echo "${out:-custom}"
}

model_requires_hf_token() {
  local flag=""
  flag="$(model_registry field "${1:-$MODEL_PRESET}" requires_hf_token_flag 2>/dev/null || echo "0")"
  [[ "$flag" == "1" ]]
}

model_hf_gated_url() {
  model_registry field "${1:-$MODEL_PRESET}" hf_gated_url 2>/dev/null || true
}

model_has_engram() {
  local flag=""
  flag="$(model_registry field "${1:-$MODEL_PRESET}" has_engram_flag 2>/dev/null || echo "0")"
  [[ "$flag" == "1" ]]
}

model_total_gb() {
  local out=""
  out="$(model_registry field "${1:-$MODEL_PRESET}" disk_gb 2>/dev/null || true)"
  if [[ "$out" =~ ^[0-9]+$ ]]; then
    echo "$out"
  else
    echo 120
  fi
}

model_recommended_gpu() {
  local out=""
  out="$(model_registry field "${1:-$MODEL_PRESET}" recommended_gpu 2>/dev/null || true)"
  echo "${out:-G4}"
}

model_recommended_high_mem() {
  local out=""
  out="$(model_registry field "${1:-$MODEL_PRESET}" high_mem_flag 2>/dev/null || true)"
  echo "${out:-1}"
}

model_recommended_context() {
  local out=""
  out="$(model_registry field "${1:-$MODEL_PRESET}" recommended_context 2>/dev/null || true)"
  echo "${out:-65536}"
}

model_recommended_storage() {
  local out=""
  out="$(model_registry field "${1:-$MODEL_PRESET}" recommended_storage 2>/dev/null || true)"
  echo "${out:-auto}"
}

apply_recommended_hardware_for_preset() {
  local preset="${1:-$MODEL_PRESET}"
  GPU_TYPE="$(model_recommended_gpu "$preset")"
  HIGH_MEM="$(model_recommended_high_mem "$preset")"
  MAYA_CONTEXT="$(model_recommended_context "$preset")"
  STORAGE_MODE="$(model_recommended_storage "$preset")"
}

strata_fallback_desc() {
  case "${1:-$STRATA_BUILD_FALLBACK}" in
    auto)     echo "智能选择 (驱动 >= 575.51 走官方预编译秒装，低驱动自动回退源码编译)" ;;
    prebuilt) echo "仅官方预编译包 (极速免编译，要求 Colab 驱动 >= 575.51)" ;;
    source)   echo "强制源码编译 (按当前节点 nvcc 原生架构编译，兼容旧驱动 T4)" ;;
    *)        echo "$1" ;;
  esac
}

maya_ablation_desc() {
  if [[ "${MAYA_ABLATION:-on}" != "on" ]]; then
    echo "关闭 (--ablation off)"
  elif [[ "${MAYA_ABLATE_DEFAULT:-off}" == "on" ]]; then
    echo "全局默认开启 (--ablation on + --ablate-default on，所有请求默认去拒绝)"
  else
    echo "已加载向量 / 按请求开启 (--ablation on，默认 off，请求体传 ablate:true 触发)"
  fi
}

storage_desc() {
  case "$1" in
    auto)         echo "自动匹配 (本地盘够大走 local_nvme 免挂云盘；超容外挂表模型选 nvme_engram 扩容)" ;;
    nvme_engram)  echo "反向跨盘扩容 (外挂查表直落本地 NVMe + 主权重直落 Google Drive 全进内存，推理零网盘 I/O)" ;;
    drive_engram) echo "正向跨盘扩容 (主权重直落本地 NVMe + 外挂查表直落 Google Drive 软链读取)" ;;
    drive_full)   echo "全量云盘扩容 (所有文件直接落盘并读取于 ${DRIVE_CACHE_DIR})" ;;
    local_nvme)   echo "纯本地高速盘 (${CUSTOM_MODELS_DIR}，不挂载云盘，并发高速直连 Hugging Face)" ;;
    *)            echo "$1" ;;
  esac
}

drive_write_mode_desc() {
  case "${1:-$DRIVE_WRITE_MODE}" in
    auto)       echo "智能双通道 (静默注入/已有 Drive 凭证时优先 API 流式直传 0 本地缓存，否则 FUSE 直写 + 水位背压)" ;;
    api_stream) echo "强制 Drive REST API v3 流式直传 (0 本地写缓存、HTTP 200 真落盘，优先静默免验证注入凭证)" ;;
    fuse)       echo "纯 FUSE 直落 (/content/drive 顺序直写 + 本地根盘水位背压)" ;;
    *)          echo "$1" ;;
  esac
}

drive_mount_mode_desc() {
  case "${1:-$DRIVE_MOUNT_MODE}" in
    auto)   echo "免验证优先 (本地含完整 drive 权限时静默 rclone mount，否则回退 colab drivemount)" ;;
    rclone) echo "强制静默 rclone mount (零弹窗挂载 /content/drive/MyDrive，需本地账号含 drive 权限)" ;;
    colab)  echo "官方 colab drivemount (dfs_ephemeral 浏览器授权挂载 DriveFS)" ;;
    *)      echo "$1" ;;
  esac
}

ram_policy_desc() {
  case "$1" in
    auto)       echo "智能常驻 (内存池充足时自动 --mmap-experts off 全载入 RAM)" ;;
    force_ram)  echo "强制全内存锁死 (启用全内存常驻环境变量与 --mmap-experts off)" ;;
    allow_disk) echo "允许文件映射交换 (--mmap-experts on，省系统内存)" ;;
    *)          echo "$1" ;;
  esac
}

tunnel_desc() {
  case "$1" in
    cf_quick) echo "Cloudflare 临时公网隧道 (*.trycloudflare.com, 免配置)" ;;
    cf_named) echo "Cloudflare 固定域名隧道 (${CF_PUBLIC_HOSTNAME:-已配 Token})" ;;
    ssh)      echo "Colab 官方 WebSocket SSH 端口转发 (http://${LOCAL_BIND}:${MAYA_PORT})" ;;
    *)        echo "$1" ;;
  esac
}

is_bg_running() {
  [[ -n "$EXEC_PID" ]] && kill -0 "$EXEC_PID" 2>/dev/null
}

read_telemetry_field() {
  local field="$1"
  if [[ ! -f "$REMOTE_LOG" ]]; then
    echo ""
    return
  fi
  local host_py=""
  host_py="$(resolve_host_python 2>/dev/null || command -v python3 2>/dev/null || true)"
  [[ -z "$host_py" ]] && return 0
  "$host_py" - "$REMOTE_LOG" "$field" <<'PY' 2>/dev/null || true
import json, sys, pathlib
log_path = pathlib.Path(sys.argv[1])
field = sys.argv[2]
latest = {}
for line in reversed(log_path.read_text(errors="replace").splitlines()):
    if line.startswith("[TELEMETRY] "):
        try:
            latest = json.loads(line[len("[TELEMETRY] "):])
            break
        except Exception:
            pass
val = latest.get(field, "")
print("" if val is None else val)
PY
}

resolve_current_endpoint() {
  if [[ "$TUNNEL_MODE" == "ssh" ]]; then
    local host_for_client="$LOCAL_BIND"
    if [[ "$host_for_client" == "0.0.0.0" ]]; then
      host_for_client="127.0.0.1"
    fi
    echo "http://${host_for_client}:${MAYA_PORT}"
    return
  fi
  if [[ "$TUNNEL_MODE" == "cf_named" && -n "$CF_PUBLIC_HOSTNAME" ]]; then
    local url="$CF_PUBLIC_HOSTNAME"
    [[ "$url" != http* ]] && url="https://${url}"
    echo "${url%/}"
    return
  fi
  read_telemetry_field "public_url"
}
