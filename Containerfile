# The harness and code-smore, both from GitHub, in one image.
#
#   container/rebuild        builds it afresh from what is on GitHub now
#
# Nothing from the machine it is built on goes in: to change what runs, push
# to GitHub and rebuild.

FROM docker.io/library/rust:1-trixie AS code-smore
RUN apt-get update && apt-get install -y --no-install-recommends pkg-config libasound2-dev libudev-dev git \
    && rm -rf /var/lib/apt/lists/*
ARG CODE_SMORE_REPO=https://github.com/EnigmaCurry/code-smore.git
ARG CODE_SMORE_REF=master
RUN git clone --depth 1 --branch "$CODE_SMORE_REF" "$CODE_SMORE_REPO" /src \
    && cd /src && git rev-parse HEAD > /code-smore.rev \
    && cargo build --release --locked && cp target/release/code-smore /code-smore

FROM docker.io/library/debian:trixie-slim
RUN apt-get update && apt-get install -y --no-install-recommends \
        python3 ca-certificates git bash pipewire-bin pipewire-alsa libasound2t64 libudev1 \
    && rm -rf /var/lib/apt/lists/*
COPY --from=code-smore /code-smore /usr/local/bin/code-smore
COPY --from=code-smore /code-smore.rev /code-smore.rev
ARG HARNESS_REPO=https://github.com/EnigmaCurry/ic705-harness.git
ARG HARNESS_REF=master
RUN git clone --depth 1 --branch "$HARNESS_REF" "$HARNESS_REPO" /harness \
    && git -C /harness rev-parse HEAD > /harness.rev
WORKDIR /harness
ENV PYTHONUNBUFFERED=1 \
    IC705_MATRIX=/config/matrix.toml
CMD ["/harness/container/run"]
