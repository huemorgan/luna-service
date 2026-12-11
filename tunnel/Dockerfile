# luna-tunnel (plan 085). Build context: the repository root.
FROM python:3.12-slim
RUN pip install --no-cache-dir uv
WORKDIR /app
RUN uv pip install --system --no-cache fastapi "uvicorn[standard]" httpx
COPY tunnel/ ./tunnel/
EXPOSE 8200
ENV PORT=8200
# One worker on purpose: every tunnel lives in this process's memory.
CMD ["sh", "-c", "uvicorn tunnel.main:app --host 0.0.0.0 --port ${PORT} --workers 1 --ws-ping-interval 20 --ws-ping-timeout 30"]
