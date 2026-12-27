FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONPATH=/app
ENV DJANGO_SETTINGS_MODULE=backend.config.settings
WORKDIR /app
COPY backend/requirements.txt /tmp/app.txt
RUN pip install --no-cache-dir -r /tmp/app.txt
RUN useradd --uid 10001 --create-home datahub && install -d -o datahub -g datahub /srv/static
COPY backend backend
COPY --chmod=755 backend/entrypoint.sh /usr/local/bin/start
USER datahub
ENTRYPOINT ["/usr/local/bin/start"]
