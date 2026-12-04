"""Deployment locks must prevent concurrency without leaking into host daemons."""

from __future__ import annotations

import hashlib
import fcntl
import os
from pathlib import Path
import subprocess
import sys
import zipfile

ROOT = Path(__file__).resolve().parents[2]
INSTALLER = ROOT / 'scripts/install_release_zip.sh'


def _fixture(tmp_path: Path) -> tuple[Path, Path, dict[str, str]]:
    """An isolated ZIP plus fake Docker/unzip; no real service or volume touched."""
    archive = tmp_path / 'pdf-processor-v0.12.19-full.zip'
    target = tmp_path / 'installation'
    files = {
        'backend/pyproject.toml': '[project]\nname = "async-pdf-processor"\nversion = "0.12.19"\n',
        'backend/uv.lock': 'version = 1\n',
        'frontend/package.json': '{"version": "0.12.19"}\n',
        'frontend/package-lock.json': '{"version": "0.12.19"}\n',
        'docker-compose.yml': 'services: {}\n',
        'scripts/check_release_candidate.py': 'print("source checks passed")\n',
        'scripts/check_publication.py': 'print("publication checks passed")\n',
        'scripts/sync_release_version.py': 'print("versions synchronized")\n',
        'scripts/setup.sh': '#!/usr/bin/env bash\nnohup sleep 4 >/dev/null 2>&1 </dev/null &\necho "telemetry launched"\nif [[ ${PDF_PROCESSOR_TEST_PAUSE_SETUP:-0} == 1 ]]; then\n  printf "%s" "$$" > "$PDF_PROCESSOR_TEST_SETUP_PID"\n  sleep 8\nfi\n',
        'scripts/test_release.sh': '#!/usr/bin/env bash\necho "acceptance passed"\n',
    }
    critical = ('backend/pyproject.toml', 'backend/uv.lock',
                'frontend/package.json', 'frontend/package-lock.json',
                'docker-compose.yml')
    files['release-metadata.sha256'] = ''.join(
        f'{hashlib.sha256(files[name].encode()).hexdigest()}  {name}\n'
        for name in critical
    )
    # The installer requires a realistically sized complete release tree.
    for i in range(110):
        files[f'fixtures/filler-{i}.txt'] = 'fixture\n'
    with zipfile.ZipFile(archive, 'w') as bundle:
        for rel, data in files.items():
            info = zipfile.ZipInfo('pdf-processor/' + rel)
            if rel.endswith('.sh'):
                info.external_attr = (0o100755 << 16)
            bundle.writestr(info, data)

    mockbin = tmp_path / 'bin'
    mockbin.mkdir()
    unzip = mockbin / 'unzip'
    unzip.write_text(
        f'#!{sys.executable}\n'
        'import os, sys, zipfile\n'
        'assert len(sys.argv) == 5 and sys.argv[1] == "-q" and sys.argv[3] == "-d"\n'
        'with zipfile.ZipFile(sys.argv[2]) as z:\n'
        '    z.extractall(sys.argv[4])\n'
        'for root, dirs, names in os.walk(sys.argv[4]):\n'
        '    for name in names:\n'
        '        p = os.path.join(root, name)\n'
        '        if p.endswith(".sh"):\n'
        '            os.chmod(p, 0o755)\n'
    )
    unzip.chmod(0o755)
    docker = mockbin / 'docker'
    docker.write_text(
        '#!/bin/sh\n'
        'if [ "${PDF_PROCESSOR_TEST_PAUSE_BUILD:-}" = "1" ] && '
        '[ "${1:-}" = "compose" ] && [ "${2:-}" = "build" ]; then\n'
        '  printf "%s" "$$" > "$PDF_PROCESSOR_TEST_BUILD_PID"\n'
        '  sleep 8\n'
        'fi\n'
        'exit 0\n'
    )
    docker.chmod(0o755)
    # The API's minimal test image need not include host deployment utilities.
    # Match their kernel semantics without adding packages to the runtime image.
    flock = mockbin / 'flock'
    flock.write_text(
        f'#!{sys.executable}\n'
        'import fcntl, sys\n'
        'assert len(sys.argv) == 3 and sys.argv[2] == "9"\n'
        'if sys.argv[1] == "-n":\n'
        '    try: fcntl.flock(9, fcntl.LOCK_EX | fcntl.LOCK_NB)\n'
        '    except BlockingIOError: sys.exit(1)\n'
        'elif sys.argv[1] == "-u":\n'
        '    fcntl.flock(9, fcntl.LOCK_UN)\n'
        'else: sys.exit(2)\n'
    )
    flock.chmod(0o755)
    setsid = mockbin / 'setsid'
    setsid.write_text(
        f'#!{sys.executable}\n'
        'import os, sys\n'
        'os.setsid()\n'
        'os.execvp(sys.argv[1], sys.argv[1:])\n'
    )
    setsid.chmod(0o755)
    env = dict(os.environ)
    env['PATH'] = str(mockbin) + os.pathsep + os.environ.get('PATH', '')
    return archive, target, env


