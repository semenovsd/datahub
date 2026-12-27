FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONPATH=/app
WORKDIR /app
COPY api/requirements.txt api/requirements.txt
COPY observer/requirements.txt observer/requirements.txt
RUN pip install --no-cache-dir -r observer/requirements.txt
RUN useradd --uid 10001 --create-home datahub && mkdir -p /var/lib/datahub/tdlib && chown -R datahub:datahub /var/lib/datahub
COPY api api
COPY observer observer
COPY --chmod=755 observer/entrypoint.sh /usr/local/bin/start
USER datahub
ENTRYPOINT ["/usr/local/bin/start"]
