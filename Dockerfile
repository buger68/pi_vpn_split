FROM python:3-slim

# deb.debian.org по HTTP (порт 80) режется провайдером — apt ходит только по HTTPS
RUN set -eux; \
    for f in /etc/apt/sources.list /etc/apt/sources.list.d/*.sources /etc/apt/sources.list.d/*.list; do \
        [ -f "$f" ] && sed -i 's|http://deb.debian.org|https://deb.debian.org|g' "$f" || true; \
    done

RUN apt-get update && apt-get install -y --no-install-recommends \
    wireguard-tools \
    iproute2 \
    ipset \
    iptables \
    nftables \
    openresolv \
    procps \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .
RUN chmod +x /app/entrypoint.sh

EXPOSE 53/udp 5353/udp 3001/tcp 3000/tcp

ENTRYPOINT ["/app/entrypoint.sh"]
CMD ["python", "main.py"]
