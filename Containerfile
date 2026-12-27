# The harness and code-smore in one image. Build it with container/rebuild,
# which hands this file the two source trees: fresh clones from GitHub, or
# (--local) the checkouts on this machine.

FROM docker.io/library/rust:1-trixie AS code-smore
RUN apt-get update && apt-get install -y --no-install-recommends pkg-config libasound2-dev libudev-dev \
    && rm -rf /var/lib/apt/lists/*
COPY --from=code-smore-src . /src
RUN cd /src && cargo build --release --locked && cp target/release/code-smore /code-smore

FROM docker.io/library/debian:trixie-slim
RUN apt-get update && apt-get install -y --no-install-recommends \
        python3 ca-certificates bash pipewire-bin pipewire-alsa libasound2t64 libudev1 \
    && rm -rf /var/lib/apt/lists/*
COPY --from=code-smore /code-smore /usr/local/bin/code-smore
COPY --from=code-smore /src/.revision /code-smore.rev
COPY --from=harness-src . /harness
WORKDIR /harness
ENV PYTHONUNBUFFERED=1 \
    IC705_CONFIG=/config/ic705.toml \
    IC705_PRESETS=/presets \
    IC705_RECORDINGS=/recordings
CMD ["/harness/container/run"]
