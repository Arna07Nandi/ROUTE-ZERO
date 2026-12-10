FROM python:3.11-slim

WORKDIR /app
COPY pyproject.toml README.md ./
COPY routezero ./routezero

RUN pip install --no-cache-dir --no-deps -e .

EXPOSE 8088
ENV ROUTEZERO_LIVE=0

CMD ["routezero", "start", "--host", "0.0.0.0", "--port", "8088"]
