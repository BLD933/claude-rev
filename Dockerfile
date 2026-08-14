FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

ENV CLAUDE_REV_JAR_DIR=/data/jars \
    CLAUDE_REV_PORT=8000
VOLUME /data/jars

EXPOSE 8000

CMD ["python", "run.py"]
