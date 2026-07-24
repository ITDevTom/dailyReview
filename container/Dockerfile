# Daily Review — containerised morning refresh (POC_SPEC)
# python3 for the pipeline + node for the pre-publish verify step.
FROM python:3.12-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends nodejs tzdata \
    && rm -rf /var/lib/apt/lists/*

ENV TZ=Europe/London \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .
RUN chmod +x entrypoint.sh \
    && mkdir -p /app/staging /app/state /app/log /out

ENTRYPOINT ["/app/entrypoint.sh"]
