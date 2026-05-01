# Backend for KChat

Production-grade, scalable, and modular Python backend for RAG chatbot.

## Structure
- FastAPI app
- Qdrant for vector storage
- Supabase for file storage and metadata
- Modular codebase for future-proofing

## Docker

Build image locally:

```bash
docker build -f dockerfile -t kchat-backend:latest .
```

Run with Docker Compose (build + run):

```bash
docker compose up --build -d
```

Push image to Docker Hub:

```bash
docker login
docker tag kchat-backend:latest <dockerhub-username>/kchat-backend:latest
docker push <dockerhub-username>/kchat-backend:latest
```

PowerShell variant:

```powershell
docker login
docker tag kchat-backend:latest <dockerhub-username>/kchat-backend:latest
docker push <dockerhub-username>/kchat-backend:latest
```

Use Docker Hub image in compose by setting an environment variable before startup:

```bash
export DOCKER_IMAGE=<dockerhub-username>/kchat-backend:latest
docker compose up -d
```

PowerShell variant:

```powershell
$env:DOCKER_IMAGE = "<dockerhub-username>/kchat-backend:latest"
docker compose up -d
```
