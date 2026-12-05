FROM node:22-bookworm-slim

# Outils officiels uniquement, version de CLI figée.
ARG FIREBASE_TOOLS_VERSION=15.37.0
ARG DEBIAN_FRONTEND=noninteractive

RUN apt-get update \
    && apt-get install -y --no-install-recommends openjdk-17-jre-headless ca-certificates \
    && rm -rf /var/lib/apt/lists/*

RUN npm install -g --no-fund --no-audit "firebase-tools@${FIREBASE_TOOLS_VERSION}" \
    && npm cache clean --force

ENV FIREBASE_EMULATORS_PATH=/opt/firebase/emulators \
    FIREBASE_CLI_DISABLE_UPDATE_CHECK=true \
    CI=true

RUN mkdir -p /opt/firebase/emulators /opt/firebase/app

COPY firebase.json .firebaserc database.rules.json /opt/firebase/app/

# JAR RTDB pré-téléchargé à la construction : aucun egress Cloud au runtime.
# HOME de construction séparé puis supprimé : /tmp reste propre pour l'utilisateur node.
WORKDIR /opt/firebase/app
RUN HOME=/tmp/build firebase setup:emulators:database \
    && chown -R node:node /opt/firebase \
    && rm -rf /tmp/build /tmp/.config

USER node
# firebase-tools 15 requires Java 21. Keep the cached tool layer; take the
# runtime from the official Temurin image rather than adding third-party apt.
COPY --from=eclipse-temurin:21-jre-jammy /opt/java/openjdk /opt/java/openjdk21
ENV JAVA_HOME=/opt/java/openjdk21 \
    PATH=/opt/java/openjdk21/bin:${PATH}
ENV HOME=/tmp
# Répertoire courant inscriptible (tmpfs /tmp) : la CLI y écrit ses logs.
WORKDIR /tmp

ENTRYPOINT ["firebase"]
CMD ["emulators:start", "--only", "auth,database", "--project", "demo-beercall-local", "--config", "/opt/firebase/app/firebase.json", "--non-interactive"]
