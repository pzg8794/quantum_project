"""Bounded authenticated Git metadata reads when the REST primary quota is empty."""
import base64
import hashlib
from http.client import HTTPSConnection
import json
import os
from pathlib import PurePosixPath
import re
import subprocess
from urllib.parse import parse_qs, quote, unquote, urlsplit


MAX_METADATA_BYTES = 4 * 1024 * 1024


def primary_quota_exhausted(status, headers):
    headers = {key.lower(): str(value).strip() for key, value in (headers or {}).items()}
    return status == 403 and headers.get('x-ratelimit-remaining') == '0'


def _repository(repository):
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,99}/[A-Za-z0-9][A-Za-z0-9_.-]{0,99}', repository):
        raise ValueError('Exact GitHub repository required')
    return repository.split('/')


def _oid(value):
    if not isinstance(value, str) or not re.fullmatch(r'[a-f0-9]{40}', value):
        raise ValueError('Exact Git object identity required')
    return value


def _path(value):
    if (not re.fullmatch(r'[A-Za-z0-9_./-]{1,512}', value)
            or PurePosixPath(value).is_absolute()
            or any(part in ('', '.', '..') for part in value.split('/'))):
        raise ValueError('Bounded repository-relative metadata path required')
    return value


def _environment():
    environment = dict(os.environ)
    for name in ('GH_FORCE_TTY', 'CLICOLOR_FORCE', 'FORCE_COLOR'):
        environment.pop(name, None)
    environment.update(NO_COLOR='1', CLICOLOR='0', TERM='dumb', GH_PAGER='cat')
    return environment


def _graphql(repository, selection='', **variables):
    owner, name = _repository(repository)
    declarations = ''.join(',$' + key + ':String!' for key in variables)
    query = ('query($owner:String!,$name:String!' + declarations + ')'
             '{repository(owner:$owner,name:$name){nameWithOwner isPrivate ' + selection + '}}')
    command = ['gh', 'api', 'graphql', '-f', 'query=' + query,
               '-f', 'owner=' + owner, '-f', 'name=' + name]
    for key, value in variables.items():
        command += ['-f', key + '=' + value]
    raw = subprocess.check_output(command, env=_environment(), timeout=20)
    if len(raw) > MAX_METADATA_BYTES:
        raise ValueError('Bounded Git metadata response required')
    document = json.loads(raw)
    result = document.get('data', {}).get('repository')
    if (document.get('errors') or not isinstance(result, dict)
            or result.get('nameWithOwner', '').lower() != repository.lower()
            or result.get('isPrivate') is not True):
        raise ValueError('Same authenticated private repository required')
    return result


def _object(repository, expression, kind, fields):
    result = _graphql(repository, 'object(expression:$expression){__typename oid ... on '
                      + kind + '{' + fields + '}}', expression=expression)['object']
    if not isinstance(result, dict) or result.get('__typename') != kind:
        raise ValueError('Expected pinned Git ' + kind)
    _oid(result['oid'])
    return result


def _blob_bytes(data, size, digest):
    if (type(size) is not int or not 0 <= size <= MAX_METADATA_BYTES or len(data) != size
            or hashlib.sha1(f'blob {size}\0'.encode() + data).hexdigest() != _oid(digest)):
        raise ValueError('Metadata bytes differ from the pinned Git blob')
    json.loads(data)
    return dict(sha=digest, size=size, encoding='base64', content=base64.b64encode(data).decode())


def read_raw_metadata(repository, commit, path, size, digest, *, token=None):
    _repository(repository)
    _oid(commit)
    _oid(digest)
    if not _path(path).endswith('.json') or type(size) is not int or not 0 <= size <= MAX_METADATA_BYTES:
        raise ValueError('Bounded pinned JSON metadata required')
    if token is None:
        token = subprocess.check_output(['gh', 'auth', 'token'], env=_environment(), timeout=10).decode().strip()
    if not token:
        raise ValueError('Existing GitHub authentication required')
    connection = HTTPSConnection('raw.githubusercontent.com', timeout=20)
    try:
        connection.request('GET', '/' + repository + '/' + commit + '/' + quote(path, safe='/'),
                           headers={'Authorization': 'Bearer ' + token, 'Accept-Encoding': 'identity',
                                    'User-Agent': 'tae-github-metadata'})
        response = connection.getresponse()
        if response.status != 200:
            raise OSError('Authenticated pinned Git metadata unavailable')
        data = response.read(size + 1)
        _blob_bytes(data, size, digest)
        return data
    finally:
        connection.close()


