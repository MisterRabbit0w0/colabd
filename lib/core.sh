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

# Auth probe cache: missing_cli | unauth | insufficient_scope | timeout | ok | unknown
AUTH_STATE="unknown"
AUTH_DETAIL=""
AUTH_EMAIL=""
AUTH_NOTE=""
AUTH_MISSING_REQ_SCOPES=""
AUTH_MISSING_OPT_SCOPES=""

ADC_SCOPES="openid,https://www.googleapis.com/auth/cloud-platform,https://www.googleapis.com/auth/userinfo.email,https://www.googleapis.com/auth/colaboratory"
ADC_FULL_DRIVE_SCOPES="${ADC_SCOPES},https://www.googleapis.com/auth/drive"
FIELD_SEP=$'\037'

COLABD_CONFIG_KEYS=(
  SESSION_NAME
  ACTIVE_ACCOUNT
  COLAB_AUTH_MODE
  AUTO_ADOPT_EXTERNAL
  AUTO_GCP_AUTH
  GPU_TYPE
  HIGH_MEM
  ENGINE_TYPE
  MODEL_PRESET
  CUSTOM_HF_REPO
  CUSTOM_HF_FILE
  CUSTOM_ENGINE_FAMILY
  MAYA_CONTEXT
  MAYA_DRAFTING
  STRATA_KV_FORMAT
  STRATA_PARALLEL
  STRATA_BUILD_FALLBACK
  MAYA_ABLATION
  MAYA_ABLATE_DEFAULT
  STORAGE_MODE
  HF_DOWNLOAD_CONCURRENCY
  DRIVE_WRITE_MODE
  DRIVE_MOUNT_MODE
  DRIVE_QUOTA_PROJECT
  EXPERT_RAM_POLICY
  CUSTOM_MODELS_DIR
  DRIVE_CACHE_DIR
  TUNNEL_MODE
  CF_TUNNEL_TOKEN
  CF_PUBLIC_HOSTNAME
  HF_TOKEN
  MAYA_API_KEY
  MAYA_PORT
  LOCAL_BIND
  NO_VISION
  WEB_UI
)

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
      local key=""
      for key in "${COLABD_CONFIG_KEYS[@]}"; do
        printf '%s=%q\n' "$key" "${!key}"
      done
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
    STRATA_KV_FORMAT="${STRATA_KV_FORMAT:-auto}"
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

# Portable process-group timeout runner shared by auth probes and self-update git calls.
# Args: <timeout_sec> <split_stderr: 0|1> <timeout_to_stderr: 0|1> <timeout_msg> -- <cmd...>
run_with_timeout_py() {
  local timeout_sec="$1"
  local split_stderr="$2"
  local timeout_to_stderr="$3"
  local timeout_msg="$4"
  shift 4
  [[ "${1:-}" == "--" ]] && shift

  local host_py=""
  host_py="$(resolve_host_python 2>/dev/null || command -v python3 2>/dev/null || true)"
  if [[ -z "$host_py" ]]; then
    "$@"
    return $?
  fi

  "$host_py" - "$timeout_sec" "$split_stderr" "$timeout_to_stderr" "$timeout_msg" "$@" <<'PY'
import os
import signal
import subprocess
import sys

timeout_s = float(sys.argv[1])
split_stderr = sys.argv[2] == "1"
timeout_to_stderr = sys.argv[3] == "1"
timeout_msg = sys.argv[4]
cmd = sys.argv[5:]

try:
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE if split_stderr else subprocess.STDOUT,
        start_new_session=True,
    )
    out, err = proc.communicate(timeout=timeout_s)
    if out:
        sys.stdout.buffer.write(out)
        sys.stdout.buffer.flush()
    if split_stderr and err:
        sys.stderr.buffer.write(err)
        sys.stderr.buffer.flush()
    sys.exit(proc.returncode)
except subprocess.TimeoutExpired:
    for sig, wait_s in ((signal.SIGTERM, 1.0), (signal.SIGKILL, 0.0)):
        try:
            os.killpg(proc.pid, sig)
        except Exception:
            pass
        if wait_s:
            try:
                proc.wait(timeout=wait_s)
                break
            except Exception:
                pass
    target = sys.stderr if timeout_to_stderr else sys.stdout
    target.write(timeout_msg + "\n")
    target.flush()
    sys.exit(124)
