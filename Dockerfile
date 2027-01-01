FROM python:3.13-slim
ENV PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
ENV PYTHONDONTWRITEBYTECODE=1
LABEL org.opencontainers.image.licenses="AGPL-3.0"
COPY immich_telegram_backup ./immich_telegram_backup
COPY LICENSE .
ENTRYPOINT ["python", "-m", "immich_telegram_backup"]
CMD ["backup"]
