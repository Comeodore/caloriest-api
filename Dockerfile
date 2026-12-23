FROM python:3.12-slim AS base

ENV TZ=Europe/Kyiv
ENV PYTHONPATH=/app
ENV PYTHONUNBUFFERED=1

WORKDIR /app

COPY requirements.lock .
RUN pip install --no-cache-dir -r requirements.lock

FROM base AS with-psql
RUN apt-get update && apt-get install -y --no-install-recommends postgresql-client && rm -rf /var/lib/apt/lists/*

FROM with-psql AS test
RUN pip install --no-cache-dir pytest==8.4.2
CMD ["pytest", "-q", "-p", "no:cacheprovider"]

# The programs of the operator: docker build --target ops -t caloriest-api-ops .
FROM with-psql AS ops
COPY app/ ./app/
COPY migrations/ ./migrations/
COPY ops/ ./ops/

FROM base
COPY app/ ./app/
COPY migrations/ ./migrations/

EXPOSE 9999

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "9999"]
