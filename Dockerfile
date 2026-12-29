FROM python:3.13-slim
ENV PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY immich_telegram_backup ./immich_telegram_backup
ENTRYPOINT ["python", "-m", "immich_telegram_backup"]
CMD ["backup"]
