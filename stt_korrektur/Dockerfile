ARG BUILD_FROM=ghcr.io/home-assistant/amd64-base:latest
FROM ${BUILD_FROM}

RUN apk add --no-cache python3 py3-pip py3-yaml py3-aiohttp py3-numpy \
    && pip3 install --no-cache-dir --break-system-packages "wyoming>=1.5.4,<2" "hassil>=3,<4"

COPY app /app
WORKDIR /app

# with-contenv reicht SUPERVISOR_TOKEN & Co. an das Programm durch
CMD ["/command/with-contenv", "python3", "/app/main.py"]
