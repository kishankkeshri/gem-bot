#!/usr/bin/env bash
# Apply every migration to a throwaway Supabase Postgres in Docker and run the schema test.
# Opens no port and keeps no data, so it can't touch another local Supabase project.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
IMAGE="${IMAGE:-public.ecr.aws/supabase/postgres:17.6.1.134}"
C=$(docker run -d --rm --memory 1g -e POSTGRES_PASSWORD=throwaway "$IMAGE")
trap 'docker stop -t 1 "$C" >/dev/null' EXIT
run() { docker exec -i -e PGPASSWORD=throwaway "$C" psql -qX -v ON_ERROR_STOP=1 -U postgres -h 127.0.0.1 -d postgres "$@"; }
ready=
for _ in $(seq 180); do  # TCP answers only once the image's own setup is finished
  if run -c 'select 1' >/dev/null 2>&1; then ready=1; break; fi
  sleep 0.5
done
[[ -n "$ready" ]] || { echo "Postgres did not start" >&2; docker logs --tail 20 "$C" >&2; exit 1; }
for f in supabase/migrations/*.sql; do echo "apply $f"; run < "$f"; done
run < tests/pipeline_schema.sql
