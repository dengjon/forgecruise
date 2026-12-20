# Build from the verified distribution directory, not a source checkout.
FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --uid 1000 runner
COPY forgecruise-*-linux-x86_64-py312.tar.gz /tmp/release.tar.gz
RUN mkdir /opt/forgecruise \
    && tar -xzf /tmp/release.tar.gz --strip-components=1 -C /opt/forgecruise \
    && rm /tmp/release.tar.gz
USER runner
WORKDIR /work
ENTRYPOINT ["/opt/forgecruise/bin/forgecruise"]
CMD ["--help"]
