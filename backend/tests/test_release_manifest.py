"""Release metadata checksum invariants for clean and mixed source installs."""
from pathlib import Path
import hashlib
import shutil
import subprocess
import sys
import tomllib

ROOT = Path(__file__).resolve().parents[2]
GUARDED = ('backend/pyproject.toml', 'backend/uv.lock', 'frontend/package.json',
           'frontend/package-lock.json', 'docker-compose.yml')


def test_release_manifest_matches_all_shipped_metadata():
    rows = (ROOT / 'release-metadata.sha256').read_text().splitlines()
    assert len(rows) == len(GUARDED)
    for line, rel in zip(rows, GUARDED):
        digest, filename = line.split('  ', 1)
        assert filename == rel
        assert hashlib.sha256((ROOT / rel).read_bytes()).hexdigest() == digest
    project = tomllib.loads((ROOT / 'backend/pyproject.toml').read_text())['project']
    assert project['version']


def test_mixed_release_is_rejected_by_release_checker(tmp_path):
    for rel in (*GUARDED, 'release-metadata.sha256', 'scripts/check_release_candidate.py'):
        dest = tmp_path / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / rel, dest)
    project = tmp_path / 'backend/pyproject.toml'
    project.write_text(project.read_text().replace('version = "' +
        tomllib.loads(project.read_text())['project']['version'] + '"', 'version = "0.0.0"'))
    run = subprocess.run([sys.executable, str(tmp_path / 'scripts/check_release_candidate.py'), '--runtime-only'],
                         capture_output=True, text=True)
    assert run.returncode != 0
    assert 'checksum mismatch: backend/pyproject.toml' in run.stderr


def test_check_only_does_not_change_checksum_manifest(tmp_path):
    for rel in (*GUARDED, 'release-metadata.sha256', 'scripts/sync_release_version.py'):
        dest = tmp_path / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / rel, dest)
    manifest = tmp_path / 'release-metadata.sha256'
    original = manifest.read_bytes()
    run = subprocess.run([sys.executable, str(tmp_path / 'scripts/sync_release_version.py'), '--check'],
                         capture_output=True, text=True)
    assert run.returncode == 0, run.stderr
    assert manifest.read_bytes() == original


def test_install_checks_source_before_docker_build():
    setup = (ROOT / 'scripts/setup.sh').read_text()
    dockerfile = (ROOT / 'backend/Dockerfile').read_text()
    assert setup.index('sha256sum --check --status release-metadata.sha256') < setup.index('docker compose up --build -d')
    assert 'COPY release-metadata.sha256 ./release-metadata.sha256' in dockerfile
    assert dockerfile.index('sha256sum --check release-metadata.sha256') < dockerfile.index('uv sync --frozen')
