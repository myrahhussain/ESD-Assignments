# One image for all three replicas. Each container runs BOTH the HTTP app (port 5000)
# and the gRPC server (port 50051, metrics on 8001), exactly like the two terminals of Assignment 2.
FROM python:3.12-slim

WORKDIR /app
COPY app/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app/ .
RUN sed -i "s/\r$//" /app/entrypoint.sh && chmod +x /app/entrypoint.sh

EXPOSE 5000 50051 8001
ENTRYPOINT ["/app/entrypoint.sh"]
