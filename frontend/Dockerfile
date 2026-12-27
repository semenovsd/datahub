FROM python:3.12-slim AS django-assets
COPY backend/requirements.txt /tmp/backend.txt
RUN pip install --no-cache-dir --no-deps --target=/deps "$(grep '^Django' /tmp/backend.txt)"

FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONPATH=/app
WORKDIR /app
COPY api/requirements.txt api/requirements.txt
COPY frontend/requirements.txt frontend/requirements.txt
RUN pip install --no-cache-dir -r frontend/requirements.txt
RUN useradd --uid 10001 --create-home datahub
COPY api api
COPY --from=django-assets /deps/django/contrib/auth/common-passwords.txt.gz api/app/services/passwords/
COPY frontend frontend
USER datahub
ENTRYPOINT ["uvicorn", "frontend.main:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]
