#!/bin/sh
# build.sh SHA9: image nous/llama-cpp-vulkan:SHA9 from nous-eval's build and /opt/mesa-26.2, then
# export it to /srv/models/engines/llama-cpp-vulkan-SHA9.
set -eu
sha=$1; here=$(cd "$(dirname "$0")" && pwd)
build=/srv/models/.eval/builds/llama-$sha-vulkan
test -f "$build/BUILD-OK.json"
ctx=$(mktemp -d); trap 'rm -rf "$ctx"' EXIT
cp "$here/Dockerfile" "$here/llama-serve" "$ctx/"
cp -a /opt/mesa-26.2 "$ctx/mesa"
mkdir "$ctx/llama"; cp -a "$build/bin" "$build/lib" "$build/BUILD-OK.json" "$ctx/llama/"
rm -rf "$ctx/llama/lib/cmake" "$ctx/llama/lib/pkgconfig"
docker build -q -t "nous/llama-cpp-vulkan:$sha" "$ctx"
nous-serve export --local "nous/llama-cpp-vulkan:$sha"
