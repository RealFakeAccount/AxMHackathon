FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /srv/gatehouse
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt && useradd --uid 10001 --no-create-home gatehouse
COPY app ./app
COPY db/*.sql ./db/
USER 10001:10001
CMD ["sh", "-ec", "python -m app.migrate && exec gunicorn --bind 0.0.0.0:8080 --no-control-socket --worker-class gthread --workers 4 --threads 12 --timeout 45 'app:create_app()'"]
