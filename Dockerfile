FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    AUTOBOT_HOST=0.0.0.0 \
    PORT=8000 \
    AUTOBOT_ENV=production

WORKDIR /app

COPY requirements.txt ./
COPY src/scraping/requirements.txt src/scraping/requirements.txt
RUN pip install -r requirements.txt && python -m playwright install --with-deps chromium

COPY . .

EXPOSE 8000

CMD ["python", "-m", "src.web.server"]