def read_github_metadata(repository, endpoint, *, token=None, context=None):
    _repository(repository)
    context = {} if context is None else context
    parsed = urlsplit(endpoint)
    if parsed.scheme or parsed.netloc or parsed.fragment:
        raise ValueError('Same-repository Git metadata endpoint required')
    path = unquote(parsed.path.removeprefix('/'))
    query = parse_qs(parsed.query, strict_parsing=True, keep_blank_values=True)
    if not path and not query:
        return dict(private=_graphql(repository)['isPrivate'])
    _path(path)
    if path.startswith('git/ref/') and not query:
        reference = path.removeprefix('git/ref/')
        if not reference.startswith(('heads/', 'tags/')):
            raise ValueError('Explicit Git head or tag required')
        qualified = 'refs/' + reference
        result = _graphql(repository, 'ref(qualifiedName:$reference){target{__typename oid}}',
                          reference=qualified)['ref']['target']
        if result['__typename'] not in ('Commit', 'Tag'):
            raise ValueError('Expected Git commit or tag reference')
        return dict(ref=qualified, object=dict(type=result['__typename'].lower(), sha=_oid(result['oid'])))
    if path.startswith('git/commits/') and not query:
        digest = _oid(path.removeprefix('git/commits/'))
        result = _object(repository, digest, 'Commit', 'tree{oid}')
        if result['oid'] != digest:
            raise ValueError('Git commit differs from its pin')
        tree = _oid(result['tree']['oid'])
        context.setdefault('trees', {})[tree] = (digest, '')
        return dict(sha=digest, tree=dict(sha=tree))
    if path.startswith('git/trees/') and (not query or query == {'recursive': ['1']}):
        digest = _oid(path.removeprefix('git/trees/'))
        entries, trees = [], 0

        def visit(identity, prefix='', depth=0):
            nonlocal trees
            trees += 1
            if trees > 64 or depth > 32:
                raise ValueError('Bounded metadata tree traversal required')
            result = _object(repository, identity, 'Tree',
                             'entries{name oid type mode object{... on Blob{byteSize}}}')
            if result['oid'] != identity:
                raise ValueError('Git tree differs from its pin')
            names = set()
            for entry in result['entries']:
                name = _path(entry['name'])
                if '/' in name or name in names or entry['type'] not in ('blob', 'tree', 'commit'):
                    raise ValueError('Unique root Git tree entries required')
                names.add(name)
                if type(entry['mode']) is not int:
                    raise ValueError('Git entry mode required')
                row = dict(path=prefix + name, sha=_oid(entry['oid']), type=entry['type'],
                           mode=format(entry['mode'], '06o'))
                if entry['type'] == 'blob':
                    size = entry['object']['byteSize']
                    if type(size) is not int or size < 0:
                        raise ValueError('Git blob size required')
                    row['size'] = size
                location = context.get('trees', {}).get(identity)
                if location is not None:
                    commit, directory = location
                    if entry['type'] == 'blob':
                        context.setdefault('blobs', {})[row['sha']] = (commit, directory + name, row['size'])
                    elif entry['type'] == 'tree':
                        context.setdefault('trees', {})[row['sha']] = (commit, directory + name + '/')
                entries.append(row)
                if len(entries) > 10000:
                    raise ValueError('Bounded metadata tree entries required')
                if query and entry['type'] == 'tree':
                    visit(row['sha'], row['path'] + '/', depth + 1)

        visit(digest)
        return dict(sha=digest, tree=entries, truncated=False)
    if path.startswith('git/blobs/') and not query:
        digest = _oid(path.removeprefix('git/blobs/'))
        result = _object(repository, digest, 'Blob', 'byteSize isBinary isTruncated text')
        if result['oid'] != digest or result['isBinary']:
            raise ValueError('Complete pinned JSON Git blob required')
        if result['isTruncated']:
            location = context.get('blobs', {}).get(digest)
            if location is None or location[2] != result['byteSize']:
                raise ValueError('Pinned raw path required for truncated Git metadata')
            commit, filename, size = location
            data = read_raw_metadata(repository, commit, filename, size, digest, token=token)
            return _blob_bytes(data, size, digest)
        if not isinstance(result['text'], str):
            raise ValueError('Complete pinned JSON Git blob required')
        return _blob_bytes(result['text'].encode(), result['byteSize'], digest)
    if path.startswith('contents/') and set(query) <= {'ref'} and len(query.get('ref', ['main'])) == 1:
        filename = _path(path.removeprefix('contents/'))
        reference = _path(query.get('ref', ['main'])[0])
        if not filename.endswith('.json'):
            raise ValueError('JSON metadata contents required')
        commit = _object(repository, reference, 'Commit', 'tree{oid}')['oid']
        if re.fullmatch(r'[a-f0-9]{40}', reference) and commit != reference:
            raise ValueError('Git commit differs from its pin')
        blob = _object(repository, commit + ':' + filename, 'Blob', 'byteSize isBinary')
        if blob['isBinary']:
            raise ValueError('JSON metadata contents required')
        data = read_raw_metadata(repository, commit, filename, blob['byteSize'], blob['oid'], token=token)
        return dict(_blob_bytes(data, blob['byteSize'], blob['oid']), type='file',
                    name=filename.rsplit('/', 1)[-1], path=filename)
    raise ValueError('Unsupported read-only Git metadata endpoint')
