"""Offline regressions for public GitHub/local baseline publishing."""
import json
import os
from pathlib import Path
import subprocess
import sys
import textwrap

import pytest

ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.skipif(os.name == 'nt', reason='Requires Linux shell')


def executable(path, body):
    path.write_text(textwrap.dedent(body).lstrip(), encoding='utf-8')
    path.chmod(0o755)


def publish(tmp_path, target='local', validation='success', remote='success', version='2026-12-28', extra=()):
    project = tmp_path / 'project'
    scripts = project / 'scripts'
    scripts.mkdir(parents=True)
    script = scripts / 'release_data.sh'
    script.write_bytes((ROOT / 'scripts/release_data.sh').read_bytes())
    tools = tmp_path / 'bin'
    tools.mkdir()
    executable(tools / 'python-stub', '''
        #!/usr/bin/env python3
        import json, os, pathlib, sys
        args = sys.argv[1:]
        if args[0] == '-c':
            os.execv(os.environ['REAL_PYTHON'], [os.environ['REAL_PYTHON'], *args])
        with open(os.environ['CALL_LOG'], 'a') as log:
            log.write(json.dumps(args) + '\\n')
        if args[:2] == ['-m', 'simtradedata.update_validation']:
            if os.environ['VALIDATION'] == 'pre' and '--export-dir' not in args:
                sys.exit(1)
            if os.environ['VALIDATION'] == 'post' and '--export-dir' in args:
                sys.exit(1)
            sys.exit(0)
        if args[0] == 'scripts/export_parquet.py':
            assert '--github' in args
            market = args[args.index('--market') + 1]
            output = pathlib.Path('data/export') / market
            output.mkdir(parents=True)
            (output / 'manifest.json').write_text(json.dumps({'version': os.environ['VERSION'], 'market': market}))
            (output / 'fixture.txt').write_text('validated package')
            sys.exit(0)
        sys.exit(2)
    ''')
    executable(tools / 'gh', '''
        #!/usr/bin/env python3
        import json, os, sys
        args = sys.argv[1:]
        with open(os.environ['GH_LOG'], 'a') as log:
            log.write(json.dumps(args) + '\\n')
        if args[:2] == ['release', 'view']:
            if '--json' in args:
                print('https://example.invalid/release')
                sys.exit(0)
            sys.exit(1)
        if args[:2] == ['release', 'list']:
            print('data-cn-' + os.environ['VERSION'])
        if args[:2] == ['release', 'create'] and os.environ['REMOTE'] == 'fail':
            sys.exit(1)
    ''')
    env = {**os.environ, 'PYTHON': str(tools / 'python-stub'), 'REAL_PYTHON': sys.executable,
        'PATH': str(tools) + os.pathsep + os.environ['PATH'], 'CALL_LOG': str(tmp_path / 'calls'),
        'GH_LOG': str(tmp_path / 'gh-calls'), 'VALIDATION': validation,
        'REMOTE': remote, 'VERSION': version, 'SIMTRADE_DATA_INCLUDE_FUNDAMENTALS': '1',
        'SIMTRADE_DATA_DIR': str(project)}
    result = subprocess.run(['bash', str(script), '--market', 'cn', '--publish-targets', target,
        '--local-release-dir', str(tmp_path / 'releases'), *extra],
        env=env, text=True, capture_output=True, timeout=30)
    calls = [json.loads(line) for line in (tmp_path / 'calls').read_text().splitlines()] if (tmp_path / 'calls').exists() else []
    remote_calls = [json.loads(line) for line in (tmp_path / 'gh-calls').read_text().splitlines()] if (tmp_path / 'gh-calls').exists() else []
    return result, calls, remote_calls


@pytest.mark.parametrize('target', ['local', 'github', 'all'])
def test_baseline_publishes_only_requested_targets(tmp_path, target):
    result, calls, remote = publish(tmp_path, target)
    assert result.returncode == 0, result.stdout + result.stderr
    assert (tmp_path / 'releases/data-cn-2026-12-28.tar.gz').exists() == (target != 'github')
    assert bool(remote) == (target != 'local')
    validations = [call for call in calls if call[:2] == ['-m', 'simtradedata.update_validation']]
    assert len(validations) == 2
    assert '--export-dir' not in validations[0]
    assert '--export-dir' in validations[1]
    assert any(call[:2] == ['release', 'create'] for call in remote) == (target != 'local')


@pytest.mark.parametrize('phase', ['pre', 'post'])
def test_failed_acceptance_never_publishes(tmp_path, phase):
    result, _, remote = publish(tmp_path, 'all', validation=phase)
    assert result.returncode != 0
    assert remote == []
    assert not (tmp_path / 'releases').exists()


def test_failed_github_publish_does_not_record_local_success(tmp_path):
    result, _, _ = publish(tmp_path, 'all', remote='fail')
    assert result.returncode != 0
    assert not (tmp_path / 'releases').exists()


def test_invalid_manifest_version_is_rejected_before_publish(tmp_path):
    result, _, remote = publish(tmp_path, 'all', version='invalid')
    assert result.returncode != 0
    assert remote == []
    assert not (tmp_path / 'releases').exists()


@pytest.mark.parametrize('target,extra', [('cos', ()), ('local', ('--delta-only',))])
def test_removed_cloud_options_fail_before_work(tmp_path, target, extra):
    result, calls, remote = publish(tmp_path, target, extra=extra)
    assert result.returncode != 0
    assert calls == remote == []


def test_local_retention_keeps_manual_floor_and_delta_archives(tmp_path):
    releases = tmp_path / 'releases'
    releases.mkdir()
    for name in ['data-cn-2026-12-01.tar.gz', 'data-cn-2026-12-02.tar.gz',
                 'data-cn-2026-12-03.tar.gz', 'data-cn-2026-01-01-floor-history.tar.gz',
                 'data-cn-2026-12-01-to-2026-12-02-delta.tar.gz']:
        (releases / name).touch()
    result, _, _ = publish(tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    assert not (releases / 'data-cn-2026-12-01.tar.gz').exists()
    assert len(list(releases.glob('*.tar.gz'))) == 5
