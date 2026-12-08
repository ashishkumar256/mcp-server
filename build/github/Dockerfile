FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=8082

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY github_mcp_server.py .

RUN useradd --create-home --uid 10001 appuser \
    && chmod 755 /app \
    && chmod 644 /app/github_mcp_server.py \
    && chown 10001:10001 /app/github_mcp_server.py
USER 10001

EXPOSE 8082

CMD ["python", "github_mcp_server.py"]
