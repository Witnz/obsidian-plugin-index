FROM python:3.13-slim
RUN pip install --no-cache-dir "psycopg[binary]==3.2.*" \
    && useradd -r -u 10002 -M -s /usr/sbin/nologin docsapi
WORKDIR /app
COPY docapi.py server.py ./
USER docsapi
ENTRYPOINT ["python", "-I", "/app/server.py"]
