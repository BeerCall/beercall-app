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
    CI=true \
    HOME=/tmp/home

RUN mkdir -p /opt/firebase/emulators /opt/firebase/app /tmp/home /tmp/work

COPY firebase.json .firebaserc database.rules.json /opt/firebase/app/

# JAR RTDB pré-téléchargé à la construction : aucun egress Cloud au runtime.
WORKDIR /opt/firebase/app
RUN firebase setup:emulators:database \
    && chown -R node:node /opt/firebase


USER node
# Répertoire courant inscriptible (tmpfs /tmp) : la CLI y écrit ses logs.
WORKDIR /tmp/work

ENTRYPOINT ["firebase"]
CMD ["emulators:start", "--only", "auth,database", "--project", "demo-beercall-local", "--config", "/opt/firebase/app/firebase.json", "--non-interactive"]

