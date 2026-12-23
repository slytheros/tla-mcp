FROM ubuntu:22.04
RUN apt-get update && apt-get install -y --no-install-recommends \
    openjdk-17-jdk-headless ca-certificates curl python3 git \
    && rm -rf /var/lib/apt/lists/*
RUN curl -LsSf https://astral.sh/uv/install.sh | sh
ENV PATH="/root/.local/bin:$PATH"
ENV TLA_MCP_JAVA=/usr/lib/jvm/java-17-openjdk-amd64/bin/java
ENV TLA_MCP_JAR=/opt/tla/tla2tools.jar
COPY tools/tla2tools.jar /opt/tla/tla2tools.jar
RUN echo '936a262061c914694dfd669a543be24573c45d5aa0ff20a8b96b23d01e050e88  /opt/tla/tla2tools.jar' | sha256sum --check
WORKDIR /workspace
COPY docker/entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh
ENTRYPOINT ["/entrypoint.sh"]
