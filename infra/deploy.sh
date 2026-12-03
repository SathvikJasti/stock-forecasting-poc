#!/usr/bin/env bash
# Deploy one or more services to Cloud Run: infra/deploy.sh [service ...]   (default: every dir in services/)
# Copies shared/ and the whole config/ dir into the service dir (git-ignored copies), runs pytest, then deploys to Cloud Run.
# Per-service Cloud Run settings (memory, timeout, min/max instances, cpu boost/throttling) come from config/services/<s>.yaml `service.deploy`.
# DEPLOY_MODE=source (default): `gcloud run deploy --source` (uses Cloud Build).
# DEPLOY_MODE=docker: build the image with local docker, push to Artifact Registry, `gcloud run deploy --image`
#   (used by .github/workflows/deploy.yml: needs only Artifact Registry write + Cloud Run admin, no Cloud Build).
set -euo pipefail
cd "$(dirname "$0")/.."
export CLOUDSDK_PYTHON="${CLOUDSDK_PYTHON:-$(command -v python)}"
cfg() { python -c "import yaml; print(yaml.safe_load(open('config/base.yaml'))['$1'])"; }
# scfg <service> <key>: value of service.deploy.<key> in config/services/<service>.yaml (booleans as true/false)
scfg() { python -c "import yaml; v=yaml.safe_load(open('config/services/$1.yaml'))['service']['deploy']['$2']; print(str(v).lower() if isinstance(v, bool) else v)"; }
# scfg_opt <service> <key>: like scfg but prints nothing when the key is absent or null (optional keys, e.g. max_instances)
scfg_opt() { python -c "import yaml; v=(yaml.safe_load(open('config/services/$1.yaml'))['service']['deploy']).get('$2'); print('' if v is None else v)"; }
# svc_url <service>: Cloud Run URL from cloud_run_url_pattern (same code the services use)
svc_url() { PYTHONPATH=. python -c "from shared.config import agent_url; print(agent_url('$1'))"; }
PREFIX=$(cfg service_prefix); PROJECT=$(cfg project); REGION=$(cfg region); MODEL_LOCATION=$(cfg model_location)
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
  rm -rf "$dir/shared" "$dir/config"; cp -r shared "$dir/shared"; cp -r config "$dir/config"
  host=$(svc_url "$s"); host="${host#https://}"             # deterministic Cloud Run URL host
  extra=()
  # Private by default (a public UI needs run.services.setIamPolicy). Open it with: gcloud run services proxy ${PREFIX}ui --port 8080
  # or set UI_PUBLIC=1 if you are allowed to make it public.
  if [ "$s" = "ui" ] && [ "${UI_PUBLIC:-0}" = "1" ]; then extra+=(--allow-unauthenticated); else extra+=(--no-allow-unauthenticated); fi
  # orchestrator runs the pipeline in a background thread after answering POST /runs: its deploy.cpu_throttling is false
  # (CPU must stay allocated). SERVICE_NAME and STOCKPOC_CONFIG are set in each service's Dockerfile.
  envs="A2A_HOST=$host,A2A_PORT=443,A2A_PROTOCOL=https,GOOGLE_GENAI_USE_VERTEXAI=true,GOOGLE_CLOUD_PROJECT=$PROJECT,GOOGLE_CLOUD_LOCATION=$MODEL_LOCATION"
  [ "$s" = "ui" ] && envs="$envs,ORCHESTRATOR_URL=$(svc_url orchestrator)"
  [ "$s" = "orchestrator" ] && envs="$envs,AGENTS_MODE=cloud_run"
  [ "$(scfg "$s" cpu_throttling)" = "false" ] && extra+=(--no-cpu-throttling)
  maxi=$(scfg_opt "$s" max_instances); [ -n "$maxi" ] && extra+=(--max-instances "$maxi")
  if [ "$(scfg "$s" cpu_boost)" = "true" ]; then extra+=(--cpu-boost); else extra+=(--no-cpu-boost); fi
  if [ "${DEPLOY_MODE:-source}" = "docker" ]; then
    img="$REGION-docker.pkg.dev/$PROJECT/$(cfg artifact_repo)/$s:${GITHUB_SHA:-$(date +%Y%m%d%H%M%S)}"
    docker build -t "$img" "$dir" && docker push "$img"
    src=(--image "$img")
  else
    src=(--source "$dir")
  fi
  gcloud run deploy "$PREFIX$s" "${src[@]}" --project "$PROJECT" --region "$REGION" \
    --service-account "$PREFIX$s@$PROJECT.iam.gserviceaccount.com" "${extra[@]}" \
    --set-env-vars "$envs" \
    --memory "$(scfg "$s" memory)" --timeout "$(scfg "$s" timeout)" \
    --min-instances "$(scfg "$s" min_instances)" --quiet
  rm -rf "$dir/shared" "$dir/config"
  # who may call whom (Cloud Run IAM): orchestrator -> agents, ui -> orchestrator
  if [[ "$AGENTS" == *" $s "* ]]; then who="${PREFIX}orchestrator"; elif [ "$s" = "orchestrator" ]; then who="${PREFIX}ui"; else who=""; fi
  if [ -n "$who" ]; then
    gcloud run services add-iam-policy-binding "$PREFIX$s" --project "$PROJECT" --region "$REGION"       --member "serviceAccount:$who@$PROJECT.iam.gserviceaccount.com" --role roles/run.invoker >/dev/null       || echo "WARNING: could not grant run.invoker on $PREFIX$s to $who (needs run.admin); grant it manually"
  fi
  echo "   $(gcloud run services describe "$PREFIX$s" --project "$PROJECT" --region "$REGION" --format='value(status.url)')"
done
