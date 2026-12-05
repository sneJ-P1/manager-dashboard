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
COPY ingest/app.py /app/app.py
COPY ingest/report.py /app/report.py

ENTRYPOINT ["python", "/app/app.py"]
CMD ["serve"]
