#!/usr/bin/env bash
#
# deploy.sh — ship this repo to prod (hrms-wsl)
#
#   1. git archive -> quick_pipeline-<commit>.tar.gz  (committed tree only)
#   2. scp         -> hrms@hrms-wsl:/mnt/g/Translator/projects/abaspour_test/
#   3. tar -xzf    -> remote DEPLOY_DIR (--strip-components=1)
#                     PROTECTED_FILES already on the remote are backed up first
#                     and restored after, so local prod edits survive deploys
#   4. verify      -> md5 of VERIFY_FILES on remote must match committed blobs
#
# Usage: ./deploy.sh                keep remote archive; papers target (default)
#        ./deploy.sh --clean        delete remote archive after deploy
#        ./deploy.sh --dir DIR      deploy to DIR instead of the papers instance
#
# Both prod instances live on the same host and share no code:
#   papers: /mnt/g/Translator/projects/abaspour_test/ru_papers_pipeline (default)
#   books:  /mnt/g/Translator/projects/abaspour_test/ru_books_pipeline
# Example: ./deploy.sh --clean --dir /mnt/g/Translator/projects/abaspour_test/ru_books_pipeline

set -euo pipefail

# --- config --------------------------------------------------------------------
SSH_USER="hrms"
SSH_HOST="hrms-wsl"
SSH_PORT=2256
REMOTE_DIR="/mnt/g/Translator/projects/abaspour_test"                # scp drop dir
DEPLOY_DIR="/mnt/g/Translator/projects/abaspour_test/ru_papers_pipeline"  # extract target (papers)
PROTECTED_FILES="config.yaml"                                     # never clobbered by deploys
VERIFY_FILES="main.py"                                               # step 4 checks these
# --- config end -----------------------------------------------------------------

CLEAN_REMOTE=0
while [[ $# -gt 0 ]]; do
  case "$1" in
    --clean) CLEAN_REMOTE=1; shift ;;
    --dir)
      [[ $# -ge 2 ]] || { echo "ERROR: --dir needs a path" >&2; exit 2; }
      DEPLOY_DIR="$2"; shift 2 ;;
    *) echo "ERROR: unknown argument: $1 (see header)" >&2; exit 2 ;;
  esac
done

REPO_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
cd "$REPO_DIR"

COMMIT="$(git rev-parse --short HEAD)"
DEPLOY_ID="${COMMIT}_$(date +%s%N 2>/dev/null || date +%s)_$$"
ARCHIVE="quick_pipeline-${DEPLOY_ID}.tar.gz"

WORK_DIR="$(mktemp -d /tmp/opencode/qp-deploy.XXXXXX)"
trap 'rm -rf "$WORK_DIR"' EXIT

# 1. archive the committed tree (top-level dir quick_pipeline-<commit>/)
git archive --format=tar.gz --prefix="quick_pipeline-${COMMIT}/" -o "${WORK_DIR}/${ARCHIVE}" HEAD
echo "1/4 archived ${COMMIT} -> ${WORK_DIR}/${ARCHIVE}"

# 2. transfer
scp -P "${SSH_PORT}" "${WORK_DIR}/${ARCHIVE}" "${SSH_USER}@${SSH_HOST}:${REMOTE_DIR}/"
echo "2/4 transferred -> ${SSH_USER}@${SSH_HOST}:${REMOTE_DIR}/${ARCHIVE}"

# 3. deploy on the remote (protect local prod edits: backup -> extract -> restore)
REMOTE_CMD="set -e; "
REMOTE_CMD+="excludes=(); "
for f in ${PROTECTED_FILES}; do
  REMOTE_CMD+="if [ -f '${DEPLOY_DIR}/${f}' ]; then "
  REMOTE_CMD+="  cp '${DEPLOY_DIR}/${f}' '${DEPLOY_DIR}/.${f}.${DEPLOY_ID}.prod-backup'; "
  REMOTE_CMD+="  excludes+=(\"--exclude=${f}\"); "
  REMOTE_CMD+="fi; "
done
REMOTE_CMD+="mkdir -p '${DEPLOY_DIR}'; "
REMOTE_CMD+="( flock -w 60 200; "
REMOTE_CMD+="tar_rc=0; "
REMOTE_CMD+="tar -xzf '${REMOTE_DIR}/${ARCHIVE}' -C '${DEPLOY_DIR}' --strip-components=1 \"\${excludes[@]}\" || tar_rc=\$?; "
for f in ${PROTECTED_FILES}; do
  REMOTE_CMD+="if [ -f '${DEPLOY_DIR}/.${f}.${DEPLOY_ID}.prod-backup' ]; then mv -f '${DEPLOY_DIR}/.${f}.${DEPLOY_ID}.prod-backup' '${DEPLOY_DIR}/${f}'; fi; "
done
REMOTE_CMD+="if [ \$tar_rc -ne 0 ]; then exit \$tar_rc; fi; "
REMOTE_CMD+=") 200>'${REMOTE_DIR}/.deploy.lock'; "
[[ "${CLEAN_REMOTE}" == 1 ]] && REMOTE_CMD+="rm -f '${REMOTE_DIR}/${ARCHIVE}'; "
ssh -p "${SSH_PORT}" "${SSH_USER}@${SSH_HOST}" "${REMOTE_CMD}"
echo "3/4 deployed ${COMMIT} -> ${SSH_USER}@${SSH_HOST}:${DEPLOY_DIR}"

# 4. verify: deployed files must match committed blobs
for f in ${VERIFY_FILES}; do
  local_md5="$(git show "HEAD:${f}" | md5sum | cut -d' ' -f1)"
  remote_md5="$(ssh -p "${SSH_PORT}" "${SSH_USER}@${SSH_HOST}" "md5sum '${DEPLOY_DIR}/${f}'" | cut -d' ' -f1)"
  if [[ "${local_md5}" != "${remote_md5}" ]]; then
    echo "VERIFY FAIL: ${f} committed=${local_md5} remote=${remote_md5}" >&2
    exit 1
  fi
  echo "4/4 verified ${f} (${local_md5})"
done
