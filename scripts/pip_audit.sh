#!/usr/bin/env bash
# pip-audit with the reviewed, dated advisory exceptions. All arguments go to pip-audit unchanged.
#
# An exception is only for an advisory with NO fixed release, on code we have checked does not
# reach it. From its expiry date (UTC) it stops applying, so the gate fails again while the
# advisory still matches. Never extend one without a new review on its issue.
set -euo pipefail

# advisory | first day it no longer applies (UTC) | issue
EXCEPTIONS=(
  "CVE-2026-137940|2027-01-04|okengine#1217"  # Pillow <= 13.0.0 ImageMath crash; nothing we ship imports ImageMath
)

today="$(date -u +%F)"
[[ "$today" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}$ ]] || { echo "ERROR: cannot read today's date" >&2; exit 1; }

ignore=()
for entry in "${EXCEPTIONS[@]}"; do
  IFS='|' read -r advisory expires issue <<<"$entry"
  if [[ "$today" < "$expires" ]]; then
    echo "pip-audit exception: $advisory ignored until $expires ($issue)" >&2
    ignore+=(--ignore-vuln "$advisory")
  else
    echo "pip-audit exception EXPIRED: $advisory on $expires ($issue); it blocks again" >&2
  fi
done

exec pip-audit "${ignore[@]}" "$@"
