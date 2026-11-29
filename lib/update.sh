#!/usr/bin/env bash
# ==============================================================================
# colabd - Self-update check & atomic upgrade engine (Git & Copy installations)
# Compatible with Bash 3.2+ (macOS and Linux)
# ==============================================================================

COLABD_REPO_URL="${COLABD_REPO_URL:-https://github.com/MisterRabbit0w0/colabd.git}"
COLABD_UPDATE_BRANCH="${COLABD_UPDATE_BRANCH:-}"
COLABD_UPDATE_TIMEOUT="${COLABD_UPDATE_TIMEOUT:-20}"

# Cached update status for current session:
#   unknown | up_to_date | update_available | ahead | diverged | error
UPDATE_STATE="unknown"
UPDATE_DETAIL=""
UPDATE_INSTALL_MODE=""
UPDATE_LOCAL_VERSION=""
UPDATE_LOCAL_COMMIT=""
UPDATE_LOCAL_SHORT=""
UPDATE_REMOTE_VERSION=""
UPDATE_REMOTE_COMMIT=""
UPDATE_REMOTE_SHORT=""
UPDATE_BRANCH=""
UPDATE_REMOTE_NAME=""
UPDATE_REPO_URL=""
UPDATE_BEHIND_COUNT="0"
UPDATE_AHEAD_COUNT="0"
UPDATE_CHANGELOG=""
UPDATE_DIRTY="0"
UPDATE_DETACHED="0"
UPDATE_CHECKED_AT=""
UPDATE_APPLIED=0
UPDATE_PENDING_RELOAD=0

_update_timeout_seconds() {
  local raw="${COLABD_UPDATE_TIMEOUT:-20}"
  if [[ "$raw" =~ ^[0-9]+$ && "$raw" -ge 1 ]]; then
    echo "$raw"
  else
    echo "20"
  fi
}

_update_run_with_timeout() {
  local timeout_sec="$1"
  shift
  if [[ ! "$timeout_sec" =~ ^[0-9]+$ || "$timeout_sec" -lt 1 ]]; then
    timeout_sec=20
  fi

  local host_py=""
  host_py="$(resolve_host_python 2>/dev/null || command -v python3 2>/dev/null || true)"
  if [[ -n "$host_py" ]]; then
    "$host_py" - "$timeout_sec" "$@" <<'PY'
import os
import signal
import subprocess
import sys

timeout_s = float(sys.argv[1])
cmd = sys.argv[2:]
env = os.environ.copy()
env["GIT_TERMINAL_PROMPT"] = "0"

try:
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        start_new_session=True,
    )
    out, err = proc.communicate(timeout=timeout_s)
    if out:
        sys.stdout.buffer.write(out)
        sys.stdout.buffer.flush()
    if err:
        sys.stderr.buffer.write(err)
        sys.stderr.buffer.flush()
    sys.exit(proc.returncode)
except subprocess.TimeoutExpired:
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except Exception:
        pass
    try:
        proc.wait(timeout=1.0)
    except Exception:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except Exception:
            pass
    sys.stderr.write(f"操作超时 ({int(timeout_s)}s，请检查网络或代理设置)\n")
    sys.exit(124)
except Exception as exc:
    sys.stderr.write(f"{exc}\n")
    sys.exit(1)
PY
    return $?
  fi

  GIT_TERMINAL_PROMPT=0 "$@"
}

_update_is_valid_branch_name() {
  local b="${1:-}"
  [[ -n "$b" ]] || return 1
  [[ "$b" != -* && "$b" != /* && "$b" != */ && "$b" != *".."* && "$b" != *.lock ]] || return 1
  [[ "$b" =~ ^[A-Za-z0-9._/-]+$ ]]
}

_update_is_valid_repo_url() {
  local u="${1:-}"
  [[ -n "$u" && "$u" != -* ]] || return 1
  case "$u" in
    *[[:space:]]*) return 1 ;;
  esac
  return 0
}

_update_parse_github_slug() {
  local url="${1:-}"
  local slug=""
  case "$url" in
    https://github.com/*|http://github.com/*)
      slug="${url#*://github.com/}"
      ;;
    git@github.com:*)
      slug="${url#git@github.com:}"
      ;;
    ssh://git@github.com/*)
      slug="${url#ssh://git@github.com/}"
      ;;
    *)
      return 1
      ;;
  esac
  slug="${slug%/}"
  slug="${slug%.git}"
  if [[ "$slug" =~ ^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$ ]]; then
    echo "$slug"
    return 0
  fi
  return 1
}

