#!/usr/bin/env bash
# Install a complete public source ZIP as one verified source snapshot.
# The deployment keeps the existing private .env and named Docker volumes.
set -euo pipefail

usage() {
  printf '%s\n' 'Usage: install_release_zip.sh [--verify-only] [--original-filename RELEASE_FULL_ZIP_NAME] RELEASE_ZIP ABSOLUTE_PROJECT_DIR' >&2
  exit 2
}
VERIFY_ONLY=0
original_filename=''
# A remote staging service can rename uploaded files. Accept the original
# release filename separately, and always verify it against the ZIP's actual
# canonical project version. Do not treat the temporary file's name as the
# name of the published release.
while [[ $# -gt 0 ]]; do
  case "$1" in
    --verify-only)
      VERIFY_ONLY=1
      shift
      ;;
    --original-filename)
      [[ $# -ge 2 && -n "$2" ]] || usage
      original_filename="$2"
      shift 2
      ;;
    --)
      shift
      break
      ;;
    *)
      break
      ;;
  esac
done
[[ $# -eq 2 ]] || usage
archive="$1"
target="$2"
[[ "$target" == /* && "$target" != / ]] || { echo 'Project directory must be an absolute path.' >&2; exit 2; }
[[ -f "$archive" && ! -L "$archive" ]] || { echo 'Release ZIP not found.' >&2; exit 1; }
# The archive's security checks use Python, not the extraction program.
# Run those checks before requiring unzip: a malformed archive must always
# report its unsafe contents, even in a minimal test container without unzip.
for executable in python3 sha256sum; do
  command -v "$executable" >/dev/null 2>&1 || { echo "Missing host utility: $executable" >&2; exit 1; }
done
archive="$(realpath "$archive")"
target="${target%/}"
parent="$(dirname "$target")"
mkdir -p "$parent"

# Reject path traversal, absolute paths and symlinks before calling unzip.
python3 - "$archive" <<'PY'
import pathlib, stat, sys, zipfile
archive = sys.argv[1]
with zipfile.ZipFile(archive) as z:
    files = z.infolist()
    if len(files) < 100 or len(files) > 4000:
        raise SystemExit('FAIL: unexpected release archive file count')
    seen = set()
    total = 0
    for entry in files:
        name = entry.filename
        parts = pathlib.PurePosixPath(name).parts
        if (not parts or parts[0] != 'pdf-processor' or
                '..' in parts or name.startswith('/') or '\\' in name or name in seen):
            raise SystemExit('FAIL: invalid or duplicated release archive path')
        seen.add(name)
        mode = (entry.external_attr >> 16) & 0o170000
        if mode not in (0, stat.S_IFREG, stat.S_IFDIR):
            raise SystemExit('FAIL: release archive includes a nonregular file')
        total += entry.file_size
    if total > 100 * 1024 * 1024:
        raise SystemExit('FAIL: release archive is unexpectedly large')
    expected = ('pdf-processor/release-metadata.sha256',
                'pdf-processor/backend/pyproject.toml',
                'pdf-processor/backend/uv.lock',
                'pdf-processor/frontend/package.json',
                'pdf-processor/frontend/package-lock.json',
                'pdf-processor/scripts/check_release_candidate.py')
    if any(path not in seen for path in expected):
        raise SystemExit('FAIL: required release file is missing')
print('PASS: archive paths and expected release files')
PY

# Extraction is a deployment prerequisite, not a prerequisite for rejecting an
# unsafe archive. Keep the executable check before any files are extracted.
command -v unzip >/dev/null 2>&1 || { echo 'Missing host utility: unzip' >&2; exit 1; }

stage="$(mktemp -d "$parent/.pdf-processor-stage.XXXXXXXX")"
backup=''
installed=0
lock_held=0
active_step_pid=''
cleanup() {
  local status=$?
  # Release the advisory lock on every exit path, including cancellation.
  # Never unlink the shared lock pathname: that could create two independent
  # locks while another installer is checking or holding the original inode.
  trap - EXIT INT TERM HUP
  # If interrupted while waiting for a deployment step, stop the launcher
  # first; the subprocess inherited no deployment lock descriptor.
  if [[ -n "$active_step_pid" ]]; then
    # The active step is a separate session/process-group leader.
    kill -TERM -- "-$active_step_pid" 2>/dev/null || true
    wait "$active_step_pid" 2>/dev/null || true
  fi
  if [[ "$lock_held" -eq 1 ]]; then
    flock -u 9 || true
    exec 9>&-
  fi
  rm -rf -- "$stage"
  exit "$status"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
trap 'exit 129' HUP

# Long-running commands and their children must not inherit descriptor 9.
# Isolate each deployment step in its own process group: on cancellation we can
# stop its entire foreground process tree (build and test subprocesses), while
# a detached telemetry process cannot keep the deployment lock.
run_without_deployment_lock() {
  local script="$1"
  (
    exec 9>&-
    exec setsid bash -c "$script" _ "$target"
  ) &
  active_step_pid=$!
  local result=0
  # wait is interrupted immediately by SIGINT/SIGTERM, allowing cleanup to
  # terminate the step's process group rather than leaving a running build.
  wait "$active_step_pid" || result=$?
  active_step_pid=''
  return "$result"
}
unzip -q "$archive" -d "$stage"
source="$stage/pdf-processor"
[[ -d "$source" && ! -L "$source" ]] || { echo 'Invalid archive root directory.' >&2; exit 1; }
(
  cd "$source"
  sha256sum --check release-metadata.sha256
  python3 scripts/sync_release_version.py --check
  python3 scripts/check_release_candidate.py
  python3 scripts/check_publication.py
)
expected_version="$(python3 - "$source/backend/pyproject.toml" <<'PY'
import pathlib, sys, tomllib
print(tomllib.loads(pathlib.Path(sys.argv[1]).read_text())['project']['version'])
PY
)"
# The canonical name is taken from the original upload when the transport
# stores bytes under a random temporary filename. Reject path separators and
# version mismatches; staged bytes must still pass all metadata checks above.
release_filename="${original_filename:-$(basename "$archive")}"
[[ "$release_filename" == "pdf-processor-v${expected_version}-full.zip" ]] || {
  echo "FAIL: original release filename '$release_filename' does not match bundled version ${expected_version}" >&2
  exit 1
}
if [[ "$VERIFY_ONLY" -eq 1 ]]; then
  echo "PASS: verified complete v${expected_version} source archive; nothing installed."
  exit 0
fi

for executable in docker flock setsid; do
  command -v "$executable" >/dev/null 2>&1 || { echo "Missing deployment utility: $executable" >&2; exit 1; }
done
# Keep the lock in the parent directory across atomic source replacements.
exec 9>"$parent/.pdf-processor-deploy.lock"
flock -n 9 || { echo 'Another deployment is already running.' >&2; exit 1; }
lock_held=1
if [[ -L "$target" || ( -e "$target" && ! -d "$target" ) ]]; then
  echo 'Refusing to overwrite a symlink or a non-directory project path.' >&2
  exit 1
fi
if [[ -f "$target/.env" ]]; then
  cp -p -- "$target/.env" "$source/.env"
  chmod 600 "$source/.env"
fi
# Source bytes are checked again immediately before moving the validated tree.
(cd "$source" && sha256sum --check --status release-metadata.sha256)
if [[ -d "$target" ]]; then
  backup="$parent/.pdf-processor-previous-$(date -u +%Y%m%dT%H%M%SZ)-$$"
  mv -- "$target" "$backup"
fi
if ! mv -- "$source" "$target"; then
  if [[ -n "$backup" ]]; then mv -- "$backup" "$target"; fi
  echo 'FAIL: could not activate verified source directory.' >&2
  exit 1
fi
installed=1
printf 'Activated clean, verified v%s source directory.\n' "$expected_version"
# Build BEFORE restarting services. Never delete or recreate named volumes.
if ! run_without_deployment_lock '
  set -euo pipefail
  cd "$1"
  sha256sum --check release-metadata.sha256
  docker compose build --no-cache api worker frontend
'; then
  failed="$parent/.pdf-processor-failed-$(date -u +%Y%m%dT%H%M%SZ)-$$"
  mv -- "$target" "$failed"
  if [[ -n "$backup" ]]; then mv -- "$backup" "$target"; fi
  printf 'FAIL: Docker build failed; source rollback complete. Failed build retained: %s\n' "$failed" >&2
  exit 1
fi
run_without_deployment_lock '
  set -euo pipefail
  cd "$1"
  ./scripts/setup.sh --no-prompt
  ./scripts/test_release.sh --offline
'
printf 'PASS: v%s full source deployment and offline acceptance.\n' "$expected_version"
if [[ -n "$backup" ]]; then
  printf 'Previous source snapshot retained outside the project: %s\n' "$backup"
fi
