#!/usr/bin/env bash
#
# deploy.sh — ship this repo to prod (hrms-wsl)
#
#   1. git archive -> quick_pipeline-<commit>.tar.gz  (committed tree only)
#   2. scp         -> hrms@hrms-wsl:/mnt/g/Translator/projects/abaspour_test/
#   3. tar -xzf    -> remote .../abaspour_test/ru_papers_pipeline/ (--strip-components=1)
#                     PROTECTED_FILES already on the remote are backed up first
#                     and restored after, so local prod edits survive deploys
#   4. verify      -> md5 of VERIFY_FILES on remote must match committed blobs
#
# Usage: ./deploy.sh            keep remote archive after deploy
#        ./deploy.sh --clean    delete remote archive after deploy

set -euo pipefail

# --- config --------------------------------------------------------------------
SSH_USER="hrms"
SSH_HOST="hrms-wsl"
SSH_PORT=2256
REMOTE_DIR="/mnt/g/Translator/projects/abaspour_test"                # scp drop dir
DEPLOY_DIR="/mnt/g/Translator/projects/abaspour_test/ru_papers_pipeline"  # extract target
PROTECTED_FILES="config.yaml"                                     # never clobbered by deploys
VERIFY_FILES="main.py"                                               # step 4 checks these
# --- config end -----------------------------------------------------------------

CLEAN_REMOTE=0
[[ "${1:-}" == "--clean" ]] && CLEAN_REMOTE=1

REPO_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
cd "$REPO_DIR"

COMMIT="$(git rev-parse --short HEAD)"
ARCHIVE="quick_pipeline-${COMMIT}.tar.gz"

WORK_DIR="$(mktemp -d /tmp/opencode/qp-deploy.XXXXXX)"
trap 'rm -rf "$WORK_DIR"' EXIT

# 1. archive the committed tree (top-level dir quick_pipeline-<commit>/)
git archive --format=tar.gz --prefix="quick_pipeline-${COMMIT}/" -o "${WORK_DIR}/${ARCHIVE}" HEAD
echo "1/4 archived ${COMMIT} -> ${WORK_DIR}/${ARCHIVE}"

# 2. transfer
scp -P "${SSH_PORT}" "${WORK_DIR}/${ARCHIVE}" "${SSH_USER}@${SSH_HOST}:${REMOTE_DIR}/"
echo "2/4 transferred -> ${SSH_USER}@${SSH_HOST}:${REMOTE_DIR}/${ARCHIVE}"

# 3. deploy on the remote (protect local prod edits: backup -> extract -> restore)
REMOTE_CMD=""
for f in ${PROTECTED_FILES}; do
  REMOTE_CMD+="[ -f '${DEPLOY_DIR}/${f}' ] && cp '${DEPLOY_DIR}/${f}' '${DEPLOY_DIR}/.${f}.prod-backup' || true; "
done
REMOTE_CMD+="mkdir -p '${DEPLOY_DIR}' && tar -xzf '${REMOTE_DIR}/${ARCHIVE}' -C '${DEPLOY_DIR}' --strip-components=1"
for f in ${PROTECTED_FILES}; do
  REMOTE_CMD+="; [ -f '${DEPLOY_DIR}/.${f}.prod-backup' ] && mv -f '${DEPLOY_DIR}/.${f}.prod-backup' '${DEPLOY_DIR}/${f}' || true"
done
[[ "${CLEAN_REMOTE}" == 1 ]] && REMOTE_CMD+=" && rm -f '${REMOTE_DIR}/${ARCHIVE}'"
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
