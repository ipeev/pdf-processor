"""No-Docker source archive deployment safety checks."""
from pathlib import Path
import subprocess
import sys
import zipfile
import os
import shutil

ROOT = Path(__file__).resolve().parents[2]


def test_source_zip_installation_is_fail_closed():
    script = (ROOT / 'scripts/install_release_zip.sh').read_text()
    for feature in (
        'sha256sum --check release-metadata.sha256',
        'scripts/sync_release_version.py --check',
        'scripts/check_release_candidate.py',
        'scripts/check_publication.py',
        'docker compose build --no-cache api worker frontend',
        './scripts/test_release.sh --offline',
        'cp -p -- "$target/.env" "$source/.env"',
        'mv -- "$target" "$backup"',
        'mv -- "$backup" "$target"',
        'flock -n 9',
    ):
        assert feature in script, feature
    assert 'docker compose down -v' not in script
    assert 'git clone' not in script


def test_source_zip_installation_rejects_malicious_paths(tmp_path):
    archive = tmp_path / 'pdf-processor-v0.0.0-full.zip'
    with zipfile.ZipFile(archive, 'w') as z:
        for i in range(110):
            z.writestr(f'pdf-processor/dummy-{i}.txt', 'safe')
        z.writestr('pdf-processor/../../escape.txt', 'bad')
    test = subprocess.run(
        ['bash', str(ROOT / 'scripts/install_release_zip.sh'), '--verify-only',
         str(archive), str(tmp_path / 'new-install')],
        capture_output=True, text=True, timeout=10,
    )
    assert test.returncode != 0
    assert 'invalid or duplicated release archive path' in test.stderr
    assert not (tmp_path / 'escape.txt').exists()


def test_zip_security_validation_precedes_extraction_dependency():
    """Minimal API images lack unzip; malicious archives must still be rejected."""
    script = (ROOT / 'scripts/install_release_zip.sh').read_text()
    path_validation = script.index("print('PASS: archive paths and expected release files')")
    unzip_check = script.index("command -v unzip")
    extraction = script.index('unzip -q "$archive" -d "$stage"')
    assert path_validation < unzip_check < extraction


def test_malicious_zip_rejected_when_unzip_not_installed(tmp_path):
    """The archive validator must run even in a minimal, unzip-free environment."""
    archive = tmp_path / 'pdf-processor-v0.0.0-full.zip'
    with zipfile.ZipFile(archive, 'w') as bundle:
        for i in range(110):
            bundle.writestr(f'pdf-processor/safe-{i}.txt', 'safe')
        bundle.writestr('pdf-processor/../../escape.txt', 'bad')
    tool_dir = tmp_path / 'tools'
    tool_dir.mkdir()
    for name in ('python3', 'sha256sum', 'realpath', 'dirname', 'mkdir'):
        path = shutil.which(name)
        assert path, name
        (tool_dir / name).symlink_to(path)
    env = {**os.environ, 'PATH': str(tool_dir)}
    result = subprocess.run(
        ['/bin/bash', str(ROOT / 'scripts/install_release_zip.sh'), '--verify-only',
         str(archive), str(tmp_path / 'install')],
        env=env, capture_output=True, text=True, timeout=10,
    )
    assert result.returncode != 0
    assert 'invalid or duplicated release archive path' in result.stderr
    assert 'Missing host utility: unzip' not in result.stderr
    assert not (tmp_path / 'escape.txt').exists()


def test_installation_shell_is_syntactically_valid():
    subprocess.run(['bash', '-n', str(ROOT / 'scripts/install_release_zip.sh')], check=True)


def test_original_archive_name_is_explicitly_checked_against_bundled_version():
    script = (ROOT / 'scripts/install_release_zip.sh').read_text()
    assert '--original-filename' in script
    assert 'original_filename="$2"' in script
    assert 'release_filename="${original_filename:-$(basename "$archive")}"' in script
    assert '"$release_filename" == "pdf-processor-v${expected_version}-full.zip"' in script
    assert 'sha256sum --check release-metadata.sha256' in script


def test_installer_rejects_missing_original_filename_argument(tmp_path):
    # Invalid syntax must fail before file operations and Docker interaction.
    result = subprocess.run(
        ['bash', str(ROOT / 'scripts/install_release_zip.sh'),
         '--original-filename'],
        capture_output=True, text=True, timeout=5,
    )
    assert result.returncode == 2
    assert 'Usage:' in result.stderr
