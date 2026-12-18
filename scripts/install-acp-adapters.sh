#!/bin/sh
# ACP 채팅 어댑터(claude-agent-acp, codex-acp)를 acp/package.json의 고정 버전으로 설치한다.
#   scripts/install-acp-adapters.sh [설치 폴더]
# 설치 폴더를 주지 않으면 이 인스턴스의 <stateDir>/acp-adapters에 둔다. 데몬은 그 아래
# node_modules/.bin을 읽는다(다른 곳에 두었으면 SESSIONHOLIC_ACP_ADAPTERS로 알려 준다).
set -eu
here=$(cd "$(dirname "$0")/.." && pwd)
target=${1:-}
if [ -z "$target" ]; then
  target=$(cd "$here" && python3 -I -c 'import sys; sys.path.insert(0, "."); import instance; print(instance.path("stateDir") / "acp-adapters")')
fi
npm=$(command -v npm || true)
[ -n "$npm" ] || { [ -x /opt/homebrew/bin/npm ] && npm=/opt/homebrew/bin/npm; } || true
if [ -z "$npm" ]; then
  echo "npm을 찾지 못했습니다. Node.js를 먼저 설치해 주세요." >&2
  exit 1
fi
mkdir -p "$target"
chmod 700 "$target"
cp "$here/acp/package.json" "$target/package.json"
cd "$target"
"$npm" install --omit=dev --no-audit --no-fund --save-exact
for name in claude-agent-acp codex-acp; do
  [ -e "node_modules/.bin/$name" ] || { echo "$name 설치를 확인하지 못했습니다." >&2; exit 1; }
done
echo "설치했습니다: $target/node_modules/.bin"
