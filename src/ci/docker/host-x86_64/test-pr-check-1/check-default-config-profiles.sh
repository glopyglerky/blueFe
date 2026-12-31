#!/bin/bash
# Runs bootstrap (in dry-run mode) with each default config profile to ensure they are not broken.

set -euo pipefail

config_dir="../src/bootstrap/defaults"

# This job invokes bootstrap directly, bypassing run.sh's source selection.
# The fork has no matching upstream CI artifacts for its own merge commits.
source_options=()
if [[ "${GITHUB_REPOSITORY:-}" == glopyglerky/blue[Ff]e ]]; then
    source_options=(--set llvm.download-ci-llvm=false --set rust.download-rustc=false)
fi

# Loop through each configuration file in the directory
for config_file in "$config_dir"/*.toml;
do
    # Disable CI mode, because it is not compatible with all profiles
    python3 ../x.py check --config "$config_file" --dry-run --ci=false "${source_options[@]}"
done
