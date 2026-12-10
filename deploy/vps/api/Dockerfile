# Base pinned by manifest-list digest (python:3.13-slim as pulled 2026-12-11). Update the digest and requirements.txt together.
FROM python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7
WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir --require-hashes --no-deps -r requirements.txt \
    && useradd -r -u 10002 -M -s /usr/sbin/nologin docsapi
COPY docapi.py server.py ./
USER docsapi
ENTRYPOINT ["python", "-I", "/app/server.py"]
