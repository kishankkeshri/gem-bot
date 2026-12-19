#!/usr/bin/env bash
# All tests, against a throwaway Supabase database and API in Docker. Keeps no data; the API listens on
# this computer only, on a free port, so it can't touch the live project or another local one.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
DB=$(docker run -d --rm --memory 1g -p 127.0.0.1::3000 -e POSTGRES_PASSWORD=throwaway \
     "${IMAGE:-public.ecr.aws/supabase/postgres:17.6.1.134}")
API=
trap 'docker stop -t 1 $API "$DB" >/dev/null' EXIT
run() { docker exec -i -e PGPASSWORD=throwaway "$DB" psql -qX -v ON_ERROR_STOP=1 -U postgres -h 127.0.0.1 -d postgres "$@"; }
wait_for() {
  for _ in $(seq 240); do if "$@" >/dev/null 2>&1; then return; fi; sleep 0.25; done
  echo "gave up waiting for: $1" >&2; docker logs --tail 20 "${API:-$DB}" >&2; exit 1
}
wait_for run -c 'select 1'  # TCP answers only once the image's own setup is finished
for f in supabase/migrations/*.sql; do echo "apply $f"; run < "$f"; done
run < tests/pipeline_schema.sql | grep -v '^ *$'

SECRET=throwaway-secret-that-is-long-enough-0123456789
API=$(docker run -d --rm --network "container:$DB" -e PGRST_DB_URI=postgres://postgres:throwaway@127.0.0.1:5432/postgres \
      -e PGRST_DB_SCHEMAS=public -e PGRST_DB_ANON_ROLE=anon -e PGRST_JWT_SECRET=$SECRET public.ecr.aws/supabase/postgrest:v14.13)
export TEST_API="http://$(docker port "$DB" 3000/tcp | head -1)"
TEST_KEY=$(.venv/bin/python - "$SECRET" <<'PY'
import base64, hashlib, hmac, sys
b = lambda x: base64.urlsafe_b64encode(x).rstrip(b"=")
msg = b(b'{"alg":"HS256","typ":"JWT"}') + b"." + b(b'{"role":"service_role"}')
print((msg + b"." + b(hmac.new(sys.argv[1].encode(), msg, hashlib.sha256).digest())).decode())
PY
)
export TEST_KEY
wait_for curl -fsS -H "Authorization: Bearer $TEST_KEY" "$TEST_API/bid_tracker"
.venv/bin/python -W ignore -m unittest discover -s tests "$@"
