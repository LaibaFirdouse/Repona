FROM python:3.12-slim-bookworm

RUN apt-get update \
    && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
# The default torch wheel pulls CUDA. Keep the CPU build for a hosted container.
RUN pip install --no-cache-dir --index-url https://download.pytorch.org/whl/cpu torch \
    && python -c "import importlib.metadata as m; print('torch==' + m.version('torch'))" > /tmp/torch-constraint.txt \
    && pip install --no-cache-dir --extra-index-url https://download.pytorch.org/whl/cpu -c /tmp/torch-constraint.txt -r requirements.txt

RUN useradd --create-home --uid 1000 repona

COPY --chown=repona:repona backend ./backend
COPY --chown=repona:repona frontend ./frontend

ENV PYTHONPATH=/app/backend \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    HOME=/home/repona \
    HF_HOME=/home/repona/.cache/huggingface \
    SENTENCE_TRANSFORMERS_HOME=/home/repona/.cache/sentence-transformers

USER repona
# Embedding model used at query/index time, downloaded at build time so the first ask is not cold.
# To use another model, build with --build-arg EMBEDDING_MODEL=... and set EMBEDDING_DIMENSIONS to match.
# Qwen tokenizer is not warmed here: default LLM_PROVIDER is cursor, which budgets with a byte estimate.
ARG EMBEDDING_MODEL=sentence-transformers/all-MiniLM-L6-v2
ENV EMBEDDING_MODEL=${EMBEDDING_MODEL}
RUN python -c "from sentence_transformers import SentenceTransformer; SentenceTransformer('${EMBEDDING_MODEL}')"

USER root
COPY docker/entrypoint.sh /entrypoint.sh
RUN chmod 755 /entrypoint.sh && sed -i 's/\r$//' /entrypoint.sh
EXPOSE 8000
ENTRYPOINT ["/entrypoint.sh"]
CMD ["python", "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
