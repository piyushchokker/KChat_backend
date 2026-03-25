FROM python:3.13-slim

# Install uv
RUN pip install --no-cache-dir uv


# Set work directory
WORKDIR /app

# Copy requirements
COPY requirements.txt .

# Install Python dependencies using uv
RUN uv pip install --system --no-cache -r requirements.txt

# Copy the rest of the code
COPY . .

# Expose FastAPI port
EXPOSE 8000

# Start FastAPI and worker
# CMD ["sh", "-c", "redis-server --daemonize yes && uvicorn app.main:app --host 0.0.0.0 --port 8000 & python -m app.services.rag"]

CMD ["sh", "-c", "uvicorn app.main:app --host 0.0.0.0 --port 8000 & python -m app.services.rag"]