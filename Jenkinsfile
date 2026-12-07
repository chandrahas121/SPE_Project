// LoopServe CI/CD.
//
//   GitHub push --webhook--> Guard -> Test -> Build -> Scan -> Push (Docker Hub)
//     -> Deploy (loopserve-bot bumps deploy/env/local/values.yaml; Argo CD syncs it) -> Verify
//
// Runs on the containerized Jenkins in infra/jenkins (JCasC) and builds with the host's Docker daemon.
// Helper logic lives in scripts/ (ci_guard, bump_image_tag, verify_deploy) and is unit-tested.
pipeline {
  agent any

  options {
    disableConcurrentBuilds()
    timestamps()
    timeout(time: 60, unit: 'MINUTES')
    buildDiscarder(logRotator(numToKeepStr: '30'))
  }

  triggers {
    githubPush()
  }

  parameters {
    booleanParam(name: 'FORCE_BUILD', defaultValue: false,
                 description: 'Build even if the guard would skip (bot commit, [skip ci], docs/deploy-only change).')
  }

  environment {
    IMAGE = 'codetuscan/loopserve-api'
    VALUES_FILE = 'deploy/env/local/values.yaml'
    // The kind node on the "kind" Docker network; its port 80 is the Traefik ingress.
    APP_URL = 'http://loopserve-control-plane'
    // The stable host reaches only the promoted version: it shows the new build once the canary has
    // passed every analysis step, never while the canary is still taking a share of the traffic.
    APP_HOST = 'stable.loopserve.localhost'
    TRIVY_IMAGE = 'aquasec/trivy:0.76.2'
    // Registry login lives only for this build, in the workspace's temp dir.
    DOCKER_CONFIG = "${WORKSPACE}@tmp/docker"
    // Stream the helper scripts' progress lines live instead of all at once when they exit.
    PYTHONUNBUFFERED = '1'
  }

  stages {
    stage('Guard') {
      steps {
        script {
          def verdict = sh(returnStdout: true, script: '''
            python3 -m scripts.ci_guard --from "${GIT_PREVIOUS_SUCCESSFUL_COMMIT:-}" --to "${GIT_COMMIT}"
          ''').trim()
          echo "Guard: ${verdict}"
          env.SKIP = (verdict.startsWith('skip') && !params.FORCE_BUILD) ? 'true' : 'false'
          env.TAG = sh(returnStdout: true, script: 'git rev-parse --short=7 HEAD').trim()
          def version = sh(returnStdout: true, script: '''
            python3 -c "import tomllib; print(tomllib.load(open('pyproject.toml', 'rb'))['project']['version'])"
          ''').trim()
          env.APP_VERSION = "${version}-${env.TAG}"
          if (env.SKIP == 'true') {
            currentBuild.result = 'NOT_BUILT'
            currentBuild.description = verdict
          } else {
            currentBuild.description = env.APP_VERSION
          }
        }
      }
    }

    stage('Test') {
      when { environment name: 'SKIP', value: 'false' }
      steps {
        // ruff + pytest (unit, fuzz, security, contract, chart, CI-script tests) + 95% coverage floor
        sh 'docker build --target test -t loopserve-api:test-${TAG} .'
      }
    }

    stage('Build') {
      when { environment name: 'SKIP', value: 'false' }
      steps {
        sh 'docker build --target runtime --build-arg APP_VERSION=${APP_VERSION} -t ${IMAGE}:${TAG} .'
      }
    }

    stage('Scan') {
      when { environment name: 'SKIP', value: 'false' }
      steps {
        sh '''
          trivy() {
            docker run --rm -v /var/run/docker.sock:/var/run/docker.sock \
              -v loopserve-trivy-cache:/root/.cache/ "$TRIVY_IMAGE" image --scanners vuln --no-progress "$@"
          }
          # Report HIGH and CRITICAL; fail only on CRITICAL findings that have a fix available.
          trivy --severity HIGH,CRITICAL --exit-code 0 "$IMAGE:$TAG"
          trivy --severity CRITICAL --ignore-unfixed --exit-code 1 --quiet "$IMAGE:$TAG"
        '''
      }
    }

    stage('Push') {
      when { environment name: 'SKIP', value: 'false' }
      steps {
        withCredentials([usernamePassword(credentialsId: 'dockerhub',
                                          usernameVariable: 'DH_USER', passwordVariable: 'DH_TOKEN')]) {
          sh 'mkdir -p "$DOCKER_CONFIG" && echo "$DH_TOKEN" | docker login -u "$DH_USER" --password-stdin'
        }
        sh 'docker push ${IMAGE}:${TAG}'
      }
    }

    stage('Deploy (GitOps)') {
      when { environment name: 'SKIP', value: 'false' }
      steps {
        withCredentials([gitUsernamePassword(credentialsId: 'github-bot', gitToolName: 'Default')]) {
          sh '''
            set -e
            git config user.name loopserve-bot
            git config user.email loopserve-bot@users.noreply.github.com
            # Commit on top of the latest main; retry if someone pushed in between.
            for attempt in 1 2 3; do
              git fetch -q origin main
              git checkout -q -B gitops-deploy origin/main
              python3 -m scripts.bump_image_tag "$VALUES_FILE" "$TAG"
              if git diff --quiet -- "$VALUES_FILE"; then
                echo "values already point at $TAG"; exit 0
              fi
              git commit -q -m "deploy: api $TAG [skip ci]" -- "$VALUES_FILE"
              if git push -q origin HEAD:main; then
                echo "pushed deploy commit $(git rev-parse --short HEAD)"; exit 0
              fi
              echo "push rejected (attempt $attempt), retrying"; sleep 5
            done
            exit 1
          '''
        }
      }
    }

    stage('Verify') {
      when { environment name: 'SKIP', value: 'false' }
      steps {
        // Argo CD polls Git (~1 min), then the canary runs: 20% → golden + SLO analysis → 50% → pause →
        // SLO analysis → promoted (~5 min). If an analysis fails, Rollouts aborts, stable never changes,
        // and this stage times out and fails the build.
        sh 'python3 -m scripts.verify_deploy --url "$APP_URL" --host "$APP_HOST" --expect-version "$APP_VERSION" --timeout 900'
      }
    }
  }

  post {
    always {
      sh '''
        docker logout >/dev/null 2>&1 || true
        rm -rf "$DOCKER_CONFIG"
        docker image rm "loopserve-api:test-$TAG" >/dev/null 2>&1 || true
      '''
    }
  }
}
