# 色谱采收台 —— 纯标准库 Python 运行时，无需 pip 依赖，镜像小、内存占用低
FROM python:3.12-slim AS runtime

WORKDIR /app

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    HOST=0.0.0.0 \
    PORT=8000 \
    CHROMA_DATA_DIR=/app/data

# 仅拷贝运行所需代码与前端
COPY chroma_station ./chroma_station
COPY web ./web
COPY scripts ./scripts
COPY README.md ./README.md

RUN mkdir -p /app/data /app/verification \
    && useradd -r -u 10001 -d /nonexistent chroma && chown -R chroma:chroma /app/data

USER chroma
EXPOSE 8000

HEALTHCHECK --interval=10s --timeout=3s --start-period=4s --retries=5 \
    CMD python -c "import urllib.request,sys; r=urllib.request.urlopen('http://127.0.0.1:8000/healthz',timeout=2); sys.exit(0 if r.status==200 else 1)"

CMD ["python", "-m", "chroma_station.server"]
