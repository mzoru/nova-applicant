# Stage 1 : Builder
FROM python:3.12.16-trixie AS builder

RUN python -m venv /opt/venv

COPY requirements.txt .

RUN /opt/venv/bin/pip install --no-cache-dir -r requirements.txt


# Stage 2 : Image finale
FROM python:3.12.16-slim-trixie

COPY --from=builder /opt/venv /opt/venv

ENV PATH="/opt/venv/bin:$PATH"

WORKDIR /app

COPY worker.py .

USER 10001

HEALTHCHECK --interval=10s --timeout=3s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:9100/metrics')"

CMD ["python", "worker.py"]

