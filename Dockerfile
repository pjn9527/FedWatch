FROM python:3.11-slim-bookworm
WORKDIR /app

COPY requirements.txt .
RUN python -m pip install --no-cache-dir -r requirements.txt \
    && python -m playwright install --with-deps chrome \
    && apt-get update \
    && apt-get install -y --no-install-recommends xvfb xauth \
    && rm -rf /var/lib/apt/lists/*

ARG RUN_UID=1000
RUN useradd --create-home --uid "$RUN_UID" fedwatch
COPY fedwatch_*.py ./
ENV HOME=/home/fedwatch PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
USER fedwatch

ENTRYPOINT ["xvfb-run", "-a", "python", "fedwatch_open.py"]
CMD ["--dataset", "current"]
