# LoopServe Jenkins: Jenkins LTS + plugins + JCasC, with the Docker CLI talking to the host daemon.
# Built and started by infra/jenkins/docker-compose.yml; see infra/README.md.
FROM docker:29.10.1-cli AS docker-cli

FROM jenkins/jenkins:2.580.3-lts-jdk21

USER root
# python3 runs the pipeline's helper scripts (scripts/ci_guard.py, bump_image_tag.py, verify_deploy.py).
RUN apt-get update \
    && apt-get install -y --no-install-recommends python3 \
    && rm -rf /var/lib/apt/lists/*
# Docker CLI + buildx (the Dockerfiles use BuildKit syntax). The daemon is the host's, via the socket.
COPY --from=docker-cli /usr/local/bin/docker /usr/local/bin/docker
COPY --from=docker-cli /usr/local/libexec/docker/cli-plugins/docker-buildx /usr/local/libexec/docker/cli-plugins/docker-buildx
USER jenkins

COPY --chown=jenkins:jenkins plugins.txt /usr/share/jenkins/ref/plugins.txt
RUN jenkins-plugin-cli --plugin-file /usr/share/jenkins/ref/plugins.txt

# Outside /usr/share/jenkins/ref, so a rebuilt image always applies the current config.
COPY casc.yaml /usr/share/jenkins/casc.yaml
ENV CASC_JENKINS_CONFIG=/usr/share/jenkins/casc.yaml \
    JAVA_OPTS="-Djenkins.install.runSetupWizard=false -Xmx768m"
