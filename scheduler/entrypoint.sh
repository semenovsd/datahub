#!/bin/sh
set -eu
exec celery -A scheduler.beat:app beat --loglevel=WARNING --schedule=/tmp/beat
