import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from q0_candidate_manifest import (
    _manifest_scope,
    _tracked_status,
    _tracked_statuses,
    build_manifest,
    main,
)


class Q0CandidateManifestTests(unittest.TestCase):
    def test_source_status_distinguishes_clean_modified_untracked_and_ignored(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            cases = (
                ('', 'clean'),
                (' M src.rs\n', 'modified'),
                ('?? src.rs\n', 'untracked'),
                ('!! src.rs\n', 'ignored'),
            )
            for stdout, expected in cases:
                result = mock.Mock(returncode=0, stdout=stdout)
                with mock.patch('q0_candidate_manifest.subprocess.run', return_value=result):
                    self.assertEqual(_tracked_status(root, 'src.rs'), expected)

    def test_batched_source_status_parses_all_status_classes(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            relatives = ['clean.py', 'modified.py', 'new.py', 'ignored.py']

            def git_result(command, **kwargs):
                if 'rev-parse' in command and '--show-toplevel' in command:
                    return mock.Mock(returncode=0, stdout=str(root) + '\n')
                if 'status' in command:
                    self.assertIn('--porcelain=v1', command)
                    self.assertIn('-z', command)
                    return mock.Mock(returncode=0, stdout=(
                        b' M modified.py\0?? new.py\0!! ignored.py\0'))
                return mock.Mock(returncode=1, stdout=b'')

            with mock.patch('q0_candidate_manifest.subprocess.run', side_effect=git_result) as run:
                statuses = _tracked_statuses(root, relatives)

            self.assertEqual(statuses, {
                'clean.py': 'clean',
                'modified.py': 'modified',
                'new.py': 'untracked',
                'ignored.py': 'ignored',
            })
            self.assertEqual(sum('status' in call.args[0] for call in run.call_args_list), 1)

    def test_batched_source_status_bounds_subprocess_count(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            relatives = [f'folder/file-{index}.py' for index in range(130)]

            def git_result(command, **kwargs):
                if 'rev-parse' in command and '--show-toplevel' in command:
                    return mock.Mock(returncode=0, stdout=str(root) + '\n')
                if 'status' in command:
                    return mock.Mock(returncode=0, stdout=b'')
                return mock.Mock(returncode=1, stdout=b'')

            with mock.patch('q0_candidate_manifest.subprocess.run', side_effect=git_result) as run:
                statuses = _tracked_statuses(root, relatives, batch_size=64)

            self.assertEqual(set(statuses.values()), {'clean'})
            self.assertEqual(sum('status' in call.args[0] for call in run.call_args_list), 3)

    def test_batched_source_status_keeps_non_git_roots_unavailable(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            with mock.patch('q0_candidate_manifest.subprocess.run',
                            return_value=mock.Mock(returncode=1, stdout='')):
                self.assertEqual(_tracked_statuses(root, ['src.py']),
                                 {'src.py': 'unavailable'})

    def test_manifest_marks_untracked_inputs_and_never_serializes_roots(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            server, client = root / 'server', root / 'client'
            server.mkdir()
            client.mkdir()
            (server / 'receiver.py').write_text('safe\n', encoding='utf-8')
            (client / 'sender.rs').write_text('safe\n', encoding='utf-8')
            output = root / 'manifest.json'
            with mock.patch('q0_candidate_manifest.subprocess.run') as run:
                def git_result(command, **kwargs):
                    if 'rev-parse' in command:
                        return mock.Mock(returncode=1, stdout='')
                    if str(server) in command:
                        return mock.Mock(returncode=0, stdout='?? receiver.py\n')
                    return mock.Mock(returncode=0, stdout=' M sender.rs\n')
                run.side_effect = git_result
                manifest = build_manifest(
                    root, server, client, output,
                    server_paths=['receiver.py'], client_paths=['sender.rs'])

            entries = {item['path']: item for item in manifest['files']}
            self.assertEqual(entries['server/receiver.py']['source_status'], 'untracked')
            self.assertEqual(entries['client/sender.rs']['source_status'], 'modified')
            rendered = output.read_text(encoding='utf-8')
            self.assertNotIn(str(root), rendered)

    def test_manifest_expands_tracked_repository_inputs_and_build_locks(self):
        with tempfile.TemporaryDirectory() as temp:
            workspace = Path(temp)
            repo = workspace / 'repo'
            server, client = repo / 'shared_server', repo / 'tucaVR'
            server.mkdir(parents=True)
            client.mkdir()
            (client / 'Cargo.toml').write_text('[workspace]\n', encoding='utf-8')
            (client / 'Cargo.lock').write_text('version = 3\n', encoding='utf-8')
            (client / 'src.rs').write_text('tracked\n', encoding='utf-8')
            (client / 'ignored.bin').write_bytes(b'not a build input')
            (server / 'server.py').write_text('tracked\n', encoding='utf-8')

            def git_result(command, **kwargs):
                if 'rev-parse' in command and '--show-toplevel' in command:
                    target = Path(command[command.index('-C') + 1]).resolve()
                    return type('Result', (), {'returncode': 0, 'stdout': str(target) + '\n'})()
                if 'rev-parse' in command:
                    return type('Result', (), {'returncode': 1, 'stdout': ''})()
                if 'ls-files' in command:
                    target = Path(command[command.index('-C') + 1]).resolve()
                    entries = ('server.py\0' if target == server else
                               'Cargo.toml\0Cargo.lock\0src.rs\0')
                    return type('Result', (), {'returncode': 0, 'stdout': entries.encode()})()
                return type('Result', (), {'returncode': 0, 'stdout': ''})()

            with mock.patch('q0_candidate_manifest.subprocess.run', side_effect=git_result):
                manifest = build_manifest(
                    workspace, server, client, workspace / 'candidate.json',
                    server_paths=['server.py'], client_paths=['src.rs'])
            paths = {entry['path'] for entry in manifest['files']}
            self.assertIn('client/Cargo.toml', paths)
            self.assertIn('client/Cargo.lock', paths)
            self.assertIn('client/src.rs', paths)
            self.assertIn('server/server.py', paths)
            self.assertNotIn('server/Cargo.toml', paths)
            self.assertNotIn('client/ignored.bin', paths)

    def test_manifest_option_includes_untracked_but_not_ignored_source_inputs(self):
        with tempfile.TemporaryDirectory() as temp:
            workspace = Path(temp)
            repo = workspace / 'repo'
            server, client = repo / 'shared_server', repo / 'tucaVR'
            server.mkdir(parents=True)
            client.mkdir()
            (client / 'new.rs').write_text('untracked source\n', encoding='utf-8')
            (client / 'ignored.rs').write_text('ignored generated source\n', encoding='utf-8')

            def git_result(command, **kwargs):
                if 'rev-parse' in command and '--show-toplevel' in command:
                    target = Path(command[command.index('-C') + 1]).resolve()
                    return type('Result', (), {'returncode': 0, 'stdout': str(target) + '\n'})()
                if 'rev-parse' in command:
                    return type('Result', (), {'returncode': 1, 'stdout': ''})()
                if 'ls-files' in command:
                    self.assertIn('--others', command)
                    return type('Result', (), {
                        'returncode': 0, 'stdout': b'new.rs\0ignored.rs\0'})()
                if 'check-ignore' in command:
                    return type('Result', (), {
                        'returncode': 0 if command[-1] == 'ignored.rs' else 1,
                        'stdout': 'ignored.rs\n' if command[-1] == 'ignored.rs' else ''})()
                return type('Result', (), {'returncode': 0, 'stdout': ''})()

            # The fake ls-files honors --exclude-standard as Git does: an
            # ignored path must never enter the candidate file list.
            def git_result_without_ignored(command, **kwargs):
                if 'ls-files' in command and str(server) in command:
                    return type('Result', (), {'returncode': 0, 'stdout': b''})()
                if 'ls-files' in command:
                    self.assertIn('--exclude-standard', command)
                    self.assertIn('--others', command)
                    return type('Result', (), {'returncode': 0, 'stdout': b'new.rs\0'})()
                return git_result(command, **kwargs)

            with mock.patch('q0_candidate_manifest.subprocess.run',
                            side_effect=git_result_without_ignored):
                manifest = build_manifest(
                    workspace, server, client, workspace / 'candidate.json',
                    server_paths=['server.py'], client_paths=[],
                    include_untracked_client=True)
            paths = {entry['path'] for entry in manifest['files']}
            self.assertIn('client/new.rs', paths)
            self.assertNotIn('client/ignored.rs', paths)

    def test_manifest_hashes_named_files_and_marks_missing_inputs(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            server = root / 'server'
            client = root / 'client'
            output = root / 'evidence' / 'candidate.json'
            server.mkdir()
            client.mkdir()
            (server / 'server.py').write_bytes(b'server-source\n')
            (client / 'sender.rs').write_bytes(b'client-source\n')

            manifest = build_manifest(
                root, server, client, output,
                server_paths=['server.py', 'missing.fixture'],
                client_paths=['sender.rs', 'missing.apk'],
                labels={'protocol': 'TQA2'},
            )

            self.assertEqual(manifest['schema'], 'q0-candidate-manifest-v1')
            files = {entry['path']: entry for entry in manifest['files']}
            self.assertEqual(files['server/server.py']['sha256'],
                             hashlib.sha256(b'server-source\n').hexdigest())
            self.assertEqual(files['client/sender.rs']['sha256'],
                             hashlib.sha256(b'client-source\n').hexdigest())
            self.assertEqual(files['server/missing.fixture']['status'], 'missing')
            self.assertEqual(files['client/missing.apk']['status'], 'missing')
            self.assertEqual(manifest['labels']['protocol'], 'TQA2')
            self.assertEqual(json.loads(output.read_text(encoding='utf-8')), manifest)
            self.assertEqual(manifest['readiness'], 'incomplete')

    def test_manifest_hashes_explicit_workspace_files_without_qualifying_candidate(self):
        with tempfile.TemporaryDirectory() as temp:
            workspace = Path(temp)
            server, client = workspace / 'server', workspace / 'client'
            diagnostics = workspace / 'diagnostics'
            server.mkdir()
            client.mkdir()
            diagnostics.mkdir()
            source = b'audit source\n'
            (diagnostics / 'audit.py').write_bytes(source)
            output = workspace / 'diagnostics' / 'manifest.json'

            manifest = build_manifest(
                workspace, server, client, output,
                server_paths=[], client_paths=[],
                workspace_paths=['diagnostics/audit.py'])

            entries = {entry['path']: entry for entry in manifest['files']}
            self.assertEqual(entries['workspace/diagnostics/audit.py']['sha256'],
                             hashlib.sha256(source).hexdigest())
            self.assertEqual(entries['workspace/diagnostics/audit.py']['status'], 'present')
            self.assertEqual(manifest['readiness'], 'inventory_complete')
            self.assertEqual(manifest['claims'], {
                'build_reproducible': False,
                'device_qualified': False,
                'audio_output_authorized': False,
            })
            self.assertNotIn(str(workspace), output.read_text(encoding='utf-8'))

    def test_workspace_manifest_input_cannot_overwrite_itself(self):
        with tempfile.TemporaryDirectory() as temp:
            workspace = Path(temp)
            server, client = workspace / 'server', workspace / 'client'
            server.mkdir()
            client.mkdir()
            output = workspace / 'manifest.json'
            with self.assertRaisesRegex(ValueError, 'must not overwrite'):
                build_manifest(
                    workspace, server, client, output,
                    server_paths=[], client_paths=[],
                    workspace_paths=['manifest.json'])

    def test_refresh_existing_reuses_scope_and_labels_and_rehashes_inputs(self):
        with tempfile.TemporaryDirectory() as temp:
            workspace = Path(temp)
            server, client, diagnostics = (
                workspace / 'server', workspace / 'client', workspace / 'diagnostics')
            server.mkdir()
            client.mkdir()
            diagnostics.mkdir()
            server_file = server / 'clock.py'
            client_file = client / 'client.kt'
            workspace_file = diagnostics / 'report.py'
            server_file.write_bytes(b'server-v1')
            client_file.write_bytes(b'client-v1')
            workspace_file.write_bytes(b'workspace-v1')
            added_workspace_file = diagnostics / 'handover.md'
            added_workspace_file.write_bytes(b'handover-v1')
            output = diagnostics / 'manifest.json'
            original = build_manifest(
                workspace, server, client, output,
                server_paths=['clock.py'], client_paths=['client.kt'],
                workspace_paths=['diagnostics/report.py'],
                labels={'scope': 'selected-host-inputs'})
            server_file.write_bytes(b'server-v2')

            result = main([
                '--workspace', str(workspace),
                '--server-root', str(server),
                '--client-root', str(client),
                '--output', str(output),
                '--refresh-existing',
                '--workspace-file', 'diagnostics/handover.md',
            ])

            self.assertEqual(result, 0)
            refreshed = json.loads(output.read_text(encoding='utf-8'))
            self.assertEqual(refreshed['labels'], original['labels'])
            entries = {entry['path']: entry for entry in refreshed['files']}
            self.assertEqual(set(entries), {
                'server/clock.py', 'client/client.kt',
                'workspace/diagnostics/report.py',
                'workspace/diagnostics/handover.md'})
            self.assertEqual(entries['server/clock.py']['sha256'],
                             hashlib.sha256(b'server-v2').hexdigest())
            self.assertEqual(refreshed['claims'], {
                'build_reproducible': False,
                'device_qualified': False,
                'audio_output_authorized': False,
            })

    def test_refresh_scope_rejects_unknown_prefix_and_duplicate_paths(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'manifest.json'
            for paths in ((['other/file.py']),
                          (['server/file.py', 'server/file.py'])):
                path.write_text(json.dumps({
                    'schema': 'q0-candidate-manifest-v1',
                    'labels': {},
                    'files': [{'path': item} for item in paths],
                }), encoding='utf-8')
                with self.subTest(paths=paths):
                    with self.assertRaisesRegex(ValueError, 'prior manifest'):
                        _manifest_scope(path)

    def test_manifest_rejects_output_path_alias_and_duplicate_inputs(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            server, client = root / 'server', root / 'client'
            server.mkdir()
            client.mkdir()
            output = root / 'manifest.json'
            with self.assertRaisesRegex(ValueError, 'overwrite'):
                build_manifest(
                    root, server, client, output,
                    server_paths=[], client_paths=[],
                    workspace_paths=['manifest.json'],
                )
            with self.assertRaisesRegex(ValueError, 'overwrite'):
                build_manifest(
                    root, root, client, output,
                    server_paths=['manifest.json'], client_paths=[],
                )
            source = root / 'source.py'
            source.write_text('source\n', encoding='utf-8')
            with self.assertRaisesRegex(ValueError, 'duplicate'):
                build_manifest(
                    root, root, client, output,
                    server_paths=['source.py'], client_paths=[],
                    workspace_paths=['source.py'],
                )

    def test_manifest_rejects_parent_escape_in_refresh_scope(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            server, client = root / 'server', root / 'client'
            server.mkdir()
            client.mkdir()
            manifest_path = root / 'manifest.json'
            manifest_path.write_text(json.dumps({
                'schema': 'q0-candidate-manifest-v1',
                'labels': {},
                'files': [{'path': 'workspace/../outside.py'}],
            }), encoding='utf-8')
            with self.assertRaisesRegex(ValueError, 'unsafe input path'):
                _manifest_scope(manifest_path)

    def test_refresh_rejects_workspace_alias_that_would_overwrite_manifest(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            server, client = root / 'server', root / 'client'
            server.mkdir()
            client.mkdir()
            output = root / 'manifest.json'
            output.write_text(json.dumps({
                'schema': 'q0-candidate-manifest-v1',
                'labels': {},
                'files': [{'path': 'workspace/./manifest.json'}],
            }), encoding='utf-8')
            with self.assertRaisesRegex(ValueError, 'overwrite'):
                main([
                    '--workspace', str(root),
                    '--server-root', str(server),
                    '--client-root', str(client),
                    '--output', str(output),
                    '--refresh-existing',
                ])


if __name__ == '__main__':
    unittest.main()