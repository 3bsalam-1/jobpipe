FROM python:3.12-slim@sha256:d348349087e79cfc52b4a3eda389c62ff9cee8f71f01cafb9e0f4e3e7eb70c14
WORKDIR /app/service
COPY service/requirements.txt ./requirements.txt
RUN pip install --no-cache-dir -r requirements.txt \
    && useradd --uid 1000 --create-home app \
    && mkdir -p /data && chown app:app /data
COPY service/jobpipe ./jobpipe
ENV DATA_DIR=/data PYTHONUNBUFFERED=1
USER app
EXPOSE 8000
CMD ["uvicorn", "--factory", "jobpipe.api:create_app", "--host", "0.0.0.0", "--port", "8000"]
