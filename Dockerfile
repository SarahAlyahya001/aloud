FROM python:3.11-slim

WORKDIR /app

# System deps
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

ENV PORT=10000

EXPOSE 10000

# Single process, 4 threads: the workload is I/O-bound (HTTP + TTS streaming).
# The 180s timeout covers a worst-case multi-chapter fetch with retries.
CMD ["gunicorn", "app:app", "--bind", "0.0.0.0:10000", "--workers", "1", "--threads", "4", "--timeout", "180", "--graceful-timeout", "30", "--access-logfile", "-"]
