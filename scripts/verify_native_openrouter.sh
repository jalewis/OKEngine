#!/usr/bin/env bash
# The pin's native OpenRouter provider is upstream-owned; reject a replacement or patch drift.
# Each verified pin records the sha256 of the reviewed upstream profile and manifest.
# Usage: verify_native_openrouter.sh <hermes checkout> [<hermes tag>]
# The one-argument form is the v2026.9.14 (Hermes v0.21.3) target contract gate's call and
# verifies that pin; the image build always names its pin.
set -euo pipefail

case "$#" in
  1) HERMES_TAG="v2026.9.14" ;;
  2) HERMES_TAG="$2" ;;
  *) echo "ERROR: expected Hermes checkout and optional Hermes tag" >&2; exit 2 ;;
esac
HERMES_ROOT="$1"
PROFILE="$HERMES_ROOT/plugins/model-providers/openrouter/__init__.py"
MANIFEST="$HERMES_ROOT/plugins/model-providers/openrouter/plugin.yaml"

case "$HERMES_TAG" in
  v2026.9.14)
    # Hermes v0.21.3.
    EXPECTED_SHA256="6c31774782821e179fe9c2637538afa0d0bcd2827dc1a7dc9d68edfb9ba32174"
    EXPECTED_MANIFEST_SHA256="750ce8f956d222108c2f4eb8dc8f994c066628d16605b123fa0c3e90ffa8a226"
    ;;
  v1.0.7)
    # The v0.21.3 profile plus the fork cache-scope and OpenAI no-disable reasoning guards;
    # the manifest is unchanged.
    EXPECTED_SHA256="cd2ab32a31659782bee9064eace125f7521215045713e375c1305215adab17dc"
    EXPECTED_MANIFEST_SHA256="750ce8f956d222108c2f4eb8dc8f994c066628d16605b123fa0c3e90ffa8a226"
    ;;
  *) echo "ERROR: no verified native OpenRouter provider for Hermes tag $HERMES_TAG" >&2; exit 1 ;;
esac

if [ ! -f "$PROFILE" ] || [ ! -f "$MANIFEST" ]; then
  echo "ERROR: native $HERMES_TAG OpenRouter provider is missing" >&2
  exit 1
fi
if ! printf '%s  %s\n' "$EXPECTED_SHA256" "$PROFILE" | sha256sum -c - >/dev/null 2>&1; then
  echo "ERROR: native $HERMES_TAG OpenRouter provider drifted or was replaced" >&2
  exit 1
fi
if ! printf '%s  %s\n' "$EXPECTED_MANIFEST_SHA256" "$MANIFEST" | sha256sum -c - >/dev/null 2>&1; then
  echo "ERROR: native $HERMES_TAG OpenRouter manifest drifted or was replaced" >&2
  exit 1
fi
printf '%s\n' "native $HERMES_TAG OpenRouter provider verified"