def _install(archive: Path, target: Path, env: dict[str, str]):
    return subprocess.run(
        ['bash', str(INSTALLER), str(archive), str(target)],
        capture_output=True, text=True, env=env, timeout=15,
    )


def test_background_service_does_not_hold_deployment_lock(tmp_path):
    """Stopping an installer must not leave the flock held by a daemon."""
    archive, target, env = _fixture(tmp_path)
    first = _install(archive, target, env)
    assert first.returncode == 0, first.stdout + first.stderr
    # The synthetic collector from setup.sh remains alive, but it must not
    # own the parent's deployment lock; a new install is allowed immediately.
    second = _install(archive, target, env)
    assert second.returncode == 0, second.stdout + second.stderr
    assert 'full source deployment and offline acceptance' in second.stdout


def test_truly_active_deployment_still_holds_lock(tmp_path):
    """Closing child descriptors must not compromise mutual exclusion."""
    archive, target, env = _fixture(tmp_path)
    lock = tmp_path / '.pdf-processor-deploy.lock'
    with lock.open('w') as lockfile:
        fcntl.flock(lockfile, fcntl.LOCK_EX | fcntl.LOCK_NB)
        blocked = _install(archive, target, env)
        assert blocked.returncode != 0
        assert 'Another deployment is already running' in blocked.stderr


def test_cancelled_installation_releases_lock(tmp_path):
    """SIGTERM during a slow build must not strand the deployment lock."""
    import signal
    import time

    archive, target, env = _fixture(tmp_path)
    env['PDF_PROCESSOR_TEST_PAUSE_BUILD'] = '1'
    env['PDF_PROCESSOR_TEST_BUILD_PID'] = str(tmp_path / 'build.pid')
    with open(tmp_path / 'install.stdout', 'wb') as stdout, \
         open(tmp_path / 'install.stderr', 'wb') as stderr:
        proc = subprocess.Popen(
            ['bash', str(INSTALLER), str(archive), str(target)],
            env=env, stdout=stdout, stderr=stderr,
        )
        try:
            for _ in range(500):
                if Path(env['PDF_PROCESSOR_TEST_BUILD_PID']).exists():
                    break
                if proc.poll() is not None:
                    raise AssertionError('installer exited before Docker build')
                time.sleep(0.03)
            else:
                raise AssertionError('installer never entered Docker build')
            proc.send_signal(signal.SIGTERM)
            assert proc.wait(timeout=4) == 143
            lock = tmp_path / '.pdf-processor-deploy.lock'
            with lock.open('w') as lockfile:
                fcntl.flock(lockfile, fcntl.LOCK_EX | fcntl.LOCK_NB)
            # A subsequent install must proceed without deleting any lock file.
            env.pop('PDF_PROCESSOR_TEST_PAUSE_BUILD')
            result = _install(archive, target, env)
            assert result.returncode == 0, result.stdout + result.stderr
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=4)


def test_cancelled_setup_releases_lock(tmp_path):
    """SIGTERM during setup releases the lock despite a background collector."""
    import signal
    import time

    archive, target, env = _fixture(tmp_path)
    env['PDF_PROCESSOR_TEST_PAUSE_SETUP'] = '1'
    env['PDF_PROCESSOR_TEST_SETUP_PID'] = str(tmp_path / 'setup.pid')
    with open(tmp_path / 'setup.stdout', 'wb') as stdout, \
         open(tmp_path / 'setup.stderr', 'wb') as stderr:
        proc = subprocess.Popen(
            ['bash', str(INSTALLER), str(archive), str(target)],
            env=env, stdout=stdout, stderr=stderr,
        )
        try:
            for _ in range(500):
                if Path(env['PDF_PROCESSOR_TEST_SETUP_PID']).exists():
                    break
                if proc.poll() is not None:
                    raise AssertionError('installer exited before setup')
                time.sleep(0.03)
            else:
                raise AssertionError('installer never entered setup')
            proc.send_signal(signal.SIGTERM)
            assert proc.wait(timeout=4) == 143
            lock = tmp_path / '.pdf-processor-deploy.lock'
            with lock.open('w') as lockfile:
                fcntl.flock(lockfile, fcntl.LOCK_EX | fcntl.LOCK_NB)
            env.pop('PDF_PROCESSOR_TEST_PAUSE_SETUP')
            result = _install(archive, target, env)
            assert result.returncode == 0, result.stdout + result.stderr
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=4)
