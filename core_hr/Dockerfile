FROM python:3.11-slim
WORKDIR /app
RUN apt-get update && apt-get install -y curl && rm -rf /var/lib/apt/lists/*
COPY core_hr/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY shared /app/shared
COPY core_hr /app/core_hr
WORKDIR /app/core_hr
ENV PYTHONPATH=/app
EXPOSE 5001
CMD ["python", "app.py"]
