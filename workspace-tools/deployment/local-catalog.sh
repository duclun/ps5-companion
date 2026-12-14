#!/bin/sh
# Installed entry point for the independent local catalog (Phase 2A).
# Lives at the deployment root, next to workspace-tools/ and the
# persistent catalog-state/ directory. Override the state location
# with PS5_LOCAL_CATALOG_ROOT.
HERE=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
exec python3 "$HERE/workspace-tools/scripts/ps5_local_catalog.py" \
    --root "${PS5_LOCAL_CATALOG_ROOT:-$HERE/catalog-state}" "$@"
