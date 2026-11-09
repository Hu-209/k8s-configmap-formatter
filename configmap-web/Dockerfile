FROM python:3.12-slim

# 默认使用阿里云 PyPI 镜像，避免官方源国外拉取慢；
# 如需换回官方源：docker build --build-arg PIP_INDEX_URL=https://pypi.org/simple .
ARG PIP_INDEX_URL=https://mirrors.aliyun.com/pypi/simple/

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -i ${PIP_INDEX_URL} -r requirements.txt

COPY app.py .
COPY static ./static
COPY schemas ./schemas

EXPOSE 8100

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s \
  CMD python -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8100/api/healthz')" || exit 1

CMD ["gunicorn", "--bind", "0.0.0.0:8100", "--workers", "2", "--threads", "4", "--timeout", "120", "app:app"]
