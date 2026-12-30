"""Generate a redacted, read-only Q0 source/build input inventory.

Explicit file lists are required for roots nested inside a larger Git checkout;
tracked expansion is limited to roots that are themselves Git roots. The
inventory hashes inputs but does not freeze, copy, compile, launch, or deploy
them, and makes no release qualification claim.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import subprocess
import sys


SCHEMA = 'q0-candidate-manifest-v1'


def _revision(path):
    try:
        result = subprocess.run(
            ['git', '-C', str(path), 'rev-parse', 'HEAD'],
            check=False, capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return {'status': 'unavailable', 'commit': None}
    if result.returncode != 0:
        return {'status': 'not_git', 'commit': None}
    commit = result.stdout.strip()
    return {'status': 'available', 'commit': commit}


def _git_root(root):
    try:
        result = subprocess.run(
            ['git', '-C', str(root), 'rev-parse', '--show-toplevel'],
            check=False, capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return Path(result.stdout.strip()).resolve() if result.returncode == 0 else None


def _expand_inputs(root, paths, include_untracked=False):
    """Add source/build inputs for a Git root; nested roots stay explicit-only.

    Optionally include matching non-ignored untracked files so an in-progress
    candidate inventory does not silently omit newly added source/config files.
    Ignored/generated outputs remain excluded and need a separate artifact list.
    """
    expanded = list(paths)
    git_root = _git_root(root)
    if git_root is not None and git_root == root.resolve():
        try:
            prefix = ''
            specs = [f':(glob){prefix}**/*{suffix}' for suffix in (
                '.rs', '.kt', '.java', '.cpp', '.c', '.h', '.py', '.toml',
                '.lock', '.gradle', '.kts', '.xml', '.yml', '.yaml', '.json',
                '.properties', '.mk')]
            specs.extend(f':(glob){prefix}**/{name}' for name in ('CMakeLists.txt', 'Makefile', 'Dockerfile'))
            specs.extend(f'{prefix}{name}' for name in (
                'Cargo.toml', 'Cargo.lock', 'settings.gradle', 'settings.gradle.kts',
                'build.gradle', 'build.gradle.kts', 'gradle.properties', '.gitmodules',
                '.gitignore', '.gitattributes'))
            result = subprocess.run(
                ['git', '-C', str(git_root), 'ls-files', '-z',
                 *(('--cached', '--others', '--exclude-standard') if include_untracked else ()),
                 '--', *specs],
                check=False, capture_output=True, timeout=15)
        except (OSError, subprocess.TimeoutExpired):
            result = None
        if result is not None and result.returncode == 0:
            for raw in result.stdout.split(b'\0'):
                if not raw:
                    continue
                relative = Path(os.fsdecode(raw))
                if relative.parts:
                    expanded.append(relative.as_posix())
    if git_root is not None:
        for name in ('Cargo.toml', 'Cargo.lock', 'settings.gradle', 'settings.gradle.kts',
                     'build.gradle', 'build.gradle.kts', 'gradle.properties',
                     'gradle/libs.versions.toml', 'gradle/gradle-daemon-jvm.properties',
                     'gradle/wrapper/gradle-wrapper.properties', 'gradle/wrapper/gradle-wrapper.jar',
                     '.gitmodules', '.gitignore', '.gitattributes', 'Dockerfile',
                     'docker-compose.yml', 'docker-compose.yaml'):
            if (root / name).is_file():
                expanded.append(name)
    return list(dict.fromkeys(expanded))


def _tracked_statuses(root, relatives, *, batch_size=64):
    """Classify paths with bounded batched Git status calls.

    Nested/non-Git roots intentionally remain ``unavailable``. A Git-owned root
    needs one status call per bounded path chunk instead of one subprocess per
    file, which keeps large inventory refreshes within the host command budget.
    """
    relatives = list(relatives)
    statuses = {relative: 'unavailable' for relative in relatives}
    if not relatives:
        return statuses
    if type(batch_size) is not int or not 1 <= batch_size <= 256:
        raise ValueError('invalid Git status batch size')
    root = Path(root).resolve()

    for start in range(0, len(relatives), batch_size):
        batch = relatives[start:start + batch_size]
        try:
            result = subprocess.run(
                ['git', '-C', str(root), 'status', '--porcelain=v1', '-z',
                 '--no-renames', '--untracked-files=all', '--ignored', '--',
                 *(str(relative) for relative in batch)],
                check=False, capture_output=True, timeout=8)
        except (OSError, subprocess.TimeoutExpired):
            continue
        if result.returncode != 0:
            continue
        requested = {str(Path(relative).as_posix()): relative for relative in batch}
        output = result.stdout
        if isinstance(output, str):
            output = output.encode('utf-8', errors='surrogateescape')
        if not isinstance(output, bytes):
            continue
        for relative in batch:
            statuses[relative] = 'clean'
        records = output.split(b'\0') if b'\0' in output else output.splitlines()
        for record in records:
            if not record:
                continue
            try:
                code = record[:2].decode('ascii')
                path = os.fsdecode(record[3:])
            except (UnicodeError, IndexError):
                continue
            relative = requested.get(Path(path).as_posix())
            if relative is None:
                continue
            if code == '!!':
                statuses[relative] = 'ignored'
            elif code == '??':
                statuses[relative] = 'untracked'
            elif code.strip():
                statuses[relative] = 'modified'
            else:
                statuses[relative] = 'clean'
    return statuses


def _tracked_status(root, relative):
    """Compatibility helper returning the source status for one input."""
    try:
        result = subprocess.run(
            ['git', '-C', str(root), 'status', '--porcelain', '--untracked-files=all',
             '--ignored', '--', str(relative)],
            check=False, capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return 'unavailable'
    if result.returncode != 0:
        return 'unavailable'
    lines = [line for line in result.stdout.splitlines() if line]
    if not lines:
        return 'clean'
    if any(line.startswith('!!') for line in lines):
        return 'ignored'
    if any(line.startswith('??') for line in lines):
        return 'untracked'
    return 'modified'


def _file_entry(root, relative):
    path = Path(relative)
    if path.is_absolute() or '..' in path.parts:
        return {'path': str(relative).replace('\\', '/'), 'status': 'invalid_path'}
    candidate = (root / path).resolve()
    try:
        candidate.relative_to(root.resolve())
    except ValueError:
        return {'path': path.as_posix(), 'status': 'invalid_path'}
    if not candidate.is_file():
        return {'path': path.as_posix(), 'status': 'missing'}
    digest = hashlib.sha256()
    size = 0
    try:
        with candidate.open('rb') as stream:
            while chunk := stream.read(1024 * 1024):
                digest.update(chunk)
                size += len(chunk)
    except OSError:
        return {'path': path.as_posix(), 'status': 'unreadable'}
    return {'path': path.as_posix(), 'status': 'present',
            'size_bytes': size, 'sha256': digest.hexdigest()}


def _manifest_scope(path):
    """Read the prior scoped paths/labels for a safe like-for-like refresh."""
    try:
        previous = json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError('cannot read prior manifest for refresh') from exc
    if (not isinstance(previous, dict)
            or previous.get('schema') != SCHEMA
            or not isinstance(previous.get('files'), list)
            or not isinstance(previous.get('labels'), dict)):
        raise ValueError('prior manifest has an unsupported structure')

    groups = {'workspace': [], 'server': [], 'client': []}
    seen = set()
    for entry in previous['files']:
        if not isinstance(entry, dict) or not isinstance(entry.get('path'), str):
            raise ValueError('prior manifest contains an invalid input path')
        prefix, separator, relative = entry['path'].partition('/')
        if not separator or prefix not in groups or not relative:
            raise ValueError('prior manifest contains an invalid input prefix')
        if entry['path'] in seen:
            raise ValueError('prior manifest contains duplicate input paths')
        seen.add(entry['path'])
        relative_path = Path(relative)
        if relative_path.is_absolute() or '..' in relative_path.parts:
            raise ValueError('prior manifest contains an unsafe input path')
        groups[prefix].append(relative)

    labels = previous['labels']
    if any(not isinstance(key, str) or not isinstance(value, str)
           for key, value in labels.items()):
        raise ValueError('prior manifest contains invalid labels')
    return groups, labels


def _validate_manifest_scope(groups, workspace, server_root, client_root, output):
    """Reject refresh scopes that would self-overwrite, escape, or duplicate."""
    roots = {'workspace': workspace, 'server': server_root, 'client': client_root}
    seen = set()
    output = Path(output).resolve()
    for label, paths in groups.items():
        root = Path(roots[label]).resolve()
        for relative in paths:
            path = Path(relative)
            if path.is_absolute() or '..' in path.parts:
                raise ValueError('unsafe manifest input path')
            if '\x00' in relative:
                raise ValueError('unsafe manifest input path')
            resolved = (root / path).resolve()
            try:
                resolved.relative_to(root)
            except ValueError as exc:
                raise ValueError('manifest input escapes its root') from exc
            if resolved == output:
                raise ValueError('manifest output must not overwrite an input')
            if resolved in seen:
                raise ValueError('manifest inputs resolve to a duplicate path')
            seen.add(resolved)
            if resolved == output:
                raise ValueError('manifest output must not overwrite an input')


def build_manifest(workspace, server_root, client_root, output,
                   server_paths, client_paths, labels=None,
                   include_untracked_server=False, include_untracked_client=False,
                   workspace_paths=None):
    workspace = Path(workspace).resolve()
    server_root = Path(server_root).resolve()
    client_root = Path(client_root).resolve()
    output = Path(output).resolve()
    workspace_paths = list(workspace_paths or ())
    server_paths = _expand_inputs(server_root, server_paths, include_untracked_server)
    client_paths = _expand_inputs(client_root, client_paths, include_untracked_client)
    _validate_manifest_scope({
        'workspace': workspace_paths,
        'server': server_paths,
        'client': client_paths,
    }, workspace, server_root, client_root, output)
    files = []
    root_inputs = (('workspace', workspace, workspace_paths),
                   ('server', server_root, server_paths),
                   ('client', client_root, client_paths))
    source_statuses = {
        label: _tracked_statuses(root, paths)
        for label, root, paths in root_inputs
    }
    for label, root, paths in root_inputs:
        for relative in paths:
            entry = _file_entry(root, relative)
            entry['path'] = f'{label}/{entry["path"]}'
            if entry['status'] == 'present':
                entry['source_status'] = source_statuses[label].get(relative, 'unavailable')
            files.append(entry)
    status_values = {entry['status'] for entry in files}
    complete = bool(files) and status_values == {'present'}
    manifest = {
        'schema': SCHEMA,
        'readiness': 'inventory_complete' if complete else 'incomplete',
        'repositories': {
            'server': {'relative_path': os.path.relpath(server_root, workspace),
                       **_revision(server_root)},
            'client': {'relative_path': os.path.relpath(client_root, workspace),
                       **_revision(client_root)},
        },
        'runtime': {'python': sys.version.split()[0],
                    'implementation': platform.python_implementation(),
                    'platform': platform.system()},
        'labels': dict(labels or {}),
        'files': files,
        'claims': {'build_reproducible': False,
                   'device_qualified': False,
                   'audio_output_authorized': False},
    }
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(manifest, indent=2, sort_keys=True) + '\n',
                      encoding='utf-8')
    return manifest


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--workspace', required=True, type=Path)
    parser.add_argument('--server-root', required=True, type=Path)
    parser.add_argument('--client-root', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--server-file', action='append', nargs='+', default=[])
    parser.add_argument('--client-file', action='append', nargs='+', default=[])
    parser.add_argument('--workspace-file', action='append', nargs='+', default=[],
                        help='hash an explicit file relative to the workspace root')
    parser.add_argument('--refresh-existing', action='store_true',
                        help='reuse the existing output manifest scope and labels; explicit file lists append inputs')
    parser.add_argument('--include-untracked-server', action='store_true',
                        help='include matching non-ignored untracked files under a Git server root')
    parser.add_argument('--include-untracked-client', action='store_true',
                        help='include matching non-ignored untracked files under a Git client root')
    parser.add_argument('--label', action='append', default=[], metavar='KEY=VALUE')
    args = parser.parse_args(argv)
    labels = {}
    for raw in args.label:
        key, separator, value = raw.partition('=')
        if not separator or not key:
            parser.error('--label must use KEY=VALUE')
        labels[key] = value
    server_paths = [item for group in args.server_file for item in group]
    client_paths = [item for group in args.client_file for item in group]
    workspace_paths = [item for group in args.workspace_file for item in group]
    if args.refresh_existing:
        if not args.output.is_file():
            parser.error('--refresh-existing requires an existing --output manifest')
        try:
            groups, previous_labels = _manifest_scope(args.output)
        except ValueError as exc:
            parser.error(str(exc))
        server_paths = list(dict.fromkeys(groups['server'] + server_paths))
        client_paths = list(dict.fromkeys(groups['client'] + client_paths))
        workspace_paths = list(dict.fromkeys(groups['workspace'] + workspace_paths))
        labels = {**previous_labels, **labels}
    manifest = build_manifest(args.workspace, args.server_root,
                              args.client_root, args.output,
                              server_paths, client_paths, labels,
                              include_untracked_server=args.include_untracked_server,
                              include_untracked_client=args.include_untracked_client,
                              workspace_paths=workspace_paths)
    print(f"Q0 manifest: {args.output} ({manifest['readiness']}, "
          f"{len(manifest['files'])} inputs)")
    return 0 if manifest['readiness'] == 'inventory_complete' else 2


if __name__ == '__main__':
    raise SystemExit(main())