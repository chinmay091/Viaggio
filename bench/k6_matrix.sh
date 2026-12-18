#!/bin/sh
# Runs the k6 matrix behind BENCHMARKS.md section 3, from the repo root:
#   sh bench/k6_matrix.sh        near/, GiST vs H3
#   sh bench/k6_matrix.sh next   recommendations/next/
# Restarts bench_api first so gunicorn serves the code that is checked out.
# Each run: WARMUP=100 excluded requests, then REQUESTS=2000 measured ones.
set -e
docker compose --profile bench restart bench_api >/dev/null
until curl -sf -o /dev/null http://localhost:8010/metrics; do sleep 1; done

run() {  # strategy area radius vus
  docker compose --profile k6 run --rm -e STRATEGY="$1" -e AREA="$2" -e RADIUS="$3" -e VUS="$4" k6 2>/dev/null | grep "measured="
}

if [ "$1" = next ]; then  # sh bench/k6_matrix.sh next: GET /recommendations/next/ (BENCHMARKS.md section 5)
  for vus in 1 10; do
    for area in dense sparse; do
      docker compose --profile k6 run --rm -e ENDPOINT=next -e AREA="$area" -e RADIUS=2000 -e VUS="$vus" k6 2>/dev/null | grep "measured="
    done
  done
  exit 0
fi

for radius in 1000 25000; do
  for vus in 1 10; do
    [ "$radius" = 25000 ] && [ "$vus" = 1 ] && continue
    for area in dense sparse; do
      for strategy in gist h3; do
        run "$strategy" "$area" "$radius" "$vus"
      done
    done
  done
done
