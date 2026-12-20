#!/usr/bin/env bash
set -euo pipefail
package=$(cd "$1" && pwd)
test -s "$package/NOTICE.md"
test -x "$package/whatsapp-bridge"
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
cd "$work"
python -m zipfile -e "$package/whatsapp-source.zip" .
test -s vendor/go.mau.fi/libsignal/LICENSE
test -s vendor/go.mau.fi/whatsmeow/LICENSE
export CGO_ENABLED=0 GOTOOLCHAIN=local GOWORK=off GOPROXY=off
go build -mod=vendor -buildvcs=false -trimpath -ldflags="-s -w" -o whatsapp-bridge .
cmp whatsapp-bridge "$package/whatsapp-bridge"
python - "$package/whatsapp-bridge" <<'PY'
import json
import subprocess
import sys

request = json.dumps(dict(version=1, id=1, generation=1, permission=0,
    payload=dict(kind="start", mode="personal", account="offline", revision=0))).encode()
result = subprocess.run([sys.argv[1]], input=len(request).to_bytes(4) + request,
    env={"GOMAXPROCS":"1","GOMEMLIMIT":"32MiB","GOTRACEBACK":"none"},
    capture_output=True, timeout=10, check=True)
assert not result.stderr
assert int.from_bytes(result.stdout[:4]) == len(result.stdout) - 4
payload = json.loads(result.stdout[4:])["payload"]
assert payload == {"kind":"status","state":"disconnected","capabilities":["restore","scope","chat","contacts"]}
PY
