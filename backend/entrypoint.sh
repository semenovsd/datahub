#!/bin/sh
set -eu
if [ "$#" -gt 0 ]; then exec "$@"; fi
python -m backend.manage migrate --noinput
python -m backend.manage collectstatic --noinput
exec uvicorn backend.config.asgi:application --host 0.0.0.0 --port 8000 --no-access-log
