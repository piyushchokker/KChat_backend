FROM python:3.13-slim AS builder

ENV PYTHONDONTWRITEBYTECODE=1 \
	PYTHONUNBUFFERED=1

COPY --from=ghcr.io/astral-sh/uv:0.8.22 /uv /uvx /bin/

WORKDIR /build
COPY requirements.txt .

# Install dependencies in an isolated virtual environment.
RUN uv venv /opt/venv && \
	uv pip install --python /opt/venv/bin/python --no-cache -r requirements.txt


FROM python:3.13-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
	PYTHONUNBUFFERED=1 \
	PATH="/opt/venv/bin:${PATH}"

WORKDIR /app

# Copy only runtime dependencies and app source to keep image small.
COPY --from=builder /opt/venv /opt/venv
COPY app ./app

EXPOSE 8000

CMD ["sh", "-c", "uvicorn app.main:app --host 0.0.0.0 --port 8000 & python -m app.services.rag"]