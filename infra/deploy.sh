#!/usr/bin/env bash
# Deploy one or more services to Cloud Run: infra/deploy.sh [service ...]   (default: every dir in services/)
# Copies shared/ and config/ into the service dir (git-ignored copies), runs pytest, then deploys to Cloud Run.
# DEPLOY_MODE=source (default): `gcloud run deploy --source` (uses Cloud Build).
# DEPLOY_MODE=docker: build the image with local docker, push to Artifact Registry, `gcloud run deploy --image`
#   (used by .github/workflows/deploy.yml: needs only Artifact Registry write + Cloud Run admin, no Cloud Build).
set -euo pipefail
cd "$(dirname "$0")/.."
export CLOUDSDK_PYTHON="${CLOUDSDK_PYTHON:-$(command -v python)}"
cfg() { python -c "import yaml; print(yaml.safe_load(open('config/settings.yaml'))['$1'])"; }
PROJECT=$(cfg project); REGION=$(cfg region); MODEL_LOCATION=$(cfg model_location)
PROJECT_NUMBER=$(gcloud projects describe "$PROJECT" --format='value(projectNumber)')
SERVICES=("$@")
if [ ${#SERVICES[@]} -eq 0 ]; then   # agents first (the orchestrator needs their URLs), then orchestrator, then ui
  for s in data-steward forecaster stock-planner transport orchestrator ui; do [ -d "services/$s" ] && SERVICES+=("$s"); done
fi
AGENTS=" data-steward forecaster stock-planner transport "

for s in "${SERVICES[@]}"; do
  dir="services/$s"
  echo "== $s: tests"
  python -m pytest "$dir" -q
  echo "== $s: deploy"
  rm -rf "$dir/shared" "$dir/config"; cp -r shared "$dir/shared"; mkdir -p "$dir/config"; cp config/settings.yaml "$dir/config/"
  host="stockpoc-$s-$PROJECT_NUMBER.$REGION.run.app"        # deterministic Cloud Run URL host
  extra=()
  # Private by default (a public UI needs run.services.setIamPolicy). Open it with: gcloud run services proxy stockpoc-ui --port 8080
  # or set UI_PUBLIC=1 if you are allowed to make it public.
  if [ "$s" = "ui" ] && [ "${UI_PUBLIC:-0}" = "1" ]; then extra+=(--allow-unauthenticated); else extra+=(--no-allow-unauthenticated); fi
  # orchestrator runs the pipeline in a background thread after answering POST /runs: CPU must stay allocated
  envs="A2A_HOST=$host,A2A_PORT=443,A2A_PROTOCOL=https,GOOGLE_GENAI_USE_VERTEXAI=true,GOOGLE_CLOUD_PROJECT=$PROJECT,GOOGLE_CLOUD_LOCATION=$MODEL_LOCATION"
  [ "$s" = "ui" ] && envs="$envs,ORCHESTRATOR_URL=https://stockpoc-orchestrator-$PROJECT_NUMBER.$REGION.run.app"
  [ "$s" = "orchestrator" ] && { extra+=(--no-cpu-throttling); envs="$envs,AGENTS_MODE=cloud_run"; }
  if [ "${DEPLOY_MODE:-source}" = "docker" ]; then
    img="$REGION-docker.pkg.dev/$PROJECT/$(cfg artifact_repo)/$s:${GITHUB_SHA:-$(date +%Y%m%d%H%M%S)}"
    docker build -t "$img" "$dir" && docker push "$img"
    src=(--image "$img")
  else
    src=(--source "$dir")
  fi
  gcloud run deploy "stockpoc-$s" "${src[@]}" --project "$PROJECT" --region "$REGION" \
    --service-account "stockpoc-$s@$PROJECT.iam.gserviceaccount.com" "${extra[@]}" \
    --set-env-vars "$envs" \
    --memory 1Gi --timeout 900 --quiet
  rm -rf "$dir/shared" "$dir/config"
  # who may call whom (Cloud Run IAM): orchestrator -> agents, ui -> orchestrator
  if [[ "$AGENTS" == *" $s "* ]]; then who="stockpoc-orchestrator"; elif [ "$s" = "orchestrator" ]; then who="stockpoc-ui"; else who=""; fi
  if [ -n "$who" ]; then
    gcloud run services add-iam-policy-binding "stockpoc-$s" --project "$PROJECT" --region "$REGION"       --member "serviceAccount:$who@$PROJECT.iam.gserviceaccount.com" --role roles/run.invoker >/dev/null       || echo "WARNING: could not grant run.invoker on stockpoc-$s to $who (needs run.admin); grant it manually"
  fi
  echo "   $(gcloud run services describe "stockpoc-$s" --project "$PROJECT" --region "$REGION" --format='value(status.url)')"
done
