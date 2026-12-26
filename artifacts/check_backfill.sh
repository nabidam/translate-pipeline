#!/usr/bin/env bash
# 2-hourly backfill check for the three Phase-4 instances.
# Read-only except for the restart hint it prints on a dead daemon.
set -uo pipefail

SSH="ssh -p 2257 hrms@hrms-wsl"
ROOT="/mnt/g/Translator/projects/abaspour_test"

$SSH "date -u '+now %Y-%m-%dT%H:%MZ'
for db in zh_papers_db zh_books_db fr_papers_db; do
  printf 'DB %-16s docs/chunks/done/failed: ' \$db
  docker exec scholarpipe-postgres psql -U pguser -d \$db -tAc \
    \"select (select count(*) from documents)||'/'||(select count(*) from chunks)||'/'||(select count(*) from chunks where status='DONE')||'/'||(select count(*) from chunks where status='FAILED');\"
done
echo '--- pending approved work left'
for db in zh_papers_db zh_books_db fr_papers_db; do
  printf 'DB %-16s approved_pending=' \$db
  docker exec scholarpipe-postgres psql -U pguser -d \$db -tAc \
    \"select count(*) from chunks where approved is true and status in ('PENDING','SUBMITTING');\"
done
echo '--- daemons'
for n in zh_papers_pipeline zh_books_pipeline fr_papers_pipeline; do
  pids=\$(for p in \$(pgrep -f 'python main.py' 2>/dev/null); do
          case \"\$(readlink /proc/\$p/cwd 2>/dev/null)\" in *\$n) printf '%s ' \$p;; esac
        done)
  printf '%-22s daemon_pids=%s\n' \$n \"\${pids:-NONE}\"
done
echo '(zh_papers NONE is expected after 2026-12-22: round closed, daemon stopped)'
echo '--- last translation cycle start (local time) and last append'
for n in zh_papers_pipeline zh_books_pipeline fr_papers_pipeline; do
  log=$ROOT/\$n/logs/quick_pipeline.log
  printf '%-22s cycle=%s  append=%s\n' \$n \
    \"\$(grep -E 'Translating [0-9]+ chunk\\(s\\) via normal' \$log | tail -1 | cut -c1-19)\" \
    \"\$(grep 'Postprocess export summary' \$log | tail -1 | sed 's/.*received=/received=/;s/ | output=.*//')\"
done
echo '--- model alias and recent hard failures (last 120 lines)'
for n in zh_papers_pipeline zh_books_pipeline fr_papers_pipeline; do
  log=$ROOT/\$n/logs/quick_pipeline.log
  printf '%-22s model=%s auth=%s notfound=%s\n' \$n \
    \"\$(grep -oE 'model=[A-Za-z0-9./_-]+' \$log | tail -1 | cut -d= -f2)\" \
    \"\$(tail -120 \$log | grep -c 'AuthenticationError')\" \
    \"\$(tail -120 \$log | grep -c 'model_not_found')\"
done
echo '--- staging row counts (backfill != served while staged)'
for n in zh_books_pipeline fr_papers_pipeline; do
  for f in final_translations.backfill.csv preprocessed_translations.backfill.csv; do
    path=$ROOT/\$n/\$f
    if [ -f \"\$path\" ]; then
      printf '%-22s %-38s %s B\n' \$n \$f \"\$(stat -c %s \"\$path\")\"
    fi
  done
done
" 2>&1
