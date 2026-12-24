FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONPATH=/app/codegraph-agent
WORKDIR /app/codegraph-agent
COPY projects/codegraph-agent /app/codegraph-agent
RUN pip install --no-cache-dir 'langgraph>=0.2,<1.1' 'langgraph-checkpoint-sqlite>=2,<4' \
    'fastapi>=0.115,<1.0' 'uvicorn[standard]>=0.30,<1.0'
RUN useradd --create-home --uid 10001 appuser && mkdir -p /data/runs && chown -R appuser:appuser /data
USER appuser
ENV CODEGRAPH_RUNS_DIR=/data/runs
EXPOSE 8000
CMD ["uvicorn", "service:app", "--host", "0.0.0.0", "--port", "8000"]