except Exception as exc:
    target = sys.stderr if timeout_to_stderr else sys.stdout
    target.write(f"{exc}\n")
    target.flush()
    sys.exit(1)
PY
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

resolve_session_config_arg() {
  local acct="${1-}"
  local ensure_dir="${2:-0}"
  local sess_cfg=""
  if [[ -n "$acct" ]]; then
    sess_cfg="$(colab_session_config_path "$acct")"
    if [[ "$ensure_dir" == "1" ]]; then
      mkdir -p "$(dirname "$sess_cfg")"
      chmod 700 "$(dirname "$sess_cfg")" 2>/dev/null || true
    fi
  elif [[ "$COLAB_CLI_CONFIG_DIR" != "$HOME/.config/colab-cli" ]]; then
    sess_cfg="${COLAB_CLI_CONFIG_DIR}/sessions.json"
    if [[ "$ensure_dir" == "1" ]]; then
      mkdir -p "$(dirname "$sess_cfg")"
    fi
  fi
  printf '%s' "$sess_cfg"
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

  local colab_dir="" cand=""
  colab_dir="$(dirname "$colab_bin")"
  local shebang_py=""
  shebang_py="$(resolve_colab_python "$colab_bin" 2>/dev/null || true)"
  for cand in "${colab_dir}/python" "${colab_dir}/python3" "$shebang_py"; do
    if [[ -n "$cand" && -x "$cand" ]] && "$cand" -c "import colab_cli" >/dev/null 2>&1; then
      echo "$cand"
      return 0
    fi
  done
  return 1
}

_run_colab_vm_auth() {
  local auth_mode="$1"
  local acct="$2"
  shift 2

  local colab_bin="" vm_auth_py=""
  colab_bin="$(resolve_colab_bin 2>/dev/null || true)"
  if ! vm_auth_py="$(resolve_colab_vm_auth_python "$colab_bin" 2>/dev/null)"; then
    return 127
  fi

  local sess_cfg=""
  sess_cfg="$(resolve_session_config_arg "$acct" "0")"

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

  local env_args=(
    "COLAB_CLI_CONFIG_DIR=${COLAB_CLI_CONFIG_DIR}"
    "COLABD_DRIVE_QUOTA_PROJECT=${DRIVE_QUOTA_PROJECT:-${COLABD_DRIVE_QUOTA_PROJECT:-}}"
  )
  [[ -n "$adc_override" ]] && env_args+=("GOOGLE_APPLICATION_CREDENTIALS=${adc_override}")
  env "${env_args[@]}" "$vm_auth_py" "${COLABD_LIB_DIR}/colab_vm_auth.py" "${vm_args[@]}"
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
  sess_cfg="$(resolve_session_config_arg "$acct" "1")"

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
    if resolve_colab_vm_auth_python "$colab_bin" >/dev/null 2>&1; then
      shift
      _run_colab_vm_auth "$auth_mode" "$acct" auth "$@"
      return $?
    fi
  fi

  local cli_args=()
  [[ -n "$sess_cfg" ]] && cli_args+=(--config "$sess_cfg")
  cli_args+=(--auth "$auth_mode" "$@")
  if [[ -n "$adc_override" ]]; then
    GOOGLE_APPLICATION_CREDENTIALS="$adc_override" "$colab_bin" "${cli_args[@]}"
  else
    "$colab_bin" "${cli_args[@]}"
  fi
}

colab_cli() {
  colab_cli_for "$COLAB_AUTH_MODE" "$ACTIVE_ACCOUNT" "$@"
}

colab_vm_drive_auth_ready() {
  _run_colab_vm_auth "$COLAB_AUTH_MODE" "$ACTIVE_ACCOUNT" check -s "$1" >/dev/null 2>&1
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
  [[ -z "$host_py" ]] && return 127
  COLABD_ENGINE_TYPE="${ENGINE_TYPE:-auto}" \
    COLABD_CUSTOM_HF_REPO="${CUSTOM_HF_REPO:-}" \
    COLABD_CUSTOM_HF_FILE="${CUSTOM_HF_FILE:-}" \
    COLABD_CUSTOM_ENGINE_FAMILY="${CUSTOM_ENGINE_FAMILY:-}" \
    "$host_py" "${COLABD_LIB_DIR}/model_registry.py" "$@"
}