_update_extract_version_from_text() {
  awk '
    /^COLABD_VERSION=/ {
      val = $0
      sub(/^COLABD_VERSION=/, "", val)
      sub(/[[:space:]]*#.*$/, "", val)
      gsub(/^[[:space:]"'"'"']+|[[:space:]"'"'"']+$/, "", val)
      if (length(val) > 0) {
        print val
        exit
      }
    }
  '
}

_update_read_install_meta() {
  local target_key="$1"
  local meta_file="${COLABD_ROOT}/.colabd-install-meta"
  [[ -f "$meta_file" ]] || return 1

  local k="" v=""
  while IFS='=' read -r k v; do
    [[ -z "$k" || "$k" == \#* ]] && continue
    if [[ "$k" == "$target_key" ]]; then
      printf '%s\n' "$v"
      return 0
    fi
  done < "$meta_file"
  return 1
}

_update_write_install_meta() {
  local src_type="$1"
  local commit_sha="$2"
  local branch_name="$3"
  local repo_url="$4"
  local meta_file="${COLABD_ROOT}/.colabd-install-meta"
  local tmp_meta="${meta_file}.tmp.$$"
  local now_utc=""
  now_utc="$(date -u +%Y-%m-%dT%H:%M:%SZ 2>/dev/null || true)"
  {
    echo "# colabd installation metadata (auto-managed)"
    printf 'INSTALL_SOURCE_TYPE=%s\n' "$src_type"
    printf 'INSTALL_COMMIT=%s\n' "$commit_sha"
    printf 'INSTALL_BRANCH=%s\n' "$branch_name"
    printf 'INSTALL_REPO_URL=%s\n' "$repo_url"
    printf 'INSTALL_UPDATED_AT=%s\n' "$now_utc"
  } > "$tmp_meta"
  mv "$tmp_meta" "$meta_file"
}

_update_is_shallow_git_repo() {
  local git_dir=""
  git_dir="$(git -C "$COLABD_ROOT" rev-parse --git-dir 2>/dev/null || true)"
  [[ -n "$git_dir" ]] || return 1
  if [[ "$git_dir" != /* ]]; then
    git_dir="${COLABD_ROOT}/${git_dir}"
  fi
  [[ -f "${git_dir}/shallow" ]]
}

_update_first_error_line() {
  local raw="${1:-}"
  local line=""
  line="$(printf '%s\n' "$raw" | awk 'NF {line=$0} END {print line}')"
  if [[ "${#line}" -gt 120 ]]; then
    line="${line:0:120}"
  fi
  printf '%s' "$line"
}

detect_colabd_install_info() {
  local branch_override="${1:-}"
  local repo_override="${2:-}"

  UPDATE_LOCAL_VERSION="$COLABD_VERSION"
  if [[ -f "${COLABD_ROOT}/lib/core.sh" ]]; then
    local disk_ver=""
    disk_ver="$(_update_extract_version_from_text < "${COLABD_ROOT}/lib/core.sh" || true)"
    [[ -n "$disk_ver" ]] && UPDATE_LOCAL_VERSION="$disk_ver"
  fi
  UPDATE_LOCAL_COMMIT=""
  UPDATE_LOCAL_SHORT=""
  UPDATE_REMOTE_NAME=""
  UPDATE_DIRTY="0"
  UPDATE_DETACHED="0"

  if [[ -e "${COLABD_ROOT}/.git" ]] && command -v git >/dev/null 2>&1 && git -C "$COLABD_ROOT" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
    UPDATE_INSTALL_MODE="git"
    UPDATE_LOCAL_COMMIT="$(git -C "$COLABD_ROOT" rev-parse HEAD 2>/dev/null || true)"
    UPDATE_LOCAL_SHORT="$(git -C "$COLABD_ROOT" rev-parse --short HEAD 2>/dev/null || true)"

    local cur_branch=""
    cur_branch="$(git -C "$COLABD_ROOT" symbolic-ref --short -q HEAD 2>/dev/null || true)"
    if [[ -z "$cur_branch" ]]; then
      UPDATE_DETACHED="1"
    fi

    local dirty_out=""
    dirty_out="$(git -C "$COLABD_ROOT" status --porcelain --untracked-files=no 2>/dev/null || true)"
    if [[ -n "$dirty_out" ]]; then
      UPDATE_DIRTY="1"
    fi

    if [[ -n "$branch_override" ]]; then
      UPDATE_BRANCH="$branch_override"
    elif [[ -n "${COLABD_UPDATE_BRANCH:-}" ]]; then
      UPDATE_BRANCH="$COLABD_UPDATE_BRANCH"
    elif [[ -n "$cur_branch" ]]; then
      UPDATE_BRANCH="$cur_branch"
    else
      UPDATE_BRANCH="main"
    fi

    if [[ -n "$repo_override" ]]; then
      UPDATE_REMOTE_NAME=""
      UPDATE_REPO_URL="$repo_override"
    elif [[ -n "${COLABD_UPDATE_REPO_URL:-}" ]]; then
      UPDATE_REMOTE_NAME=""
      UPDATE_REPO_URL="$COLABD_UPDATE_REPO_URL"
    else
      local rname=""
      rname="$(git -C "$COLABD_ROOT" config "branch.${UPDATE_BRANCH}.remote" 2>/dev/null || true)"
      if [[ -z "$rname" ]] && git -C "$COLABD_ROOT" remote get-url origin >/dev/null 2>&1; then
        rname="origin"
      fi
      if [[ -z "$rname" ]]; then
        rname="$(git -C "$COLABD_ROOT" remote 2>/dev/null | head -n 1 || true)"
      fi
      if [[ -n "$rname" ]]; then
        UPDATE_REMOTE_NAME="$rname"
        UPDATE_REPO_URL="$(git -C "$COLABD_ROOT" remote get-url "$rname" 2>/dev/null || echo "$COLABD_REPO_URL")"
      else
        UPDATE_REMOTE_NAME=""
        UPDATE_REPO_URL="$COLABD_REPO_URL"
      fi
    fi
  else
    UPDATE_INSTALL_MODE="copy"
    local meta_commit="" meta_branch="" meta_repo=""
    meta_commit="$(_update_read_install_meta "INSTALL_COMMIT" 2>/dev/null || true)"
    meta_branch="$(_update_read_install_meta "INSTALL_BRANCH" 2>/dev/null || true)"
    meta_repo="$(_update_read_install_meta "INSTALL_REPO_URL" 2>/dev/null || true)"

    UPDATE_LOCAL_COMMIT="$meta_commit"
    if [[ -n "$meta_commit" ]]; then
      UPDATE_LOCAL_SHORT="${meta_commit:0:7}"
    fi
    if [[ -n "$branch_override" ]]; then
      UPDATE_BRANCH="$branch_override"
    elif [[ -n "${COLABD_UPDATE_BRANCH:-}" ]]; then
      UPDATE_BRANCH="$COLABD_UPDATE_BRANCH"
    elif [[ -n "$meta_branch" ]]; then
      UPDATE_BRANCH="$meta_branch"
    else
      UPDATE_BRANCH="main"
    fi

    if [[ -n "$repo_override" ]]; then
      UPDATE_REPO_URL="$repo_override"
    elif [[ -n "${COLABD_UPDATE_REPO_URL:-}" ]]; then
      UPDATE_REPO_URL="$COLABD_UPDATE_REPO_URL"
    elif [[ -n "$meta_repo" ]]; then
      UPDATE_REPO_URL="$meta_repo"
    else
      UPDATE_REPO_URL="$COLABD_REPO_URL"
    fi
  fi
}

_update_peek_github_version() {
  local repo_url="$1"
  local branch="$2"
  command -v curl >/dev/null 2>&1 || return 1
  local slug=""
  slug="$(_update_parse_github_slug "$repo_url" 2>/dev/null || true)"
  [[ -n "$slug" ]] || return 1
  local raw_url="https://raw.githubusercontent.com/${slug}/${branch}/lib/core.sh"
  local body=""
  body="$(curl -fsSL --connect-timeout 5 --max-time 8 "$raw_url" 2>/dev/null || true)"
  [[ -n "$body" ]] || return 1
  printf '%s\n' "$body" | _update_extract_version_from_text
}

check_colabd_update() {
  local branch_override="${1:-}"
  local repo_override="${2:-}"

  detect_colabd_install_info "$branch_override" "$repo_override"

  UPDATE_STATE="unknown"
  UPDATE_DETAIL=""
  UPDATE_REMOTE_VERSION=""
  UPDATE_REMOTE_COMMIT=""
  UPDATE_REMOTE_SHORT=""
  UPDATE_BEHIND_COUNT="0"
  UPDATE_AHEAD_COUNT="0"
  UPDATE_CHANGELOG=""
  UPDATE_CHECKED_AT="$(date '+%H:%M:%S' 2>/dev/null || true)"

  if ! _update_is_valid_branch_name "$UPDATE_BRANCH"; then
    UPDATE_STATE="error"
    UPDATE_DETAIL="无效分支名 '${UPDATE_BRANCH}'"
    return 1
  fi
  if ! _update_is_valid_repo_url "$UPDATE_REPO_URL"; then
    UPDATE_STATE="error"
    UPDATE_DETAIL="无效仓库地址 '${UPDATE_REPO_URL}'"
    return 1
  fi

  local timeout_s=""
  timeout_s="$(_update_timeout_seconds)"

  if [[ "$UPDATE_INSTALL_MODE" == "git" ]]; then
    local fetch_target="${UPDATE_REMOTE_NAME:-$UPDATE_REPO_URL}"
    local ls_out="" ls_rc=0
    ls_out="$(_update_run_with_timeout "$timeout_s" git -C "$COLABD_ROOT" ls-remote "$fetch_target" "refs/heads/${UPDATE_BRANCH}" 2>&1)" || ls_rc=$?
    if [[ "$ls_rc" -ne 0 ]]; then
      UPDATE_STATE="error"
      UPDATE_DETAIL="$(_update_first_error_line "$ls_out")"
      [[ -z "$UPDATE_DETAIL" ]] && UPDATE_DETAIL="无法连接远端仓库 (${fetch_target})"
      return 1
    fi

    local remote_sha=""
    remote_sha="$(printf '%s\n' "$ls_out" | awk 'NR==1 {print $1}')"
    if [[ -z "$remote_sha" ]]; then
      UPDATE_STATE="error"
      UPDATE_DETAIL="远端仓库不存在分支 '${UPDATE_BRANCH}'"
      return 1
    fi

    UPDATE_REMOTE_COMMIT="$remote_sha"
    UPDATE_REMOTE_SHORT="${remote_sha:0:7}"

    if [[ -n "$UPDATE_LOCAL_COMMIT" && "$remote_sha" == "$UPDATE_LOCAL_COMMIT" && "$UPDATE_DETACHED" == "0" ]]; then
      UPDATE_REMOTE_VERSION="$UPDATE_LOCAL_VERSION"
      UPDATE_STATE="up_to_date"
      UPDATE_DETAIL="已是最新 (${UPDATE_BRANCH} @ ${UPDATE_LOCAL_SHORT})"
      return 0
    fi

    local fetch_out="" fetch_rc=0
    if _update_is_shallow_git_repo; then
      fetch_out="$(_update_run_with_timeout "$timeout_s" git -C "$COLABD_ROOT" fetch --quiet --unshallow "$fetch_target" "refs/heads/${UPDATE_BRANCH}" 2>&1)" || fetch_rc=$?
      if [[ "$fetch_rc" -ne 0 ]]; then
        fetch_rc=0
        fetch_out="$(_update_run_with_timeout "$timeout_s" git -C "$COLABD_ROOT" fetch --quiet "$fetch_target" "refs/heads/${UPDATE_BRANCH}" 2>&1)" || fetch_rc=$?
      fi
    else
      fetch_out="$(_update_run_with_timeout "$timeout_s" git -C "$COLABD_ROOT" fetch --quiet "$fetch_target" "refs/heads/${UPDATE_BRANCH}" 2>&1)" || fetch_rc=$?
    fi

    if [[ "$fetch_rc" -ne 0 ]]; then
      UPDATE_STATE="error"
      UPDATE_DETAIL="$(_update_first_error_line "$fetch_out")"
      [[ -z "$UPDATE_DETAIL" ]] && UPDATE_DETAIL="拉取远端元数据失败 (git fetch)"
      return 1
    fi

    local fetched_sha=""
    fetched_sha="$(git -C "$COLABD_ROOT" rev-parse FETCH_HEAD 2>/dev/null || true)"
    if [[ -n "$fetched_sha" ]]; then
      UPDATE_REMOTE_COMMIT="$fetched_sha"
      UPDATE_REMOTE_SHORT="$(git -C "$COLABD_ROOT" rev-parse --short FETCH_HEAD 2>/dev/null || echo "${fetched_sha:0:7}")"
    fi
    UPDATE_REMOTE_VERSION="$(git -C "$COLABD_ROOT" show FETCH_HEAD:lib/core.sh 2>/dev/null | _update_extract_version_from_text || true)"

    if git -C "$COLABD_ROOT" merge-base HEAD FETCH_HEAD >/dev/null 2>&1; then
      local counts=""
      counts="$(git -C "$COLABD_ROOT" rev-list --left-right --count HEAD...FETCH_HEAD 2>/dev/null || echo "0 0")"
      read -r UPDATE_AHEAD_COUNT UPDATE_BEHIND_COUNT <<< "$counts"
      UPDATE_AHEAD_COUNT="${UPDATE_AHEAD_COUNT:-0}"
      UPDATE_BEHIND_COUNT="${UPDATE_BEHIND_COUNT:-0}"

      if [[ "$UPDATE_BEHIND_COUNT" -eq 0 && "$UPDATE_AHEAD_COUNT" -eq 0 ]]; then
        UPDATE_STATE="up_to_date"
        UPDATE_DETAIL="已是最新 (${UPDATE_BRANCH} @ ${UPDATE_LOCAL_SHORT})"
      elif [[ "$UPDATE_BEHIND_COUNT" -gt 0 && "$UPDATE_AHEAD_COUNT" -eq 0 ]]; then
        UPDATE_STATE="update_available"
        UPDATE_CHANGELOG="$(git -C "$COLABD_ROOT" log --oneline -n 10 HEAD..FETCH_HEAD 2>/dev/null || true)"
        UPDATE_DETAIL="远端领先 ${UPDATE_BEHIND_COUNT} 个提交 (${UPDATE_LOCAL_SHORT} -> ${UPDATE_REMOTE_SHORT})"
      elif [[ "$UPDATE_BEHIND_COUNT" -eq 0 && "$UPDATE_AHEAD_COUNT" -gt 0 ]]; then
        UPDATE_STATE="ahead"
        UPDATE_DETAIL="本地分支领先远端 ${UPDATE_AHEAD_COUNT} 个提交 (${UPDATE_LOCAL_SHORT})"
      else
        UPDATE_STATE="diverged"
        UPDATE_CHANGELOG="$(git -C "$COLABD_ROOT" log --oneline -n 10 HEAD..FETCH_HEAD 2>/dev/null || true)"
        UPDATE_DETAIL="本地与远端已分叉 (本地领先 ${UPDATE_AHEAD_COUNT}，远端领先 ${UPDATE_BEHIND_COUNT})"
      fi
    else
      UPDATE_STATE="diverged"
      UPDATE_DETAIL="本地提交与远端无共同历史，无法自动快进"
    fi
    return 0
  fi

  # Non-git copy installation check
  if command -v git >/dev/null 2>&1; then
    local ls_out="" ls_rc=0
    ls_out="$(_update_run_with_timeout "$timeout_s" git ls-remote "$UPDATE_REPO_URL" "refs/heads/${UPDATE_BRANCH}" 2>&1)" || ls_rc=$?
    if [[ "$ls_rc" -ne 0 ]]; then
      UPDATE_STATE="error"
      UPDATE_DETAIL="$(_update_first_error_line "$ls_out")"
      [[ -z "$UPDATE_DETAIL" ]] && UPDATE_DETAIL="无法连接远端仓库 (${UPDATE_REPO_URL})"
      return 1
    fi
    local remote_sha=""
    remote_sha="$(printf '%s\n' "$ls_out" | awk 'NR==1 {print $1}')"
    if [[ -z "$remote_sha" ]]; then
      UPDATE_STATE="error"
      UPDATE_DETAIL="远端仓库不存在分支 '${UPDATE_BRANCH}'"
      return 1
    fi
    UPDATE_REMOTE_COMMIT="$remote_sha"
    UPDATE_REMOTE_SHORT="${remote_sha:0:7}"
    UPDATE_REMOTE_VERSION="$(_update_peek_github_version "$UPDATE_REPO_URL" "$UPDATE_BRANCH" 2>/dev/null || true)"
  elif command -v curl >/dev/null 2>&1; then
    local slug=""
    if ! slug="$(_update_parse_github_slug "$UPDATE_REPO_URL")"; then
      UPDATE_STATE="error"
      UPDATE_DETAIL="本机缺少 git，且仓库地址不是标准 GitHub URL"
      return 1
    fi
    local api_url="https://api.github.com/repos/${slug}/commits/${UPDATE_BRANCH}"
    local api_out="" api_rc=0
    api_out="$(curl -fsSL --connect-timeout 10 --max-time "$timeout_s" -H "Accept: application/vnd.github+json" "$api_url" 2>&1)" || api_rc=$?
    if [[ "$api_rc" -ne 0 || -z "$api_out" ]]; then
      UPDATE_STATE="error"
      UPDATE_DETAIL="$(_update_first_error_line "$api_out")"
      [[ -z "$UPDATE_DETAIL" ]] && UPDATE_DETAIL="请求 GitHub API 失败"
      return 1
    fi
    local host_py=""
    host_py="$(resolve_host_python 2>/dev/null || command -v python3 2>/dev/null || true)"
    if [[ -z "$host_py" ]]; then
      UPDATE_STATE="error"
      UPDATE_DETAIL="本机缺少 git 与 python3，无法解析远端版本信息"
      return 1
    fi
    local parsed_info=""
    parsed_info="$("$host_py" - "$api_out" <<'PY' 2>/dev/null || true
import json, sys
data = json.loads(sys.argv[1])
sha = (data.get("sha") or "").strip()
msg = ((data.get("commit") or {}).get("message") or "").splitlines()
first_msg = msg[0].strip() if msg else ""
if sha:
    print(f"{sha}\t{first_msg}")
PY
)"
    local api_sha="" api_msg=""
    IFS=$'\t' read -r api_sha api_msg <<< "$parsed_info"
    if [[ -z "$api_sha" ]]; then
      UPDATE_STATE="error"
      UPDATE_DETAIL="无法从 GitHub API 解析最新提交哈希"
      return 1
    fi
    UPDATE_REMOTE_COMMIT="$api_sha"
    UPDATE_REMOTE_SHORT="${api_sha:0:7}"
    if [[ -n "$api_msg" ]]; then
      UPDATE_CHANGELOG="${UPDATE_REMOTE_SHORT} ${api_msg}"
    fi
    UPDATE_REMOTE_VERSION="$(_update_peek_github_version "$UPDATE_REPO_URL" "$UPDATE_BRANCH" 2>/dev/null || true)"
  else
    UPDATE_STATE="error"
    UPDATE_DETAIL="本机缺少 git 与 curl，无法检测远端更新"
    return 1
  fi

  if [[ -n "$UPDATE_LOCAL_COMMIT" && "$UPDATE_LOCAL_COMMIT" == "$UPDATE_REMOTE_COMMIT" ]]; then
    UPDATE_REMOTE_VERSION="${UPDATE_REMOTE_VERSION:-$UPDATE_LOCAL_VERSION}"
    UPDATE_STATE="up_to_date"
    UPDATE_DETAIL="已是最新 (${UPDATE_BRANCH} @ ${UPDATE_LOCAL_SHORT})"
  else
    UPDATE_STATE="update_available"
    if [[ -n "$UPDATE_LOCAL_SHORT" ]]; then
      UPDATE_DETAIL="发现新版本 (${UPDATE_LOCAL_SHORT} -> ${UPDATE_REMOTE_SHORT})"
    else
      UPDATE_DETAIL="检测到远端最新提交 ${UPDATE_REMOTE_SHORT} (当前副本无提交记录)"
    fi
  fi
  return 0
}

format_update_badge() {
  case "$UPDATE_STATE" in
    up_to_date)
      echo "${C_GREEN}● 已是最新${C_RESET} (${UPDATE_DETAIL})"
      ;;
    update_available)
      local ver_hint=""
      if [[ -n "$UPDATE_REMOTE_VERSION" && "$UPDATE_REMOTE_VERSION" != "$UPDATE_LOCAL_VERSION" ]]; then
        ver_hint="v${UPDATE_LOCAL_VERSION} -> v${UPDATE_REMOTE_VERSION} | "
      fi
      echo "${C_YELLOW}↑ 发现可用更新${C_RESET} (${ver_hint}${UPDATE_DETAIL})"
      ;;
    ahead)
      echo "${C_CYAN}● 本地领先远端${C_RESET} (${UPDATE_DETAIL})"
      ;;
    diverged)
      echo "${C_RED}⚠ 分支已分叉${C_RESET} (${UPDATE_DETAIL})"
      ;;
    error)
      echo "${C_RED}✗ 检测失败${C_RESET} (${UPDATE_DETAIL})"
      ;;
    *)
      echo "${C_DIM}○ 尚未检测${C_RESET}"
      ;;
  esac
}

_update_validate_tree() {
  local root_dir="$1"
  local req=""
  for req in bin/colabd lib/core.sh lib/env.sh lib/auth.sh lib/lifecycle.sh lib/ui.sh scripts/install.sh; do
    if [[ ! -f "${root_dir}/${req}" ]]; then
      echo "${C_RED}[校验失败] 更新包缺少必要文件: ${req}${C_RESET}" >&2
      return 1
    fi
  done
  # Check each shell script individually because `bash -n a b` only checks `a`!
  local sh_file=""
  for sh_file in "${root_dir}/bin/colabd" "${root_dir}"/lib/*.sh "${root_dir}"/scripts/*.sh; do
    [[ -f "$sh_file" ]] || continue
    if ! bash -n "$sh_file" 2>&1; then
      echo "${C_RED}[校验失败] 更新包存在 Shell 语法错误 (${sh_file})，已拒绝应用。${C_RESET}" >&2
      return 1
    fi
  done
  local host_py=""
  host_py="$(resolve_host_python 2>/dev/null || command -v python3 2>/dev/null || true)"
  if [[ -n "$host_py" ]]; then
    if ! "$host_py" - "${root_dir}/lib" <<'PY' 2>&1
import ast, pathlib, sys
lib_dir = pathlib.Path(sys.argv[1])
for py_file in sorted(lib_dir.glob("*.py")):
    ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
PY
    then
      echo "${C_RED}[校验失败] 更新包存在 Python 语法错误，已拒绝应用。${C_RESET}" >&2
      return 1
    fi
  fi
  return 0
}

_update_stage_copy_download() {
  local stage_dir="$1"
  local repo_url="$2"
  local branch="$3"
  local timeout_s=""
  timeout_s="$(_update_timeout_seconds)"
  local dl_timeout=$((timeout_s * 3))

  rm -rf "$stage_dir"
  if command -v git >/dev/null 2>&1; then
    local clone_out="" clone_rc=0
    clone_out="$(_update_run_with_timeout "$dl_timeout" git clone --quiet --depth 1 --branch "$branch" "$repo_url" "$stage_dir" 2>&1)" || clone_rc=$?
    if [[ "$clone_rc" -eq 0 ]]; then
      return 0
    fi
    echo "${C_RED}[下载失败] git clone 失败: $(_update_first_error_line "$clone_out")${C_RESET}" >&2
    return 1
  fi

  if command -v curl >/dev/null 2>&1 && command -v tar >/dev/null 2>&1; then
    local slug=""
    if ! slug="$(_update_parse_github_slug "$repo_url")"; then
      echo "${C_RED}[下载失败] 本机缺少 git，且仓库地址不支持 tarball 回退下载。${C_RESET}" >&2
      return 1
    fi
    local tarball="${STATE_DIR}/update_tarball.$$.tar.gz"
    local tar_url="https://github.com/${slug}/archive/refs/heads/${branch}.tar.gz"
    mkdir -p "$stage_dir"
    if ! curl -fsSL --connect-timeout 10 --max-time "$dl_timeout" "$tar_url" -o "$tarball"; then
      rm -f "$tarball"
      echo "${C_RED}[下载失败] 无法下载源码归档: ${tar_url}${C_RESET}" >&2
      return 1
    fi
    if ! tar -xzf "$tarball" --strip-components=1 -C "$stage_dir"; then
      rm -f "$tarball"
      echo "${C_RED}[解压失败] 源码归档解压失败。${C_RESET}" >&2
      return 1
    fi
    rm -f "$tarball"
    return 0
  fi

  echo "${C_RED}[下载失败] 本机缺少 git（或 curl + tar），无法拉取更新。${C_RESET}" >&2
  return 1
}

perform_colabd_update() {
  local auto_yes="${1:-0}"
  local branch_override="${2:-}"
  local repo_override="${3:-}"

  UPDATE_APPLIED=0

  if [[ -z "${COLABD_ROOT:-}" || "$COLABD_ROOT" == "/" || ! -f "${COLABD_ROOT}/bin/colabd" ]]; then
    echo "${C_RED}[错误] 无效的 colabd 安装根目录: '${COLABD_ROOT:-}'${C_RESET}" >&2
    return 1
  fi

  if [[ ! -w "$COLABD_ROOT" ]]; then
    echo "${C_RED}[错误] 对安装目录 ${COLABD_ROOT} 没有写入权限，无法自动更新。${C_RESET}" >&2
    return 1
  fi

  echo "${C_CYAN}[检查更新] 正在连接远端仓库检查最新版本...${C_RESET}"
  if ! check_colabd_update "$branch_override" "$repo_override"; then
    echo "${C_RED}[失败] 检查更新失败: ${UPDATE_DETAIL}${C_RESET}" >&2
    return 1
  fi

  if [[ "$UPDATE_STATE" == "up_to_date" ]]; then
    echo "${C_GREEN}[已是最新] colabd v${UPDATE_LOCAL_VERSION} (${UPDATE_BRANCH} @ ${UPDATE_LOCAL_SHORT:-unknown}) 无需更新。${C_RESET}"
    return 0
  fi

  if [[ "$UPDATE_STATE" == "ahead" ]]; then
    echo "${C_CYAN}[无需拉取] ${UPDATE_DETAIL}。${C_RESET}"
    return 0
  fi

  if [[ "$UPDATE_STATE" == "diverged" ]]; then
    echo "${C_RED}[已中止] ${UPDATE_DETAIL}。${C_RESET}" >&2
    echo "${C_YELLOW}为避免丢失本地修改或提交，已拒绝自动覆盖；请在 ${COLABD_ROOT} 中手动执行 git pull --rebase。${C_RESET}" >&2
    return 1
  fi

  if [[ "$UPDATE_INSTALL_MODE" == "git" ]]; then
    local git_dir=""
    git_dir="$(git -C "$COLABD_ROOT" rev-parse --git-dir 2>/dev/null || true)"
    if [[ -n "$git_dir" ]]; then
      [[ "$git_dir" != /* ]] && git_dir="${COLABD_ROOT}/${git_dir}"
      if [[ ! -w "$git_dir" ]]; then
        echo "${C_RED}[错误] 对 Git 元数据目录 ${git_dir} 没有写入权限，无法自动更新。${C_RESET}" >&2
        return 1
      fi
    fi
    if [[ "$UPDATE_DETACHED" == "1" ]]; then
      echo "${C_RED}[已中止] 当前 Git 仓库处于分离头指针 (detached HEAD) 状态，已拒绝自动合并。${C_RESET}" >&2
      echo "${C_YELLOW}请先在 ${COLABD_ROOT} 执行: git checkout ${UPDATE_BRANCH}${C_RESET}" >&2
      return 1
    fi
    if [[ "$UPDATE_DIRTY" == "1" ]]; then
      echo "${C_RED}[已中止] 检测到安装目录 ${COLABD_ROOT} 存在未提交的本地修改，已拒绝自动更新以防覆盖。${C_RESET}" >&2
      git -C "$COLABD_ROOT" status --short --untracked-files=no 2>/dev/null | sed 's/^/  /' >&2 || true
      echo "${C_YELLOW}请先提交或执行 'git -C ${COLABD_ROOT} stash' 后再重试更新。${C_RESET}" >&2
      return 1
    fi
  fi

  local mode_text="本地副本 (${COLABD_ROOT})"
  if [[ "$UPDATE_INSTALL_MODE" == "git" ]]; then
    mode_text="Git 仓库 (${COLABD_ROOT})"
  fi

  echo ""
  echo "${C_BOLD}[待应用更新摘要]${C_RESET}"
  echo "  安装方式 : ${mode_text}"
  echo "  目标分支 : ${UPDATE_BRANCH} (${UPDATE_REPO_URL})"
  echo "  当前版本 : v${UPDATE_LOCAL_VERSION}$( [[ -n "$UPDATE_LOCAL_SHORT" ]] && echo " @ ${UPDATE_LOCAL_SHORT}" )"
  echo "  目标版本 : $( [[ -n "$UPDATE_REMOTE_VERSION" ]] && echo "v${UPDATE_REMOTE_VERSION} @ " )${UPDATE_REMOTE_SHORT}"
  if [[ -n "$UPDATE_CHANGELOG" ]]; then
    echo "  更新提交 :"
    printf '%s\n' "$UPDATE_CHANGELOG" | sed 's/^/    • /'
  fi

  if [[ "$auto_yes" != "1" ]]; then
    echo ""
    read -r -p "确认更新 colabd 到最新提交 ${UPDATE_REMOTE_SHORT} (保留本地配置、多账号与独立环境)? [Y/n]: " up_yn
    if [[ "${up_yn:-Y}" =~ ^[Nn]$ ]]; then
      echo "${C_DIM}[已取消] 未执行更新。${C_RESET}"
      return 0
    fi
  fi

  local old_ver="$UPDATE_LOCAL_VERSION"
  local old_short="$UPDATE_LOCAL_SHORT"

  if [[ "$UPDATE_INSTALL_MODE" == "git" ]]; then
    local prev_commit="$UPDATE_LOCAL_COMMIT"
    echo "${C_CYAN}[更新中] 正在快进合并至 ${UPDATE_REMOTE_SHORT} (git merge --ff-only FETCH_HEAD)...${C_RESET}"
    local merge_out="" merge_rc=0
    merge_out="$(git -C "$COLABD_ROOT" merge --ff-only FETCH_HEAD 2>&1)" || merge_rc=$?
    if [[ "$merge_rc" -ne 0 ]]; then
      echo "${C_RED}[失败] Git 快进更新失败: $(_update_first_error_line "$merge_out")${C_RESET}" >&2
      return 1
    fi

    if ! _update_validate_tree "$COLABD_ROOT"; then
      echo "${C_YELLOW}[回滚] 更新后校验失败，正在自动回滚至更新前提交 ${prev_commit:0:7}...${C_RESET}" >&2
      git -C "$COLABD_ROOT" reset --hard "$prev_commit" >/dev/null 2>&1 || true
      return 1
    fi

    chmod +x "${COLABD_ROOT}/bin/colabd" "${COLABD_ROOT}/scripts/install.sh" "${COLABD_ROOT}/scripts/uninstall.sh" 2>/dev/null || true
    find "${COLABD_ROOT}/lib" -type d -name '__pycache__' -exec rm -rf {} + 2>/dev/null || true
    find "${COLABD_ROOT}/lib" -type f -name '*.pyc' -exec rm -f {} + 2>/dev/null || true
  else
    local fetch_dir="${STATE_DIR}/update_fetch.$$"
    echo "${C_CYAN}[下载中] 正在拉取 ${UPDATE_REPO_URL} (${UPDATE_BRANCH}) 最新版本...${C_RESET}"
    if ! _update_stage_copy_download "$fetch_dir" "$UPDATE_REPO_URL" "$UPDATE_BRANCH"; then
      rm -rf "$fetch_dir"
      return 1
    fi

    if ! _update_validate_tree "$fetch_dir"; then
      rm -rf "$fetch_dir"
      return 1
    fi

    local staged_commit=""
    if [[ -e "${fetch_dir}/.git" ]] && command -v git >/dev/null 2>&1; then
      staged_commit="$(git -C "$fetch_dir" rev-parse HEAD 2>/dev/null || true)"
    fi
    staged_commit="${staged_commit:-$UPDATE_REMOTE_COMMIT}"

    local tmp_new="${COLABD_ROOT}/.update_new.$$"
    local tmp_old="${COLABD_ROOT}/.update_old.$$"
    rm -rf "$tmp_new" "$tmp_old"
    mkdir -p "$tmp_new" "$tmp_old"

    if ! cp -R "${fetch_dir}/bin" "${fetch_dir}/lib" "${fetch_dir}/scripts" "$tmp_new/"; then
      rm -rf "$fetch_dir" "$tmp_new" "$tmp_old"
      echo "${C_RED}[失败] 准备更新临时目录失败。${C_RESET}" >&2
      return 1
    fi
    find "${tmp_new}/lib" -type d -name '__pycache__' -exec rm -rf {} + 2>/dev/null || true
    find "${tmp_new}/lib" -type f -name '*.pyc' -exec rm -f {} + 2>/dev/null || true
    chmod +x "${tmp_new}/bin/colabd" "${tmp_new}/scripts/install.sh" "${tmp_new}/scripts/uninstall.sh" 2>/dev/null || true

    echo "${C_CYAN}[替换中] 正在原子更新 ${COLABD_ROOT} (自动保留配置与隔离运行环境)...${C_RESET}"
    local swap_ok=1
    local d=""
    for d in bin lib scripts; do
      if [[ -d "${COLABD_ROOT}/${d}" ]]; then
        if ! mv "${COLABD_ROOT}/${d}" "${tmp_old}/${d}"; then
          swap_ok=0
          break
        fi
      fi
      if ! mv "${tmp_new}/${d}" "${COLABD_ROOT}/${d}"; then
        swap_ok=0
        break
      fi
    done

    if [[ "$swap_ok" -ne 1 ]]; then
      echo "${C_YELLOW}[回滚] 更新替换过程发生异常，正在自动恢复原版本...${C_RESET}" >&2
      for d in bin lib scripts; do
        if [[ -d "${tmp_old}/${d}" ]]; then
          rm -rf "${COLABD_ROOT:?}/${d}" 2>/dev/null || true
          mv "${tmp_old}/${d}" "${COLABD_ROOT}/${d}" 2>/dev/null || true
        fi
      done
      rm -rf "$fetch_dir" "$tmp_new" "$tmp_old"
      return 1
    fi

    _update_write_install_meta "local_copy" "$staged_commit" "$UPDATE_BRANCH" "$UPDATE_REPO_URL"
    rm -rf "$fetch_dir" "$tmp_new" "$tmp_old"
  fi

  detect_colabd_install_info "$branch_override" "$repo_override"
  UPDATE_REMOTE_VERSION="$UPDATE_LOCAL_VERSION"
  UPDATE_REMOTE_COMMIT="$UPDATE_LOCAL_COMMIT"
  UPDATE_REMOTE_SHORT="$UPDATE_LOCAL_SHORT"
  UPDATE_BEHIND_COUNT="0"
  UPDATE_AHEAD_COUNT="0"
  UPDATE_CHANGELOG=""
  UPDATE_STATE="up_to_date"
  UPDATE_DETAIL="已是最新 (${UPDATE_BRANCH} @ ${UPDATE_LOCAL_SHORT})"
  UPDATE_APPLIED=1

  echo "${C_GREEN}[更新成功] colabd 已从 v${old_ver}$( [[ -n "$old_short" ]] && echo " (${old_short})" ) 更新至 v${UPDATE_LOCAL_VERSION}$( [[ -n "$UPDATE_LOCAL_SHORT" ]] && echo " (${UPDATE_LOCAL_SHORT})" )！${C_RESET}"
  return 0
}

handle_update_cli() {
  local check_only=0
  local with_env=0
  local branch_ov=""
  local repo_ov=""

  while [[ $# -gt 0 ]]; do
    case "$1" in
      --check|-c)
        check_only=1
        ;;
      --with-env)
        with_env=1
        ;;
      --yes|-y)
        ;;
      --branch|-b)
        if [[ $# -lt 2 ]]; then
          echo "[ERROR] Missing branch name after $1" >&2
          return 1
        fi
        branch_ov="$2"
        shift
        ;;
      --branch=*)
        branch_ov="${1#--branch=}"
        ;;
      --repo|-r)
        if [[ $# -lt 2 ]]; then
          echo "[ERROR] Missing repository URL after $1" >&2
          return 1
        fi
        repo_ov="$2"
        shift
        ;;
      --repo=*)
        repo_ov="${1#--repo=}"
        ;;
      -h|--help)
        cat <<EOF
Usage:
  colabd update [--check] [--with-env] [--yes|-y] [--branch BRANCH] [--repo URL]

Options:
  --check, -c          Check whether a newer version is available without modifying files
  --with-env           Also upgrade google-colab-cli in the managed isolated uv environment
  --yes, -y            Skip interactive confirmation prompt
  --branch, -b BRANCH  Override target git branch (default: current branch or main)
  --repo, -r URL       Override target git repository URL
EOF
        return 0
        ;;
      *)
        echo "[ERROR] Unknown option for 'colabd update': $1" >&2
        return 1
        ;;
    esac
    shift
  done

  if [[ "$check_only" -eq 1 ]]; then
    if ! check_colabd_update "$branch_ov" "$repo_ov"; then
      echo "${C_RED}[检查失败] ${UPDATE_DETAIL}${C_RESET}" >&2
      return 1
    fi
    local chk_mode="本地副本"
    [[ "$UPDATE_INSTALL_MODE" == "git" ]] && chk_mode="Git 仓库"
    echo "安装路径 : ${COLABD_ROOT} (${chk_mode})"
    echo "目标分支 : ${UPDATE_BRANCH} (${UPDATE_REPO_URL})"
    echo "当前版本 : v${UPDATE_LOCAL_VERSION}$( [[ -n "$UPDATE_LOCAL_SHORT" ]] && echo " @ ${UPDATE_LOCAL_SHORT}" )"
    echo "远端版本 : $( [[ -n "$UPDATE_REMOTE_VERSION" ]] && echo "v${UPDATE_REMOTE_VERSION} @ " )${UPDATE_REMOTE_SHORT}"
    echo "更新状态 : $(format_update_badge)"
    if [[ "$UPDATE_DIRTY" == "1" ]]; then
      echo "${C_YELLOW}[提醒] 当前 Git 工作区存在未提交的本地修改，更新前需先提交或 git stash。${C_RESET}"
    fi
    if [[ -n "$UPDATE_CHANGELOG" ]]; then
      echo "待拉取提交:"
      printf '%s\n' "$UPDATE_CHANGELOG" | sed 's/^/  • /'
    fi
    return 0
  fi

  if ! perform_colabd_update "1" "$branch_ov" "$repo_ov"; then
    return 1
  fi

  if [[ "$with_env" -eq 1 ]]; then
    echo ""
    local env_src=""
    env_src="$(colab_runtime_source)"
    if [[ "$env_src" == "managed_venv" ]]; then
      ensure_managed_uv_env "upgrade" || return 1
    else
      ensure_managed_uv_env "install" || return 1
    fi
  fi
  return 0
}
