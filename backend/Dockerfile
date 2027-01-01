# API: FastAPI + the LangGraph loop, with the demo SQLite database built into the image.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# Dependencies first, so code changes don't reinstall them.
COPY requirements.txt .
RUN pip install -r requirements.txt

# Build the demo database at image build time (fixed seed, so every build has the same data).
COPY seed_db.py .
RUN python seed_db.py --out data/shop.db

COPY app ./app

# Run as a non-root user. The database is only read (it is opened read-only).
RUN useradd --create-home --uid 1000 appuser
USER appuser

EXPOSE 8000

# No curl in the slim image, so check /health with Python.
HEALTHCHECK --interval=10s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=4)"

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
