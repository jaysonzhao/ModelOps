#!/bin/sh
set -eu
umask 077

source_ref="${INTERNAL_MODELCAR_REF:?missing internal image reference}"
source_digest="${INTERNAL_MODELCAR_DIGEST:?missing internal image digest}"
model_name="${MODEL_NAME:?missing model name}"
model_version="${MODEL_VERSION:?missing model version}"
repository_file=/var/run/modelcar-publishing/repository
auth_file=/var/run/modelcar-export-auth/.dockerconfigjson
registry_ca=/var/run/modelops-registry-ca/service-ca.crt

case "$source_digest" in
  sha256:*) ;;
  *) echo "Internal ModelCar digest is not sha256." >&2; exit 1 ;;
esac
printf '%s' "$source_digest" | grep -Eq '^sha256:[0-9a-f]{64}$' || {
  echo "Internal ModelCar digest is malformed." >&2; exit 1;
}
[ "$source_ref" = "${source_ref%@*}@$source_digest" ] || {
  echo "Internal ModelCar reference does not match the reported digest." >&2; exit 1;
}
printf '%s' "$model_name" | grep -Eq '^[a-z0-9]([-a-z0-9]*[a-z0-9])?$' || {
  echo "Model name is not a valid registry path component." >&2; exit 1;
}
printf '%s' "$model_version" | grep -Eq '^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$' || {
  echo "Model version is not a valid OCI tag." >&2; exit 1;
}
[ -s "$repository_file" ] || {
  echo "ModelCar publication is not configured: ConfigMap modelcar-publishing must contain key repository." >&2
  exit 1
}
[ -s "$auth_file" ] || {
  echo "ModelCar publication credential is missing: Secret must contain .dockerconfigjson." >&2
  exit 1
}

base_repository="$(tr -d '\r\n' < "$repository_file")"
printf '%s' "$base_repository" | grep -Eq '^[a-z0-9.-]+(:[0-9]+)?(/[a-z0-9._-]+)+$' || {
  echo "Configured publication repository is invalid; use a registry/repository path without tag or digest." >&2
  exit 1
}
destination_repository="$base_repository/$model_name"
versioned_ref="$destination_repository:$model_version"
digest_tag="sha256-${source_digest#sha256:}"
digest_ref="$destination_repository:$digest_tag"

tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT INT TERM
registry="$INTERNAL_REGISTRY"
token="$(cat /var/run/secrets/kubernetes.io/serviceaccount/token)"
printf '%s' "$token" | skopeo login --authfile "$tmp/internal-auth.json" \
  --username openshift --password-stdin "$registry" >/dev/null

mkdir -p "$tmp/certs/$registry"
if [ -s "$registry_ca" ]; then
  cp "$registry_ca" "$tmp/certs/$registry/ca.crt"
fi

verify_manifest() {
  ref="$1"
  outfile="$2"
  errfile="$3"
  auth="$4"
  certdir="$5"
  if skopeo inspect --raw --authfile "$auth" --cert-dir "$certdir" "docker://$ref" > "$outfile" 2> "$errfile"; then
    actual="sha256:$(sha256sum "$outfile" | cut -d ' ' -f 1)"
    [ "$actual" = "$source_digest" ] || {
      echo "Registry manifest at $ref has digest $actual; expected $source_digest." >&2
      exit 1
    }
    return 0
  fi
  # A not-yet-published Quay repository or tag can be reported as NAME_UNKNOWN
  # instead of MANIFEST_UNKNOWN. Treat those registry not-found responses as
  # absent so the subsequent copy can create/publish the requested tag. Keep
  # authentication and transport errors fatal.
  if grep -qiE 'manifest unknown|MANIFEST_UNKNOWN|name unknown|NAME_UNKNOWN|repository not found' "$errfile"; then
    return 1
  fi
  detail="$(head -n 1 "$errfile" | cut -c1-400)"
  echo "Registry could not confirm whether $ref exists; check repository and credentials. ${detail}" >&2
  exit 1
}

mkdir -p "$tmp/certs"
if verify_manifest "$source_ref" "$tmp/source.manifest" "$tmp/source.err" \
  "$tmp/internal-auth.json" "$tmp/certs"; then
  :
else
  echo "Internal ModelCar manifest is not readable from the cluster registry." >&2
  exit 1
fi

if verify_manifest "$versioned_ref" "$tmp/version.manifest" "$tmp/version.err" "$auth_file" "$tmp/certs"; then
  echo "Quay tag $versioned_ref already points to the verified digest."
else
  skopeo copy --all --preserve-digests \
    --src-authfile "$tmp/internal-auth.json" --dest-authfile "$auth_file" \
    --src-cert-dir "$tmp/certs" --dest-cert-dir "$tmp/certs" \
    --digestfile "$tmp/copied.digest" "docker://$source_ref" "docker://$versioned_ref"
  [ "$(cat "$tmp/copied.digest")" = "$source_digest" ] || {
    echo "Version-tag upload changed the manifest digest." >&2; exit 1;
  }
  verify_manifest "$versioned_ref" "$tmp/version.manifest" "$tmp/version.err" "$auth_file" "$tmp/certs"
fi

if verify_manifest "$digest_ref" "$tmp/digest.manifest" "$tmp/digest.err" "$auth_file" "$tmp/certs"; then
  echo "Quay content tag $digest_ref already points to the verified digest."
else
  skopeo copy --all --preserve-digests \
    --src-authfile "$tmp/internal-auth.json" --dest-authfile "$auth_file" \
    --src-cert-dir "$tmp/certs" --dest-cert-dir "$tmp/certs" \
    --digestfile "$tmp/copied-digest-tag.digest" "docker://$source_ref" "docker://$digest_ref"
  [ "$(cat "$tmp/copied-digest-tag.digest")" = "$source_digest" ] || {
    echo "Content-addressed tag upload changed the manifest digest." >&2; exit 1;
  }
  verify_manifest "$digest_ref" "$tmp/digest.manifest" "$tmp/digest.err" "$auth_file" "$tmp/certs"
fi

published_ref="$destination_repository@$source_digest"
printf '%s' "$published_ref" > "${PUBLISHED_REF_RESULT:?missing result path}"
printf '%s' "$source_digest" > "${PUBLISHED_DIGEST_RESULT:?missing result path}"
printf '%s' "$versioned_ref" > "${PUBLISHED_TAG_RESULT:?missing result path}"
printf '%s\n' '{"schema":"modelops-modelcar-publication/1","status":"verified","digest":"'"$source_digest"'","tag":"'"$versioned_ref"'","ref":"'"$published_ref"'"}' \
  > "${SHARED_WORKSPACE:?missing workspace}/published-modelcar.json"
echo "Verified ModelCar publication to $versioned_ref and digest-qualified ref $published_ref."
