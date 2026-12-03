# Build context = this directory AFTER infra/deploy.sh copied ../../shared and ../../config into it.
FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
ENV PORT=8080 STOCKPOC_CONFIG=/app/config SERVICE_NAME=stock-planner
CMD exec uvicorn main:app --host 0.0.0.0 --port ${PORT}
