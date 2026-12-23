FROM python:3.13-slim
RUN apt-get update && apt-get install -y --no-install-recommends poppler-utils && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY fdaetl fdaetl
COPY fdaapi fdaapi
COPY scripts scripts
COPY serve.py run_pipeline.py brand.json ./
COPY data/fda.db data/fda.db
ENV HOST=0.0.0.0 PORT=8080 QUIET=1
EXPOSE 8080
CMD ["python3", "serve.py"]
