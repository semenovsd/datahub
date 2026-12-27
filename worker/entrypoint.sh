#!/bin/sh
set -eu
exec celery -A worker.tasks:app worker --loglevel=WARNING --concurrency=3