_model_field() {
  local preset="${1:-$MODEL_PRESET}"
  local field="$2"
  local fallback="${3:-}"
  local out=""
  out="$(model_registry field "$preset" "$field" 2>/dev/null || true)"
  echo "${out:-$fallback}"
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

model_title()                { _model_field "${1:-$MODEL_PRESET}" title "${1:-$MODEL_PRESET}"; }
model_desc()                 { _model_field "${1:-$MODEL_PRESET}" desc "${1:-$MODEL_PRESET}"; }
model_requires_hf_token()    { [[ "$(_model_field "${1:-$MODEL_PRESET}" requires_hf_token_flag 0)" == "1" ]]; }
model_hf_gated_url()         { _model_field "${1:-$MODEL_PRESET}" hf_gated_url ""; }
model_has_engram()           { [[ "$(_model_field "${1:-$MODEL_PRESET}" has_engram_flag 0)" == "1" ]]; }
model_recommended_gpu()      { _model_field "${1:-$MODEL_PRESET}" recommended_gpu G4; }
model_recommended_high_mem() { _model_field "${1:-$MODEL_PRESET}" high_mem_flag 1; }
model_recommended_context()  { _model_field "${1:-$MODEL_PRESET}" recommended_context 65536; }
model_recommended_storage()  { _model_field "${1:-$MODEL_PRESET}" recommended_storage auto; }

model_total_gb() {
  local out=""
  out="$(_model_field "${1:-$MODEL_PRESET}" disk_gb 120)"
  if [[ "$out" =~ ^[0-9]+$ ]]; then
    echo "$out"
  else
    echo 120
  fi
}

apply_recommended_hardware_for_preset() {
  local preset="${1:-$MODEL_PRESET}"
  local hw_row=""
  hw_row="$(model_registry fields "$preset" recommended_gpu high_mem_flag recommended_context recommended_storage 2>/dev/null || true)"
  if [[ -n "$hw_row" ]]; then
    local rg="" rh="" rc="" rs=""
    IFS="$FIELD_SEP" read -r rg rh rc rs <<< "$hw_row"
    GPU_TYPE="${rg:-G4}"
    HIGH_MEM="${rh:-1}"
    MAYA_CONTEXT="${rc:-65536}"
    STORAGE_MODE="${rs:-auto}"
  else
    GPU_TYPE="$(model_recommended_gpu "$preset")"
    HIGH_MEM="$(model_recommended_high_mem "$preset")"
    MAYA_CONTEXT="$(model_recommended_context "$preset")"
    STORAGE_MODE="$(model_recommended_storage "$preset")"
  fi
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

read_telemetry_fields() {
  [[ ! -f "$REMOTE_LOG" ]] && return 0
  local host_py=""
  host_py="$(resolve_host_python 2>/dev/null || command -v python3 2>/dev/null || true)"
  [[ -z "$host_py" ]] && return 0
  "$host_py" - "$REMOTE_LOG" "$@" <<'PY' 2>/dev/null || true
import json, pathlib, sys
log_path = pathlib.Path(sys.argv[1])
fields = sys.argv[2:]
latest = {}
for line in reversed(log_path.read_text(errors="replace").splitlines()):
    if line.startswith("[TELEMETRY] "):
        try:
            latest = json.loads(line[len("[TELEMETRY] "):])
            break
        except Exception:
            pass
vals = [
    ("" if latest.get(f) is None else str(latest.get(f, ""))).replace("\x1f", " ").replace("\n", " ")
    for f in fields
]
print("\x1f".join(vals))
PY
}

read_telemetry_field() {
  read_telemetry_fields "$1"
}

resolve_current_endpoint() {
  if [[ "$TUNNEL_MODE" == "ssh" ]]; then
    local host_for_client="$LOCAL_BIND"
    [[ "$host_for_client" == "0.0.0.0" ]] && host_for_client="127.0.0.1"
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
