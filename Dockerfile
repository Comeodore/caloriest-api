FROM python:3.12-slim AS base

ENV TZ=Europe/Kyiv
ENV PYTHONPATH=/app
ENV PYTHONUNBUFFERED=1

WORKDIR /app

COPY requirements.lock .
RUN pip install --no-cache-dir -r requirements.lock

FROM base AS test
RUN pip install --no-cache-dir pytest==8.4.2
CMD ["pytest", "-q", "-p", "no:cacheprovider"]

FROM base
COPY app/ ./app/

EXPOSE 9999

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "9999"]
