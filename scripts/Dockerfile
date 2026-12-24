FROM ubuntu:24.04
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
    build-essential libssl-dev libcurl4-openssl-dev libsqlite3-dev libutf8proc-dev zlib1g-dev \
    git jq ca-certificates diffutils patch && rm -rf /var/lib/apt/lists/*
WORKDIR /project
COPY . .
RUN make -j2
CMD ["bash","scripts/accept.sh","/out"]
