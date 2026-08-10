FROM python:3.13-slim-trixie

RUN apt-get update -y && \
    apt-get upgrade -y && \
    apt-get install -y --no-install-recommends build-essential pkg-config libvips-dev ffmpeg && \
    rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install -r requirements.txt
COPY main.py .
COPY thumbnailer.py .

EXPOSE 9000
ENV CLIENT_MAX_SIZE=110000000
ENV UPLOAD_DIRECTORY=/uploads
ENV HOST=0.0.0.0

CMD python main.py
