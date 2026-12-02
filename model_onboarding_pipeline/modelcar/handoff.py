#!/usr/bin/env python3
"""Write a non-secret, checksummed handoff for automatic promotion."""
import hashlib
import json
import os
from pathlib import Path
import re
import ssl
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

API = 'https://kubernetes.default.svc'
SA = Path('/var/run/secrets/kubernetes.io/serviceaccount')
TOKEN = (SA / 'token').read_text(encoding='utf-8').strip()
TLS = ssl.create_default_context(cafile=str(SA / 'ca.crt'))


def api(method, path, body=None):
    data = None if body is None else json.dumps(body, separators=(',', ':')).encode()
    req = Request(API + path, data=data, method=method, headers={
        'Authorization': 'Bearer ' + TOKEN,
        'Content-Type': 'application/json',
        'Accept': 'application/json',
    })
    try:
        with urlopen(req, context=TLS, timeout=20) as response:
            raw = response.read()
            return response.status, json.loads(raw) if raw else {}
    except HTTPError as exc:
        raw = exc.read()
        try:
            return exc.code, json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            return exc.code, {}
    except (URLError, TimeoutError) as exc:
        raise RuntimeError('Kubernetes API request failed: ' + type(exc).__name__) from exc


def write_result(env_name, value):
    Path(os.environ[env_name]).write_text(value, encoding='utf-8')


def main():
    uid = os.environ['INTAKE_UID']
    if not re.fullmatch(r'[a-f0-9-]{36}', uid):
        raise RuntimeError('Invalid intake UID')
    digest = os.environ['PUBLISHED_DIGEST']
    image = os.environ['PUBLISHED_REF']
    if not re.fullmatch(r'sha256:[0-9a-f]{64}', digest) or not image.endswith('@' + digest):
        raise RuntimeError('Published ModelCar reference is not digest-qualified')
    names = json.loads(os.environ['PROMOTION_PARAM_NAMES'])
    params = {}
    for name in names:
        env_name = 'PROMO_' + re.sub(r'[^A-Z0-9]+', '_', name.upper()).strip('_')
        value = os.environ.get(env_name)
        if value is None:
            raise RuntimeError('Missing promotion parameter ' + name)
        params[name] = value
    params['modelcar-image'] = image
    if params.get('values-content'):
        raise RuntimeError('Raw Helm values are forbidden in a promotion handoff')
    if not params.get('values-content-secret-name'):
        raise RuntimeError('Promotion handoff lacks the Helm values Secret name')
    workspace = {
        'claimName': os.environ['WORKSPACE_CLAIM_NAME'],
        'subPath': 'requests/' + uid,
    }
    source_path = Path(os.environ['SHARED_WORKSPACE']) / 'modelcar-source.json'
    source = json.loads(source_path.read_text(encoding='utf-8')) if source_path.is_file() else {}
    payload = {
        'schema': 'modelops-promotion-handoff/1',
        'logical_intake_uid': uid,
        'publishing_run_uid': uid,
        'model_name': os.environ['MODEL_NAME'],
        'model_version': os.environ['MODEL_VERSION'],
        'published_ref': image,
        'published_digest': digest,
        'params': params,
        'workspace': workspace,
        'source': source,
        'promotion_timeout_seconds': 28800,
    }
    raw = json.dumps(payload, sort_keys=True, separators=(',', ':'))
    encoded = raw.encode('utf-8')
    if len(encoded) > 900_000:
        raise RuntimeError('Promotion handoff exceeds the Kubernetes ConfigMap data limit')
    sha = hashlib.sha256(encoded).hexdigest()
    name = 'modelops-handoff-' + uid
    obj = {
        'apiVersion': 'v1', 'kind': 'ConfigMap',
        'metadata': {
            'name': name,
            'namespace': os.environ['PIPELINE_NAMESPACE'],
            'labels': {
                'app.kubernetes.io/managed-by': 'modelops-intake',
                'modelops.example.io/phase': 'handoff',
                'modelops.example.io/intake-uid': uid,
            },
            'annotations': {'modelops.example.io/handoff-sha256': sha},
        },
        'immutable': True,
        'data': {'payload.json': raw},
    }
    path = '/api/v1/namespaces/{}/configmaps/{}'.format(
        quote(os.environ['PIPELINE_NAMESPACE']), quote(name))
    code, existing = api('GET', path)
    if code == 200:
        current = (existing.get('data') or {}).get('payload.json', '')
        if hashlib.sha256(current.encode('utf-8')).hexdigest() != sha:
            raise RuntimeError('Existing run-scoped handoff differs; refusing to replace it')
    elif code == 404:
        code, result = api('POST', '/api/v1/namespaces/{}/configmaps'.format(
            quote(os.environ['PIPELINE_NAMESPACE'])), obj)
        if code == 409:
            code, existing = api('GET', path)
            current = (existing.get('data') or {}).get('payload.json', '')
            if code != 200 or hashlib.sha256(current.encode('utf-8')).hexdigest() != sha:
                raise RuntimeError('Concurrent handoff creation produced different content')
        elif code != 201:
            raise RuntimeError('Could not create promotion handoff (HTTP {})'.format(code))
    else:
        raise RuntimeError('Could not check existing promotion handoff (HTTP {})'.format(code))
    write_result('HANDOFF_NAME_RESULT', name)
    write_result('HANDOFF_HASH_RESULT', sha)
    print('Created immutable promotion handoff {} (sha256 {}).'.format(name, sha))


if __name__ == '__main__':
    main()
