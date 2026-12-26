#!/bin/bash
set -euo pipefail
umask 077
cd "${ORG_E2E_WORK:?}"
mkdir source home-pimcamp tmp-pimcamp
tar -xzf "${ORG_E2E_INPUTS:?}/source.tar.gz" -C source
echo "PimCamp offline journeys at $(cat "$ORG_E2E_INPUTS/revision")"
cd source
exec env -i PATH="$PATH" HOME="$ORG_E2E_WORK/home-pimcamp" TMPDIR="$ORG_E2E_WORK/tmp-pimcamp" \
    LANG=C.UTF-8 python3 tests/run_journeys.py </dev/null
