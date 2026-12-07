FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Create the unprivileged runtime user and ensure the application is readable.
RUN useradd --create-home --uid 10001 appuser
COPY --chown=10001:10001 k8s_mcp_server.py .
RUN chmod 0444 /app/k8s_mcp_server.py

USER 10001:10001

EXPOSE 8000

CMD ["python", "/app/k8s_mcp_server.py"]
