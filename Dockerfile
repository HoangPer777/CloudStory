FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt
COPY src/ /app/src/
COPY assets/fonts/ /app/fonts/

ENV PYTHONPATH=/app/src

RUN mkdir -p /app/media && chown 10001:10001 /app/media \
    && groupadd --system --gid 10001 cloudstory \
    && useradd --system --uid 10001 --gid cloudstory --home-dir /nonexistent cloudstory

USER 10001:10001

ENTRYPOINT ["python", "-B", "-c", "import sys; sys.path.insert(0, '/app/src'); from cloudstory.story.runner import main; raise SystemExit(main())"]
CMD ["--help"]
