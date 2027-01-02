#!/bin/sh
# Run the heating-season scenario on the isolated YDB lab without dashboards.
set -eu
ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
[ "$#" -ge 1 ] && [ "$#" -le 2 ] || {
    echo "Usage: $0 OUTPUT [BASELINE_SHA]" >&2
    exit 2
}
case "$1" in /*) ;; *) echo 'output path must be absolute' >&2; exit 2;; esac
OUTPUT=$(realpath -m -- "$1")
case "$OUTPUT/" in "$ROOT/"*) echo 'output must be outside the repository' >&2; exit 2;; esac
BASELINE=$(git -C "$ROOT" rev-parse --verify "${2:-HEAD}^{commit}")
HEAD_SHA=$(git -C "$ROOT" rev-parse HEAD)
PROJECT=$(printf '%s' "$OUTPUT" | cksum | awk '{print "zontheat" $1}')
YEARS=${ZONT_LAB_YEARS:-'1 5 10'}
REPEATS=${ZONT_LAB_REPEATS:-1}
for year in $YEARS; do
    case "$year" in 1|5|10) ;; *) echo 'ZONT_LAB_YEARS accepts only 1, 5, and 10' >&2; exit 2;; esac
done
case "$REPEATS" in
    [1-9]|10) ;;
    *) echo 'ZONT_LAB_REPEATS accepts 1 through 10' >&2; exit 2;;
esac
YDB_IMAGE=ydbplatform/local-ydb@sha256:9e46fd45875551a75bcf34d0bb9ca0baa1d8763a4ccf2070af45f4467c4b7402
TEST_IMAGE=${ZONT_LAB_HEATING_IMAGE:-zont-analyzer:test-local}
LAB_IMAGE=$(docker image inspect "$TEST_IMAGE" --format '{{.Id}}')
docker image inspect "$YDB_IMAGE" >/dev/null

[ -d "$OUTPUT" ] || mkdir -m 700 -p "$OUTPUT"
[ -z "$(ls -A "$OUTPUT")" ] || { echo 'output directory must be empty' >&2; exit 2; }
chmod 700 "$OUTPUT"
umask 077
mkdir "$OUTPUT/baseline" "$OUTPUT/candidate-source"
git -C "$ROOT" archive "$BASELINE" src -o "$OUTPUT/baseline.tar"
tar -xf "$OUTPUT/baseline.tar" -C "$OUTPUT/baseline"
git -C "$ROOT" ls-files -z --cached --others --exclude-standard -- src tools deploy/ydb-lab \
    > "$OUTPUT/candidate-source-files"
tar -C "$ROOT" --null --files-from="$OUTPUT/candidate-source-files" -cf "$OUTPUT/candidate.tar"
tar -xf "$OUTPUT/candidate.tar" -C "$OUTPUT/candidate-source"
rm "$OUTPUT/baseline.tar" "$OUTPUT/candidate.tar"
(
    cd "$OUTPUT/candidate-source"
    find . -type f -print0 | sort -z | xargs -0 -r sha256sum
) > "$OUTPUT/candidate-source-sha256.txt"
CANDIDATE=$(sha256sum "$OUTPUT/candidate-source-sha256.txt" | awk '{print $1}')
COMPOSE_FILE=$OUTPUT/candidate-source/deploy/ydb-lab/compose.yaml
{
    printf 'baseline=%s\ncandidate_head=%s\ncandidate_source_sha256=%s\n' "$BASELINE" "$HEAD_SHA" "$CANDIDATE"
    printf 'test_image=%s\nydb_image=%s\nyears=%s\nrepeats=%s\n' "$LAB_IMAGE" "$YDB_IMAGE" "$YEARS" "$REPEATS"
} > "$OUTPUT/run.txt"

export LAB_IMAGE YDB_IMAGE LAB_REPO="$OUTPUT/candidate-source" LAB_OUTPUT="$OUTPUT"
export LAB_UID=$(id -u) LAB_GID=$(id -g)
# The compose file also defines optional UI services. They are never started here.
export PROMETHEUS_IMAGE=prom/prometheus:v3.5.0 GRAFANA_IMAGE=grafana/grafana:12.1.1
compose() {
    docker compose --project-name "$PROJECT" -f "$COMPOSE_FILE" "$@"
}
cleanup() {
    status=$?
    trap - EXIT
    if [ "$status" -ne 0 ]; then
        compose logs --no-color --tail 60 ydb > "$OUTPUT/failure-ydb.log" 2>&1 || true
    fi
    compose down --volumes --remove-orphans
    exit "$status"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' HUP TERM
compose up -d --pull never ydb

compose run --rm --no-deps --entrypoint python runner -c '
import time
from zont_analyzer.adapters.ydb.database import YdbConfig, YdbDatabase
deadline = time.monotonic() + 90
while True:
    try:
        db = YdbDatabase(YdbConfig("grpc://ydb:2136", "/local", "heating_readiness", True))
        try:
            assert db.execute("SELECT 1 AS ready;")[0].rows[0].ready == 1
        finally:
            db.close()
        break
    except Exception:
        if time.monotonic() >= deadline:
            raise
        time.sleep(1)
' > "$OUTPUT/readiness.log"
sh "$ROOT/deploy/assert-ydb-memory.sh" "$(compose ps -q ydb)" "$LAB_IMAGE" > "$OUTPUT/storage-mode.json"

run_case() {
    path=$1 variant=$2 source=$3
    shift 3
    timeout --kill-after=15s 30m docker compose --project-name "$PROJECT" -f "$COMPOSE_FILE" \
        run --rm --no-deps -e "PYTHONPATH=$path" --entrypoint python runner /workspace/tools/ydb_lab_heating.py \
        --output /artifacts --variant "$variant" --source-sha "$source" --years $YEARS --repeats "$REPEATS" "$@"
}
run_case /artifacts/baseline/src:/workspace/src:/workspace baseline "$BASELINE"
run_case /workspace/src:/workspace candidate "$CANDIDATE" --expect-heating
compose run --rm --no-deps --entrypoint python runner /workspace/tools/ydb_lab_heating.py \
    --output /artifacts --summarize
echo "Benchmark output: $OUTPUT"
