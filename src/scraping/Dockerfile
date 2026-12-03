FROM python:3.13-slim
WORKDIR /app
COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r requirements.txt && mkdir -p /state && chown 65532:65532 /state
COPY *.py /app/src/scraping/
USER 65532:65532
ENTRYPOINT ["python", "-m", "src.scraping"]
