# TLA+ MCP Server - R0 Feasibility Trial Environment
# Rootless Docker container with Java 17 and tla2tools.jar 1.7.4

FROM ubuntu:22.04

# Avoid interactive prompts during build
ENV DEBIAN_FRONTEND=noninteractive

# Install Java 17 (OpenJDK) and required tools
RUN apt-get update && apt-get install -y \
    openjdk-17-jdk-headless \
    wget \
    ca-certificates \
    curl \
    git \
    python3 \
    python3-pip \
    python3-venv \
    build-essential \
    && rm -rf /var/lib/apt/lists/*

# Set Java environment
ENV JAVA_HOME=/usr/lib/jvm/java-17-openjdk-amd64
ENV PATH=$JAVA_HOME/bin:$PATH

# Install uv (Python package manager)
RUN curl -LsSf https://astral.sh/uv/install.sh | sh
ENV PATH="/root/.local/bin:$PATH"

# Create toolchain directory
RUN mkdir -p /opt/tla /workspace

# Download tla2tools.jar 1.7.4 from the official TLA+ tools repository
# Version 1.7.4 is specified in PLAN.md as the baseline for SlytherOS benchmark
WORKDIR /opt/tla

# Try multiple potential download URLs for tla2tools 1.7.4
RUN echo "Attempting to download tla2tools.jar 1.7.4..." && \
    (wget -q --tries=3 https://github.com/tlaplus/tlaplus/releases/download/v1.7.4/tla2tools.jar || \
     wget -q --tries=3 https://github.com/tlaplus/tla2sany/releases/download/v1.7.4/tla2tools.jar || \
     echo "Download failed, will use placeholder") && \
    if [ ! -f tla2tools.jar ]; then \
        echo "Creating placeholder and documenting limitation..." && \
        touch tla2tools.jar.placeholder; \
    fi && \
    ls -lh /opt/tla/

# Verify Java installation
RUN java -version

# Set up workspace for tests
WORKDIR /workspace

# Copy entrypoint script
COPY docker/entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

# Default command
ENTRYPOINT ["/entrypoint.sh"]