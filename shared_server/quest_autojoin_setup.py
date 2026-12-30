"""Explicit debug-only ADB setup for an already selected shared preload.

This does not start a server, select media, install an APK or play audio. The
caller must select a media ID through the normal authenticated server API first.
It force-stops and relaunches only the current q1beta debug package. Verify the
ADB endpoint against the headset hardware serial and do not target an app in use.
Only use the unencrypted HTTP transport on an isolated trusted LAN.
"""
import argparse
import json
import re
import subprocess
from urllib.parse import urlsplit

from quest_silent_session_runner import HTTP, TestError

PACKAGE = 'com.tucavr.q1beta'
VERSION_NAME = '0.6.9-q1beta'
VERSION_CODE = 619


def command(origin, media_id):
    uri = urlsplit(origin)
    if (uri.scheme != 'http' or not uri.hostname or uri.username or uri.password or
            uri.path not in ('', '/') or uri.query or uri.fragment):
        raise ValueError('an explicit trusted HTTP origin is required')
    if not re.fullmatch(r'[0-9a-f]{64}', media_id):
        raise ValueError('invalid media ID')
    return json.dumps(dict(origin=origin.rstrip('/'), allow_http=True,
                           media_id=media_id, mode='preloaded'),
                      separators=(',', ':')).encode('utf8')


def marker_preflight_script():
    """Fail if an earlier one-shot command is still present or claimed."""
    return ('test ! -e files/shared_autojoin.json && '
            'test ! -e files/shared_autojoin.json.claimed && '
            'test ! -e files/shared_autojoin.tmp')


def publish_script():
    """Build a private, no-clobber publication command for Android's shell."""
    return ('umask 077; ' + marker_preflight_script() + ' && '
            'set -C && '
            'cat > files/shared_autojoin.tmp && '
            'mv -n -T files/shared_autojoin.tmp files/shared_autojoin.json && '
            'test ! -e files/shared_autojoin.tmp')


def setup(adb, serial, origin, media_id, *, expected_hardware_serial, invoke=subprocess.run):
    if not serial or serial.startswith('-') or not re.fullmatch(r'[A-Za-z0-9_.:-]+', serial):
        raise ValueError('explicit ADB serial required')
    if (not expected_hardware_serial or expected_hardware_serial.startswith('-') or
            not re.fullmatch(r'[A-Za-z0-9_.-]{1,64}', expected_hardware_serial)):
        raise ValueError('expected headset hardware serial required')
    payload = command(origin, media_id)

    def call(*args, data=None):
        result = invoke([adb, '-s', serial, *args], input=data, capture_output=True,
                        timeout=20, check=False)
        if result.returncode:
            raise RuntimeError('ADB command failed')
        return result.stdout

    if call('get-state').strip() != b'device':
        raise RuntimeError('device offline')
    try:
        hardware_serial = call('shell', 'getprop', 'ro.serialno').decode('ascii').strip()
    except UnicodeDecodeError as error:
        raise RuntimeError('device hardware identity is invalid') from error
    if hardware_serial != expected_hardware_serial:
        raise RuntimeError('device hardware identity mismatch')
    # Bind this helper to the exact current candidate, not an older q1beta APK.
    package_info = call('shell', 'dumpsys', 'package', PACKAGE).decode('utf8', 'replace')
    if (not re.search(rf'\bversionCode={VERSION_CODE}\b', package_info) or
            f'versionName={VERSION_NAME}' not in package_info):
        raise RuntimeError('installed q1beta version mismatch')
    # Prove the current debug package is installed before stopping anything.
    # run-as rejects a missing package and non-debuggable builds.
    call('shell', 'run-as', PACKAGE, 'id')
    # Do not stop a running app if a prior command is still waiting to be read.
    marker_check = marker_preflight_script()
    call('shell', 'run-as', PACKAGE, 'sh', '-c', "'" + marker_check + "'")
    call('shell', 'am', 'force-stop', PACKAGE)
    # Publish only to the current q1beta package. All preconditions are in the
    # same && chain, so a pre-existing marker cannot fall through to a write.
    # Toybox mv -n -T is an atomic same-directory rename that preserves an
    # existing destination; checking the temp path detects its no-op case.
    script = publish_script()
    call('shell', 'run-as', PACKAGE, 'sh', '-c', "'" + script + "'", data=payload)
    call('shell', 'monkey', '-p', PACKAGE, '-c', 'android.intent.category.LAUNCHER', '1')


def select_preloaded_client(observer, folder, name):
    """Select an unambiguous direct child and retain the controlling client."""
    client = observer.join('ADB setup')
    try:
        roots = client.request('/api/v1/library').get('entries', [])
        root = [entry for entry in roots if entry.get('type') == 'directory' and entry.get('name') == folder]
        if len(root) != 1:
            raise TestError('shared folder is missing or ambiguous')
        entries = client.request('/api/v1/library/' + root[0]['id']).get('entries', [])
        files = [entry for entry in entries if entry.get('type') == 'file' and entry.get('name') == name]
        if len(files) != 1 or not re.fullmatch(r'[0-9a-f]{64}', files[0].get('id', '')):
            raise TestError('media is missing or ambiguous')
        snapshot = client.request('/api/v1/session')
        if type(snapshot.get('revision')) is not int or snapshot.get('audio_enabled') is not False:
            raise TestError('session is not a valid PC-audio-off session')
        selected = client.request('/api/v1/session', dict(media_id=files[0]['id'], position=0.0,
                                  playing=False, expected_revision=snapshot['revision'], preload_required=True))
        if selected.get('media_id') != files[0]['id'] or selected.get('playing') is not False:
            raise TestError('media selection was not applied')
        return client, files[0]['id']
    except BaseException as error:
        try:
            client.release_control()
        except Exception as cleanup_error:
            error.add_note('Local-control credential release failed: ' + type(cleanup_error).__name__)
        raise


def select_preloaded(observer, folder, name):
    """Select an unambiguous direct child of a shared root, paused."""
    client, media_id = select_preloaded_client(observer, folder, name)
    try:
        return media_id
    finally:
        client.release_control()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--adb', required=True)
    parser.add_argument('--serial', required=True)
    parser.add_argument('--expected-hardware-serial', required=True)
    parser.add_argument('--origin', required=True)
    parser.add_argument('--media-id', required=True)
    parser.add_argument('--confirm-force-stop-and-trusted-lan', action='store_true')
    args = parser.parse_args()
    if not args.confirm_force_stop_and_trusted_lan:
        parser.error('explicit force-stop and trusted-LAN confirmation required')
    setup(args.adb, args.serial, args.origin, args.media_id,
          expected_hardware_serial=args.expected_hardware_serial)
    print('Autojoin command published and app launch requested; readiness not yet verified.')


if __name__ == '__main__':
    main()
