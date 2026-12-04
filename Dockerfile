FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    DB_PATH=/data/recon.db

WORKDIR /app

# 先装依赖，利用层缓存
COPY requirements.txt .
RUN pip install -r requirements.txt

# 拷贝应用与样例
COPY app/ ./app/
COPY templates/ ./templates/
COPY static/ ./static/
COPY samples/ ./samples/
COPY wsgi.py ./wsgi.py

RUN mkdir -p /data
VOLUME ["/data"]

EXPOSE 8000

HEALTHCHECK --interval=10s --timeout=5s --start-period=5s --retries=5 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=3).status==200 else 1)"

CMD ["gunicorn", "-w", "2", "--timeout", "60", "-b", "0.0.0.0:8000", "wsgi:app"]
