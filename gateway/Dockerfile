FROM python:3.11-slim
WORKDIR /app
RUN apt-get update && apt-get install -y curl && rm -rf /var/lib/apt/lists/*
COPY gateway/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY shared /app/shared
COPY gateway /app/gateway
WORKDIR /app/gateway
ENV PYTHONPATH=/app
EXPOSE 8080
CMD ["python", "app.py"]
