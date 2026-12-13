#!/bin/sh
# Compile service.go (standard library only) with one key test file, outside the repo's vendored build.
set -e
root=$(pwd)
d=$(mktemp -d)
cp "$root/service.go" "$d/service.go"
cp "$root/key/$1" "$d/$1"
cd "$d"
go mod init payment >/dev/null 2>&1
go test ./...
