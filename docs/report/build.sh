#!/usr/bin/env bash
# Build the report and the contribution statement as PDFs in reports/ (gitignored).
# Needs pandoc and Google Chrome (or Chromium). Usage: docs/report/build.sh
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
out="$here/../../reports"
mkdir -p "$out"
chrome="$(command -v google-chrome || command -v chromium || command -v chromium-browser)"

for doc in REPORT CONTRIBUTIONS; do
  html="$out/$doc.html"
  (cd "$here" && pandoc "$doc.md" --standalone --embed-resources --css report.css \
      --metadata lang=en -o "$html")
  "$chrome" --headless=new --disable-gpu --no-pdf-header-footer \
      --print-to-pdf="$out/LoopServe_$doc.pdf" "file://$html" 2>/dev/null
  rm -f "$html"
  echo "wrote reports/LoopServe_$doc.pdf"
done
