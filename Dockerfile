# One image for both services (docker-compose.yml starts it twice: the API and the Streamlit UI).
# No secrets here: .env is excluded by .dockerignore; keys are passed as environment variables at run time.
FROM python:3.12-slim

# git: the bug agent keeps every patch workspace in its own small git repository
RUN apt-get update && apt-get install -y --no-install-recommends git && rm -rf /var/lib/apt/lists/*

WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 HF_HOME=/opt/hf-cache

# Dependencies first: this slow layer is rebuilt only when requirements.txt changes (CPU-only torch).
# The cache mount keeps downloads on the build machine, not in the image: a dropped connection can resume.
COPY requirements.txt .
RUN --mount=type=cache,target=/root/.cache/pip pip install --retries 10 --timeout 60 -r requirements.txt

# The embedding model is part of the image, so a container starts without internet access.
# (The optional reranker is not: RERANKER_ENABLED=true also needs HF_HUB_OFFLINE=0 and a writable HF_HOME.)
RUN python -c "from sentence_transformers import SentenceTransformer; SentenceTransformer('sentence-transformers/all-MiniLM-L6-v2')"
ENV HF_HUB_OFFLINE=1

# The code belongs to root (read-only for the app); the app user may write only to runtime/ and its home
RUN useradd --create-home app && mkdir runtime && chown app:app runtime
COPY . .
USER app

EXPOSE 8000 8501
CMD ["python", "-m", "uvicorn", "backend.api.main:app", "--host", "0.0.0.0", "--port", "8000"]
