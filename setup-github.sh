#!/usr/bin/env bash
# One-time setup: create the repo and push the six secrets.
# Run from this directory after `gh auth login`.
#
# Reads your OCIDs from "Config file.txt" and the keys from the .pem/.pub -
# all three are gitignored, so nothing sensitive is committed.
set -euo pipefail

REPO="${1:-oracle-free-tier-grabber}"
CONF="Config file.txt"
API_KEY="nimumeghwal7410@gmail.com-2026-08-24T03_44_18.834Z.pem"
SSH_PUB="ssh-key-2026-08-24.key.pub"

for f in "$CONF" "$API_KEY" "$SSH_PUB"; do
  [ -f "$f" ] || { echo "missing: $f" >&2; exit 1; }
done

# pull key=value out of the OCI config snippet
conf() { grep -E "^$1=" "$CONF" | head -1 | cut -d= -f2- | tr -d ' \r'; }

# public repo => unlimited Actions minutes (private is capped at 2000/month,
# which this schedule would exhaust in about two days)
gh repo create "$REPO" --public --source=. --remote=origin --push

gh secret set OCI_USER        --body "$(conf user)"
gh secret set OCI_FINGERPRINT --body "$(conf fingerprint)"
gh secret set OCI_TENANCY     --body "$(conf tenancy)"
gh secret set OCI_REGION      --body "$(conf region)"

# file contents - never printed to the terminal
gh secret set OCI_KEY     < "$API_KEY"
gh secret set SSH_PUB_KEY < "$SSH_PUB"

echo
echo "Done. Watch it with:  gh run list --workflow=grab-free-instance"
