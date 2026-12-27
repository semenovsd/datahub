FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONPATH=/app
WORKDIR /app
COPY api/requirements.txt /tmp/app.txt
RUN pip install --no-cache-dir -r /tmp/app.txt
RUN useradd --uid 10001 --create-home datahub
COPY api api
COPY worker worker
COPY --chmod=755 worker/entrypoint.sh /usr/local/bin/start
USER datahub
ENTRYPOINT ["/usr/local/bin/start"]
