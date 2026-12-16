#!/bin/sh
# Runs check.py in Famedly's Synapse image, with this checkout of the module. Needs Docker.
set -eu
cd "$(dirname "$0")/.."
IMAGE=registry.famedly.net/docker-oss/synapse:v1.160.0_1-mod031@sha256:843a98f56b589eac31ae4bee4db010aa4bf861f1997bc370ceab5dc423dc8ad4
docker run --rm -v "$PWD:/src:ro" --entrypoint python "$IMAGE" /src/erasure/check.py
