FROM docker.io/library/python:3.12.14-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app
RUN mkdir -p /run/secrets && chmod 0700 /run/secrets
RUN apt-get update \
    && apt-get install -y --no-install-recommends fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*
COPY ingest/requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir --disable-pip-version-check -r /app/requirements.txt
RUN mkdir -p /run/config \
    && touch /run/secrets/google-service-account.json /run/config/source-layout.json
COPY ingest/app.py ingest/pipeline_db.py ingest/polling.py ingest/publication.py \
     ingest/report.py ingest/report_data.py ingest/report_pdf.py ingest/sheets_source.py \
     ingest/source-layout.json /app/

ENTRYPOINT ["python", "/app/app.py"]
CMD ["serve"]
