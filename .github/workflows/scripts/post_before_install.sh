# shellcheck shell=bash
# Sourced by before_install.sh once it has written the scenario definition.
#
# Pins the images the scenario uses by digest, then applies the job's pulpcore choice:
#   PULPCORE_BRANCH  a release branch such as 3.118: install its newest patch release.
#                    Only for TEST=pulp, the scenario that installs upper bounds.
#   PULPCORE_REF     a git ref of pulp/pulpcore to install instead of a release.

SCENARIO=.ci/ansible/vars/main.yaml

pin_image() {
  sed -i "s#\"$1\"#\"$2\"#" "$SCENARIO"
}

pin_image "ghcr.io/pulp/pulp-ci-centos10:latest" \
  "ghcr.io/pulp/pulp-ci-centos10@sha256:cbdb998785ed3b6a6b26ad3f4c066b9d9f5c78c0e881cde182872e7cfa2aafe2" # tag=latest
pin_image "rustfs/rustfs" \
  "rustfs/rustfs@sha256:69bd3c4d8d79b74723bfd68c9fbd9085155d4d4b44a5a136d87502f3075cc68c" # tag=1.0.7
pin_image "mcr.microsoft.com/azure-storage/azurite" \
  "mcr.microsoft.com/azure-storage/azurite@sha256:c26024d62bf4a5b88a40968afd217234c00e1fc9a4790dc6105d1ca7979f6eec" # tag=3.38.0

# A template update that renames an image would otherwise drop its pin silently.
if grep -E '^ +(ci_base|image): "' "$SCENARIO" | grep -vE '@sha256:|"pulp:ci_build"'; then
  echo "::error::the images above are not pinned in post_before_install.sh"
  exit 1
fi

if [[ -n "${PULPCORE_BRANCH:-}" ]]; then
  sed -i "s/^pulpcore~=.*/pulpcore~=${PULPCORE_BRANCH}.0/" upperbounds_constraints.txt
  grep -qx "pulpcore~=${PULPCORE_BRANCH}.0" upperbounds_constraints.txt
fi

if [[ -n "${PULPCORE_REF:-}" ]]; then
  sed -i "s#^  source: \"\(.*\)\"#  source: \"\1 pulpcore@git+https://github.com/pulp/pulpcore@${PULPCORE_REF}\"#" "$SCENARIO"
  grep -q "pulpcore@git+" "$SCENARIO"
fi
