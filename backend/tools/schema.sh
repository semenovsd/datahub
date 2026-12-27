#!/bin/sh
set -eu
cd "$(dirname "$0")/../.."
target=api/app/models/db/generated.py
temporary=$(mktemp "$(dirname "$target")/.generated.XXXXXX")
trap 'rm -f "$temporary"' EXIT
docker compose exec -T backend python -m backend.tools.generate_models > "$temporary"
case "${1:-}" in
    --check) diff -u "$target" "$temporary" ;;
    '') chmod 644 "$temporary" && mv -f "$temporary" "$target" ;;
    *) exit 2 ;;
esac
