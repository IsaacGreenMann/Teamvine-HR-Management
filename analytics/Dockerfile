FROM python:3.11-slim
WORKDIR /app
RUN apt-get update && apt-get install -y curl && rm -rf /var/lib/apt/lists/*
COPY analytics/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY shared /app/shared
COPY analytics /app/analytics
WORKDIR /app/analytics
ENV PYTHONPATH=/app
EXPOSE 5003
CMD ["python", "app.py"]
