FROM python:3.12-slim

WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY main.py logstore.py ./

ENV DATA_DIR=/data
EXPOSE 8000
# 单进程：存储引擎靠进程内锁保证一致，不能多 worker
HEALTHCHECK --interval=5s --timeout=3s --start-period=2s --retries=5 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=3).status == 200 else 1)"
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
