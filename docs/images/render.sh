#!/usr/bin/env bash
# Redraws every docs/images/*.svg from the .dot source next to it.
# The docs use Graphviz SVGs, not Mermaid, so they render everywhere
# (GitHub's mobile app shows Mermaid as raw text).
#
#   bash docs/images/render.sh        # needs Graphviz (dot)
set -euo pipefail
dir=$(cd "$(dirname "$0")" && pwd)
for src in "$dir"/*.dot; do
  dot -Tsvg -o "${src%.dot}.svg" "$src"
done
echo "redrew $(ls "$dir"/*.dot | wc -l) diagrams in $dir"
