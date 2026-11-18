#!/usr/bin/env bash
# Fails (exit 1) if tracked files contain key-like strings, or if the git author email
# appears in docs/ (transcripts). Run before any push.
set -u
cd "$(git rev-parse --show-toplevel)"
hits=0

scan() {  # description, then git grep args
  local what=$1; shift
  local out
  out=$(git grep -nI "$@" -- . ':!scripts/secret_scan.sh' 2>/dev/null)
  if [ -n "$out" ]; then
    echo "SECRET SCAN HIT: $what"
    echo "$out" | sed 's/^/  /'
    hits=1
  fi
}

scan "Anthropic key prefix" -e 'sk-ant-'
scan "AWS access key id" -E 'AKIA[0-9A-Z]{16}'
scan "private key block" -e '-----BEGIN'
scan "generic sk- API key" -E 'sk-[A-Za-z0-9]{32,}'

email=$(git log --format=%ae | sort -u)
for e in $email $(git config user.email 2>/dev/null); do
  [ -z "$e" ] && continue
  out=$(git grep -nIiF "$e" -- docs 2>/dev/null)
  if [ -n "$out" ]; then
    echo "SECRET SCAN HIT: author email in docs/"
    echo "$out" | sed 's/^/  /'
    hits=1
  fi
done

if [ "$hits" -eq 0 ]; then echo "secret scan: clean"; fi
exit "$hits"
