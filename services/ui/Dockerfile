# Build context = this directory AFTER infra/deploy.sh copied ../../shared and ../../config into it.
FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
ENV PORT=8080 STOCKPOC_CONFIG=/app/config SERVICE_NAME=ui
# CORS/XSRF off: Cloud Run terminates TLS in front of the container and file upload + websockets break otherwise
CMD exec streamlit run app.py --server.port=${PORT} --server.address=0.0.0.0 --server.headless=true \
    --server.enableCORS=false --server.enableXsrfProtection=false --browser.gatherUsageStats=false
