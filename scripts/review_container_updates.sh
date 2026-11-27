#!/bin/bash
# Resolve updated container digests, verify them, and run the repo's
# supply-chain and container-hardening checks before deployment.
#
# Promotion and the runtime container tests use the host's Podman; the policy
# and static checks read files with rg, which only the toolbox carries, so
# they run there.

set -euo pipefail

REPO_ROOT=$(cd "$(dirname "$0")/.." && pwd)
cd "$REPO_ROOT"

python3 scripts/promote_artifacts.py --write "$@"
./scripts/toolbox.sh bash scripts/test_supply_chain_policy.sh
./scripts/toolbox.sh bash scripts/test_container_security.sh static
./scripts/run-runtime-container-tests.sh
