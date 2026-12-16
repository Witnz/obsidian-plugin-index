FROM python:3.13-slim
RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir "psycopg[binary]==3.2.*"
RUN useradd -r -u 10001 ingest && mkdir /work && chown ingest /work
WORKDIR /app
# dataset.py and provenance.py are copied from .tools/ci at deploy time so the on-disk formats have a single source of truth.
COPY ingest.py provstore.py dataset.py provenance.py load_vectors.py hashstats.py embed.py embedlib.py ./
USER ingest
ENTRYPOINT ["python", "-I", "/app/ingest.py"]
