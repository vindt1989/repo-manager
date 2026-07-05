FROM ubuntu:24.04

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    REPO_MANAGER_JAVA_SEMANTIC=/app/semantic-frontends/java/build/install/repo-manager-java-semantic/bin/repo-manager-java-semantic \
    PATH=/opt/repo-manager/bin:/app/semantic-frontends/java/build/install/repo-manager-java-semantic/bin:$PATH

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates \
        curl \
        git \
        openjdk-21-jdk \
        python3 \
        python3-pip \
        python3-venv \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY pyproject.toml README.md INSTALL.md ARCHITECTURE.md SECURITY.md LICENSE MANIFEST.in ./
COPY src ./src
COPY semantic-frontends ./semantic-frontends

RUN python3 -m venv /opt/repo-manager \
    && /opt/repo-manager/bin/python -m pip install -U pip \
    && /opt/repo-manager/bin/python -m pip install . \
    && cd semantic-frontends/java \
    && ./gradlew --no-daemon installDist

EXPOSE 8010

CMD ["repo-manager-ui"]
