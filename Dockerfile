FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY requirements.txt ./
RUN python -m pip install --no-cache-dir -r requirements.txt

RUN useradd --system --user-group app \
    && install -d -m 0700 -o app -g app /app/instance

COPY *.py ./
COPY migrations/ ./migrations/
COPY templates/ ./templates/
COPY static/ ./static/

USER app

STOPSIGNAL SIGINT

CMD ["python", "-m", "flask", "--app", "app", "run", "--host=0.0.0.0"]
