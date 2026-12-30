#!/usr/bin/env bash
# Optional trusted compiler and language images used in integration tests.
set -euo pipefail
cd "$(dirname "$0")/.."
declare -A digests=(
  [python-plain]=2dafa4c95926379dcc636436837cce19e084c7c42cf65f141e011529febca06e # 3.13-alpine
  [node]=deb5d6677935319519001805859a80efb24b45a7e9e291f574809f3b938eba6f   # 24-alpine
  [golang]=4d2cf55d41880773be5cf6ad35fbdd53d3555d44e476a7892594482eac973bbe # 1.26-alpine
  [gcc]=3a120d6c620cdd4d7d7a1e431383f78b33ceba3750b181343309219504f12bab    # 15
  [debian]=faa19aad47c2bab02ff384beff2e98af8a452d6a089015a639b502e123d48979 # trixie-slim
  [rust]=5766cab9a1e65b8749b2b5df663ded4c67827990eb0e0a6130e8a11e8d9302bc # slim-trixie
  [java]=e23541eb10f74f5f3257d73987eb76e38f1cc0227fb375b63b46a3b0fa1232ee # eclipse-temurin 25-jdk-noble
  [ruby]=19231b7a46733703234528faf3bb63d2baf74f7e8a65fc129f6cc1c7769401fe # alpine
  [postgres]=8b91ad9fee480dd9c050dd82285299bd6922db2a7cf19afb00fdb936ec561ce5 # 18-alpine
  [nginx]=25a0ee122bb000ec1286aa01f6dd34c8e01fb1a2c730e723398c513093cdc2c8 # alpine
  [redis]=7c001f908c1ff6b7cb87fabf75dce17abea4de0f4a4a1e26d94a43a7c2a4ddb2 # 8-alpine
)
missing=0
if [[ ${1:-} == --missing ]]; then missing=1; shift; fi
if ! (( $# )); then set -- python node golang gcc debian rust java ruby; fi
for name; do
    if (( missing )) && [[ -s build/$name.sqfs ]]; then continue; fi
    case "$name" in
        # The guest compiles its standard library. This needs a built Bloodbox.
        python) make build/python.sqfs; continue ;;
        python-plain) repo=python ;;
        node|golang|gcc|debian|rust|ruby|postgres|nginx|redis) repo=$name ;;
        java) repo=eclipse-temurin ;;
        *) echo "unknown dev image" >&2; exit 2 ;;
    esac
    scripts/oci.sh "$name" "docker.io/library/$repo@sha256:${digests[$name]}"
done
