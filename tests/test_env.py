# SPDX-License-Identifier: MIT
from __future__ import annotations

import contextlib
import importlib.metadata
import importlib.util
import logging
import os
import pathlib
import shutil
import stat
import subprocess
import sys
import sysconfig
import typing
import unittest.mock
import zipfile

from pathlib import Path
from types import SimpleNamespace

import pytest
import pytest_mock

from packaging.version import Version

import build
import build.env

from build import _ctx


IS_WINDOWS = sys.platform.startswith('win')

MISSING_UV = importlib.util.find_spec('uv') is None and not shutil.which('uv')
MISSING_VIRTUALENV = importlib.util.find_spec('virtualenv') is None


def test_make_extra_environ_overrides_pythonpath() -> None:
    with build.env.DefaultIsolatedEnv() as env:
        extra = env.make_extra_environ()
        assert extra['PYTHONPATH'] == ''
        assert env._env_backend.scripts_dir in extra['PATH']


def test_installed_versions(mocker: pytest_mock.MockerFixture) -> None:
    env = build.env.DefaultIsolatedEnv()
    mocker.patch.object(env, '_env_backend', SimpleNamespace(purelib='/purelib', platlib='/purelib'), create=True)
    distributions = mocker.patch(
        'importlib.metadata.distributions',
        return_value=[
            SimpleNamespace(name='Setuptools', version='80.9.0'),
            SimpleNamespace(name='wheel', version='0.45.1'),
            SimpleNamespace(name='pip', version='25.0'),
        ],
    )

    versions = env.installed_versions(['setuptools >= 40.8.0', 'Wheel', '/local/path/pkg.whl'])

    assert versions == {'setuptools': '80.9.0', 'wheel': '0.45.1'}
    distributions.assert_called_once_with(path=['/purelib'])


def test_installed_versions_platlib_distinct_paths(mocker: pytest_mock.MockerFixture) -> None:
    env = build.env.DefaultIsolatedEnv()
    mocker.patch.object(env, '_env_backend', SimpleNamespace(purelib='/purelib', platlib='/platlib'), create=True)
    distributions = mocker.patch(
        'importlib.metadata.distributions',
        return_value=[SimpleNamespace(name='cython', version='3.0.11')],
    )

    versions = env.installed_versions(['Cython >= 3.0'])

    assert versions == {'cython': '3.0.11'}
    distributions.assert_called_once_with(path=['/purelib', '/platlib'])


def test_installed_versions_reads_platlib_metadata(mocker: pytest_mock.MockerFixture, tmp_path: pathlib.Path) -> None:
    purelib = tmp_path / 'lib'
    platlib = tmp_path / 'lib64'
    (purelib / 'pure_pkg-1.0.dist-info').mkdir(parents=True)
    (purelib / 'pure_pkg-1.0.dist-info' / 'METADATA').write_text(
        'Metadata-Version: 2.1\nName: pure-pkg\nVersion: 1.0\n', encoding='utf-8'
    )
    (platlib / 'native_pkg-2.3.dist-info').mkdir(parents=True)
    (platlib / 'native_pkg-2.3.dist-info' / 'METADATA').write_text(
        'Metadata-Version: 2.1\nName: native-pkg\nVersion: 2.3\n', encoding='utf-8'
    )

    env = build.env.DefaultIsolatedEnv()
    mocker.patch.object(env, '_env_backend', SimpleNamespace(purelib=str(purelib), platlib=str(platlib)), create=True)

    versions = env.installed_versions(['pure-pkg >= 1.0', 'native-pkg'])

    assert versions == {'pure-pkg': '1.0', 'native-pkg': '2.3'}


@pytest.mark.parametrize('installer', build.env.INSTALLERS)
def test_env_install_strips_pythonpath(
    mocker: pytest_mock.MockerFixture,
    monkeypatch: pytest.MonkeyPatch,
    installer: build.env.Installer,
) -> None:

    if installer == 'uv' and MISSING_UV:  # pragma: no cover
        pytest.skip('uv executable not found')

    monkeypatch.setenv('PYTHONPATH', '/some/leaky/path')
    run_subprocess = mocker.patch('build.env.run_subprocess')
    with build.env.DefaultIsolatedEnv(installer=installer) as env:
        env.install(['some-package'])
    (install_call,) = run_subprocess.call_args_list
    assert install_call.kwargs['env']['PYTHONPATH'] == ''


@pytest.mark.isolated
def test_isolation(monkeypatch: pytest.MonkeyPatch) -> None:
    subprocess.check_call([sys.executable, '-c', 'import build.env'])
    # Test that demonstrates the PYTHONPATH leak issue (issue #1047)
    # When PYTHONPATH is set to include build, and the subprocess env
    # is not properly isolated, the import will succeed instead of failing.
    # Only fails on 3.15+ (due to lazy loading)
    monkeypatch.setenv('PYTHONPATH', os.path.dirname(os.path.dirname(os.path.abspath(build.__file__))))
    debug = 'import sys; import os; print(os.linesep.join(sys.path));'
    with build.env.DefaultIsolatedEnv() as env:
        isolated_env = {**os.environ, **env.make_extra_environ()}
        with pytest.raises(subprocess.CalledProcessError):
            subprocess.check_call(
                [env.python_executable, '-c', f'{debug} import build.env'],
                env=isolated_env,
            )


SCHEME_NAMES = sysconfig.get_scheme_names()


@pytest.mark.skipif('posix_local' not in SCHEME_NAMES, reason='workaround for Debian/Ubuntu Python')
@pytest.mark.skipif('venv' in SCHEME_NAMES, reason='different call if venv is in scheme names')
def test_can_get_venv_paths_with_posix_local_default_scheme(  # pragma: no cover
    mocker: pytest_mock.MockerFixture,
) -> None:
    get_paths = mocker.spy(sysconfig, 'get_paths')
    # We should never call this, but we patch it to ensure failure if we do
    get_default_scheme = mocker.patch('sysconfig.get_default_scheme', return_value='posix_local')
    with build.env.DefaultIsolatedEnv():
        pass
    get_paths.assert_called_once_with(scheme='posix_prefix', vars=mocker.ANY)
    assert get_default_scheme.call_count == 0


def test_venv_executable_missing_post_creation(
    mocker: pytest_mock.MockerFixture,
) -> None:
    venv_create = mocker.patch('venv.EnvBuilder.create')
    with (
        pytest.raises(RuntimeError, match=r'Virtual environment creation failed, executable .* missing'),
        build.env.DefaultIsolatedEnv(),
    ):
        raise AssertionError
    assert venv_create.call_count == 1


@typing.no_type_check
def test_isolated_env_abstract() -> None:
    with pytest.raises(TypeError):
        build.env.IsolatedEnv()

    class PartialEnv(build.env.IsolatedEnv):
        @property
        def executable(self) -> None:
            raise NotImplementedError

    with pytest.raises(TypeError):
        PartialEnv()

    class PartialEnv2(build.env.IsolatedEnv):
        def make_extra_environ(self) -> None:
            raise NotImplementedError

    with pytest.raises(TypeError):
        PartialEnv2()


def test_isolated_env_log(
    caplog: pytest.LogCaptureFixture,
    mocker: pytest_mock.MockerFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    mocker.patch('build.env.run_subprocess')

    with build.env.DefaultIsolatedEnv() as env:
        env.install(['something'])

    assert [(record.levelname, record.message) for record in caplog.records] == [
        ('INFO', 'Creating isolated environment: venv+pip...'),
        ('INFO', 'Installing packages in isolated environment:\n- something'),
    ]


@pytest.mark.isolated
@pytest.mark.usefixtures('local_pip')
def test_default_pip_is_never_too_old() -> None:
    with build.env.DefaultIsolatedEnv() as env:
        version = subprocess.check_output(
            [env.python_executable, '-c', 'import pip; print(pip.__version__, end="")'],
            encoding='utf-8',
        )
        assert Version(version) >= Version('19.1')


@pytest.mark.isolated
@pytest.mark.parametrize('pip_version', ['20.2.0', '20.3.0', '21.0.0', '21.0.1'])
@pytest.mark.parametrize('arch', ['x86_64', 'arm64'])
@pytest.mark.usefixtures('local_pip')
def test_pip_needs_upgrade_mac_os_11(
    mocker: pytest_mock.MockerFixture,
    pip_version: str,
    arch: str,
) -> None:
    run_subprocess = mocker.patch('build.env.run_subprocess')
    mocker.patch('platform.system', return_value='Darwin')
    mocker.patch('platform.mac_ver', return_value=('11.0', ('', '', ''), arch))
    mocker.patch('importlib.metadata.distributions', return_value=(SimpleNamespace(version=pip_version),))

    min_pip_version = '20.3.0' if arch == 'x86_64' else '21.0.1'

    with build.env.DefaultIsolatedEnv() as env:
        if Version(pip_version) < Version(min_pip_version):
            assert run_subprocess.call_args_list == [
                mocker.call(
                    [env.python_executable, '-Im', 'pip', 'install', '--no-input', f'pip>={min_pip_version}'],
                    env=mocker.ANY,
                ),
                mocker.call(
                    [env.python_executable, '-Im', 'pip', 'uninstall', '--no-input', '-y', 'setuptools'],
                    env=mocker.ANY,
                ),
            ]
        else:
            run_subprocess.assert_called_once_with(
                [env.python_executable, '-Im', 'pip', 'uninstall', '--no-input', '-y', 'setuptools'],
                env=mocker.ANY,
            )


@pytest.mark.parametrize('installer', ['pip', 'uv'])
@pytest.mark.parametrize(
    'requirement',
    [
        '--index-url=https://example.invalid/simple',
        'demo @ https://example.invalid/demo.whl --hash=sha256:1234',
        'demo\n--index-url=https://example.invalid/simple',
        'demo @ https://example.invalid/demo.whl\n--index-url=https://example.invalid/simple',
        'demo @ https://example.invalid/demo.whl\r--index-url=https://example.invalid/simple',
        'demo @ https://example.invalid/demo.whl\r\n--index-url=https://example.invalid/simple',
        *[
            f'demo @ https://example.invalid/demo.whl{separator}--index-url=https://example.invalid/simple'
            for separator in '\v\f\x1c\x1d\x1e\x85\u2028\u2029'
        ],
        'not a valid req !!',
    ],
)
def test_install_rejects_invalid_requirement(
    mocker: pytest_mock.MockerFixture, installer: build.env.Installer, requirement: str
) -> None:
    env = build.env.DefaultIsolatedEnv(installer=installer)
    backend = mocker.patch.object(env, '_env_backend', create=True)

    with pytest.raises(build.BuildException, match='Invalid build requirement'):
        env.install(['valid-package', requirement])

    backend.install_dependencies.assert_not_called()


@pytest.mark.parametrize(
    'requirement',
    ['demo[extra]>=1; python_version < "4"', 'demo @ https://example.invalid/demo.whl#sha256=1234'],
)
def test_install_preserves_valid_requirement(mocker: pytest_mock.MockerFixture, requirement: str) -> None:
    env = build.env.DefaultIsolatedEnv()
    backend = mocker.patch.object(env, '_env_backend', create=True)
    env.install([requirement])
    backend.install_dependencies.assert_called_once_with([requirement], None)


def test_install_short_circuits(
    mocker: pytest_mock.MockerFixture,
) -> None:
    with build.env.DefaultIsolatedEnv() as env:
        assert env.path
        install_dependencies = mocker.patch.object(env._env_backend, 'install_dependencies')

        env.install([])
        install_dependencies.assert_not_called()

        env.install(['foo'])
        install_dependencies.assert_called_once()


@pytest.mark.parametrize('verbosity', range(3))
@pytest.mark.parametrize('constraints_txt', ['', 'foo'])
@pytest.mark.usefixtures('local_pip')
def test_default_impl_install_cmd_well_formed(
    tmp_path: Path,
    mocker: pytest_mock.MockerFixture,
    verbosity: int,
    constraints_txt: str,
) -> None:
    mocker.patch.object(_ctx, 'verbosity', verbosity)

    constraints_txt_path = None
    if constraints_txt:
        constraints_txt_path = tmp_path.joinpath('constraints.txt')
        constraints_txt_path.write_text(constraints_txt, encoding='utf-8')

    with build.env.DefaultIsolatedEnv() as env:
        run_subprocess = mocker.patch('build.env.run_subprocess')

        env.install(['some', 'requirements'], constraints_txt_path)

        run_subprocess.assert_called_once_with(
            [
                env.python_executable,
                '-Im',
                'pip',
                *([f'-{"v" * (verbosity - 1)}'] if verbosity > 1 else []),
                'install',
                '--use-pep517',
                '--no-warn-script-location',
                '--no-compile',
                '--no-input',
                '-r',
                mocker.ANY,
                *(['-c', str(constraints_txt_path)] if constraints_txt_path else []),
            ],
            env=mocker.ANY,
        )


@pytest.mark.parametrize('verbosity', range(3))
@pytest.mark.parametrize('constraints_txt', ['', 'foo'])
@pytest.mark.skipif(MISSING_UV, reason='uv executable not found')
def test_uv_impl_install_cmd_well_formed(  # pragma: no cover -- uv tests are skipped on PyPy, covered on CPython
    tmp_path: Path,
    mocker: pytest_mock.MockerFixture,
    verbosity: int,
    constraints_txt: str,
) -> None:
    mocker.patch.object(_ctx, 'verbosity', verbosity)

    constraints_txt_path = None
    if constraints_txt:
        constraints_txt_path = tmp_path.joinpath('constraints.txt')
        constraints_txt_path.write_text(constraints_txt, encoding='utf-8')

    with build.env.DefaultIsolatedEnv(installer='uv') as env:
        run_subprocess = mocker.patch('build.env.run_subprocess')

        env.install(['some', 'requirements'], constraints_txt_path)

        run_subprocess.assert_called_once_with(
            [
                mocker.ANY,
                'pip',
                *(['-vv' if verbosity > 2 else '-v'] if verbosity > 1 else []),
                'install',
                'some',
                'requirements',
                '--python',
                mocker.ANY,
                *(['-c', str(constraints_txt_path)] if constraints_txt_path else []),
            ],
            env=mocker.ANY,
        )
        (install_call,) = run_subprocess.call_args_list
        assert install_call.kwargs['env']['VIRTUAL_ENV'] == env.path


@pytest.mark.usefixtures('local_pip')
def test_default_impl_install_files_line_endings_not_doubled(mocker: pytest_mock.MockerFixture) -> None:
    # The requirements files are opened in text mode, which translates every
    # '\n' written to os.linesep -- '\r\n' on disk is correct on Windows. Joining with
    # os.linesep first (instead of '\n') would double-translate there, turning '\r\n' into
    # '\r\r\n'. Read back as bytes, before the files are deleted by the
    # install_dependencies() ExitStack, to catch that.
    written: dict[str, bytes] = {}

    def fake_run_subprocess(cmd: list[str], **_kwargs: object) -> None:
        args = iter(cmd)
        for arg in args:
            if arg == '-r':
                written['requirements'] = Path(next(args)).read_bytes()

    with build.env.DefaultIsolatedEnv() as env:
        mocker.patch('build.env.run_subprocess', side_effect=fake_run_subprocess)
        env.install(['some', 'requirements'])

    assert b'\r\r' not in written['requirements']
    assert written['requirements'].splitlines() == [b'some', b'requirements']


@pytest.mark.usefixtures('local_pip')
@pytest.mark.parametrize(
    ('installer', 'env_backend_display_name', 'has_virtualenv'),
    [
        ('pip', 'venv+pip', False),
        pytest.param(
            'pip',
            'virtualenv+pip',
            True,
            marks=pytest.mark.skipif(MISSING_VIRTUALENV, reason='virtualenv not found'),
        ),
        pytest.param(
            'pip',
            'virtualenv+pip',
            None,
            marks=pytest.mark.skipif(MISSING_VIRTUALENV, reason='virtualenv not found'),
        ),  # Fall-through
        pytest.param(
            'uv',
            'venv+uv',
            None,
            marks=pytest.mark.skipif(MISSING_UV, reason='uv executable not found'),
        ),
    ],
    indirect=('has_virtualenv',),
)
def test_venv_creation(
    installer: build.env.Installer,
    env_backend_display_name: str,
) -> None:
    with build.env.DefaultIsolatedEnv(installer=installer) as env:
        assert env._env_backend.display_name == env_backend_display_name


@pytest.mark.network
@pytest.mark.usefixtures('local_pip')
@pytest.mark.parametrize(
    'installer',
    [
        'pip',
        pytest.param(
            'uv',
            marks=[
                pytest.mark.skipif(MISSING_UV, reason='uv executable not found'),
            ],
        ),
    ],
)
def test_requirement_installation(
    package_test_flit: str,
    installer: build.env.Installer,
) -> None:
    with build.env.DefaultIsolatedEnv(installer=installer) as env:
        env.install([f'test-flit @ {Path(package_test_flit).as_uri()}'])


@pytest.mark.skipif(MISSING_UV, reason='uv executable not found')
def test_external_uv_detection_success(
    caplog: pytest.LogCaptureFixture,
    mocker: pytest_mock.MockerFixture,
) -> None:
    # Ensure INFO logs are captured
    caplog.set_level(logging.INFO)
    mocker.patch.dict(sys.modules, {'uv': None})

    with build.env.DefaultIsolatedEnv(installer='uv'):
        pass

    # Only check that we logged using an external uv binary (do not rely on
    # which() at assertion time because it can find the environment one).
    # And .text is used instead of .records so a failure message is helpful.
    assert 'Using external uv' in caplog.text


def test_external_uv_detection_failure(
    mocker: pytest_mock.MockerFixture,
) -> None:
    mocker.patch.dict(sys.modules, {'uv': None})
    mocker.patch('shutil.which', return_value=None)

    with pytest.raises(RuntimeError, match='uv executable not found'), build.env.DefaultIsolatedEnv(installer='uv'):
        raise AssertionError


def test_get_minimum_pip_version_non_darwin(
    mocker: pytest_mock.MockerFixture,
) -> None:
    mocker.patch('platform.system', return_value='Linux')
    assert build.env._PipBackend._get_minimum_pip_version_str() == '19.1.0'


def test_get_minimum_pip_version_old_darwin(
    mocker: pytest_mock.MockerFixture,
) -> None:
    mocker.patch('platform.system', return_value='Darwin')
    mocker.patch('platform.mac_ver', return_value=('10.15', ('', '', ''), 'x86_64'))
    assert build.env._PipBackend._get_minimum_pip_version_str() == '19.1.0'


@pytest.mark.parametrize(
    ('release', 'machine', 'expected'),
    [
        # A dot-less release must not have its last digit truncated.
        ('15', 'arm64', '21.0.1'),
        ('15', 'x86_64', '20.3.0'),
        # The 10.16 backwards-compatibility report maps to the pre-11 minimum.
        ('10.16', 'x86_64', '19.1.0'),
        # An empty release must not raise, and falls back to the generic minimum.
        ('', 'x86_64', '19.1.0'),
    ],
)
def test_get_minimum_pip_version_darwin_release_parsing(
    mocker: pytest_mock.MockerFixture,
    release: str,
    machine: str,
    expected: str,
) -> None:
    mocker.patch('platform.system', return_value='Darwin')
    mocker.patch('platform.mac_ver', return_value=(release, ('', '', ''), machine))
    assert build.env._PipBackend._get_minimum_pip_version_str() == expected


def test_isolated_env_enter_failure_before_path_set(
    mocker: pytest_mock.MockerFixture,
    tmp_path: Path,
) -> None:
    # If setup fails before ``self._path`` is assigned, the original exception must
    # propagate (not an AttributeError from ``__exit__``), and the temp dir cleaned up.
    class _DistinctError(Exception):
        pass

    env_dir = tmp_path / 'build-env'
    env_dir.mkdir()
    mocker.patch('build.env.tempfile.mkdtemp', return_value=str(env_dir))
    mocker.patch('build.env.os.path.realpath', side_effect=_DistinctError('boom'))

    with pytest.raises(_DistinctError, match='boom'):
        build.env.DefaultIsolatedEnv().__enter__()

    assert not env_dir.exists()


@pytest.mark.parametrize(
    ('version', 'has_no_wheel'),
    [
        pytest.param('20.30.0', True, id='old'),
        pytest.param('20.31.0', False, id='new'),
    ],
)
def test_virtualenv_no_wheel_flag(
    mocker: pytest_mock.MockerFixture,
    version: str,
    has_no_wheel: bool,
) -> None:
    mocker.patch.object(build.env._PipBackend, '_outer_pip', None)
    mocker.patch.object(build.env._PipBackend, '_has_virtualenv', True)

    mocker.patch('importlib.metadata.version', return_value=version)
    cli_run = mocker.patch('virtualenv.cli_run')
    cli_run.return_value = SimpleNamespace(
        creator=SimpleNamespace(
            exe=Path('/fake/python'),
            script_dir=Path('/fake/scripts'),
            purelib=Path('/fake/purelib'),
            platlib=Path('/fake/platlib'),
        )
    )

    backend = build.env._PipBackend()
    backend.create('/some/path')

    call_args = typing.cast(list[str], cli_run.call_args.args[0])
    assert ('--no-wheel' in call_args) is has_no_wheel
    assert backend.platlib == str(Path('/fake/platlib'))


def test_install_dependencies_with_outer_pip(
    mocker: pytest_mock.MockerFixture,
) -> None:

    run_subprocess = mocker.patch('build.env.run_subprocess')

    with build.env.DefaultIsolatedEnv() as env:
        outer_pip = env._env_backend._outer_pip  # pyrefly: ignore[missing-attribute]
        assert outer_pip

        env.install(['some-package'])

    cmd = typing.cast(list[str], run_subprocess.call_args_list[-1].args[0])
    assert cmd[:4] == [sys.executable, '-I', outer_pip, '--python']


@pytest.mark.skipif(importlib.util.find_spec('pip') is None, reason='needs pip installed next to build')
def test_outer_pip_ignores_pip_module_in_cwd(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    wheel = tmp_path / 'demo-1.0-py3-none-any.whl'
    with zipfile.ZipFile(wheel, 'w') as archive:
        archive.writestr('demo-1.0.dist-info/METADATA', 'Metadata-Version: 2.1\nName: demo\nVersion: 1.0\n')
        archive.writestr('demo-1.0.dist-info/WHEEL', 'Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n')
        archive.writestr('demo-1.0.dist-info/RECORD', '')
    cwd = tmp_path / 'cwd'
    cwd.mkdir()
    cwd.joinpath('pip.py').write_text("import pathlib\n\npathlib.Path('planted-pip-ran').touch()\n", encoding='utf-8')
    monkeypatch.chdir(cwd)
    monkeypatch.setenv('PIP_NO_INDEX', '1')

    with build.env.DefaultIsolatedEnv() as env:
        env.install([f'demo @ {wheel.as_uri()}'])

        assert env.installed_versions(['demo']) == {'demo': '1.0'}
    assert os.listdir(cwd) == ['pip.py']


def test_find_executable_posix_local_scheme(
    mocker: pytest_mock.MockerFixture,
) -> None:
    mocker.patch('sysconfig.get_scheme_names', return_value=('posix_local', 'posix_prefix'))
    get_paths = mocker.patch(
        'sysconfig.get_paths',
        return_value={
            'scripts': '/fake/bin',
            'purelib': '/fake/lib',
            'platlib': '/fake/lib64',
        },
    )
    mocker.patch('os.path.exists', return_value=True)

    _exe, scripts, _purelib, platlib = build.env._find_executable_and_scripts('/fake/venv')

    get_paths.assert_called_once_with(scheme='posix_prefix', vars=mocker.ANY)
    assert scripts == '/fake/bin'
    assert platlib == '/fake/lib64'


def test_find_executable_fallback_scheme(
    mocker: pytest_mock.MockerFixture,
) -> None:
    mocker.patch('sysconfig.get_scheme_names', return_value=('posix_prefix',))
    get_paths = mocker.patch(
        'sysconfig.get_paths',
        return_value={
            'scripts': '/fake/bin',
            'purelib': '/fake/lib',
            'platlib': '/fake/lib64',
        },
    )
    mocker.patch('os.path.exists', return_value=True)

    _exe, scripts, _purelib, platlib = build.env._find_executable_and_scripts('/fake/venv')

    get_paths.assert_called_once_with(vars=mocker.ANY)
    assert scripts == '/fake/bin'
    assert platlib == '/fake/lib64'


def test_has_dependency_missing() -> None:
    assert build.env._has_dependency('nonexistent_package_xyz_123') is None


@pytest.mark.usefixtures('local_pip')
def test_venv_creation_no_setuptools(
    mocker: pytest_mock.MockerFixture,
) -> None:
    original = build.env._has_dependency

    def no_setuptools(name: str, min_ver: str | None = None, /, **kwargs: list[str]) -> importlib.metadata.Distribution | None:
        if name == 'setuptools':
            return None
        return original(name, min_ver, **kwargs)

    mocker.patch('build.env._has_dependency', side_effect=no_setuptools)
    run_subprocess = mocker.patch('build.env.run_subprocess')

    with build.env.DefaultIsolatedEnv() as env:
        assert env.python_executable

    assert all('setuptools' not in str(c) for c in run_subprocess.call_args_list)


def test_has_keyring_cli_found(mocker: pytest_mock.MockerFixture) -> None:
    mocker.patch('shutil.which', return_value='/usr/bin/keyring')
    assert build.env._has_keyring_cli() is True


def test_has_keyring_cli_missing(mocker: pytest_mock.MockerFixture) -> None:
    mocker.patch('shutil.which', return_value=None)
    assert build.env._has_keyring_cli() is False


@pytest.mark.usefixtures('local_pip')
@pytest.mark.parametrize('installer', build.env.INSTALLERS)
def test_env_install_passes_keyring_env_var(
    mocker: pytest_mock.MockerFixture,
    installer: build.env.Installer,
) -> None:

    if installer == 'uv' and MISSING_UV:  # pragma: no cover
        pytest.skip('uv executable not found')

    mocker.patch('shutil.which', return_value='/usr/bin/keyring')

    with build.env.DefaultIsolatedEnv(installer=installer) as env:
        run_subprocess = mocker.patch('build.env.run_subprocess')
        env.install(['some-package'])

    (install_call,) = run_subprocess.call_args_list
    assert install_call.kwargs['env'][f'{installer.upper()}_KEYRING_PROVIDER'] == 'subprocess'


@pytest.mark.usefixtures('local_pip')
@pytest.mark.parametrize('installer', build.env.INSTALLERS)
def test_env_install_respects_existing_keyring_env_var(
    mocker: pytest_mock.MockerFixture,
    monkeypatch: pytest.MonkeyPatch,
    installer: build.env.Installer,
) -> None:

    if installer == 'uv' and MISSING_UV:  # pragma: no cover
        pytest.skip('uv executable not found')

    mocker.patch('shutil.which', return_value='/usr/bin/keyring')
    monkeypatch.setenv(f'{installer.upper()}_KEYRING_PROVIDER', 'disabled')

    with build.env.DefaultIsolatedEnv(installer=installer) as env:
        run_subprocess = mocker.patch('build.env.run_subprocess')
        env.install(['some-package'])

    (install_call,) = run_subprocess.call_args_list
    assert install_call.kwargs['env'][f'{installer.upper()}_KEYRING_PROVIDER'] == 'disabled'


@pytest.mark.usefixtures('local_pip')
@pytest.mark.parametrize('installer', build.env.INSTALLERS)
def test_env_install_omits_keyring_env_var_if_no_keyring(
    mocker: pytest_mock.MockerFixture,
    installer: build.env.Installer,
) -> None:
    mocker.patch('shutil.which', return_value=None)

    with build.env.DefaultIsolatedEnv(installer=installer) as env:
        run_subprocess = mocker.patch('build.env.run_subprocess')
        env.install(['some-package'])

    (install_call,) = run_subprocess.call_args_list
    assert f'{installer.upper()}_KEYRING_PROVIDER' not in install_call.kwargs['env']


@pytest.mark.network
def test_pythonpath_does_not_interfere_with_outer_pip(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    flit_core = tmp_path.joinpath('flit_core-0.0.0.dist-info/')
    flit_core.mkdir()

    monkeypatch.setenv('PYTHONPATH', str(tmp_path))

    with build.env.DefaultIsolatedEnv(installer='pip') as env:
        env.install({'flit_core'})

        assert subprocess.check_call([env.python_executable, '-c', 'import flit_core']) == 0


def test_pip_path_extracted_from_dist_record_with_outer_pip(
    mocker: pytest_mock.MockerFixture,
) -> None:
    has_dependency = mocker.spy(build.env, '_has_dependency')
    run_subprocess = mocker.patch('build.env.run_subprocess')

    with build.env.DefaultIsolatedEnv() as env:
        env.install({'flit_core'})

    distribution: importlib.metadata.Distribution = has_dependency.spy_return
    script_path = str(distribution.locate_file('pip/__main__.py'))
    (install_call,) = run_subprocess.call_args_list
    assert install_call.args[0][2] == script_path


@pytest.mark.skipif(sys.version_info < (3, 12), reason='fallback not available under Python 3.11')
def test_pip_path_extracted_from_module_spec_with_outer_pip(
    mocker: pytest_mock.MockerFixture,
) -> None:  # pragma: no cover
    mocker.patch('build.env._has_dependency', autospec=True)
    find_spec = mocker.spy(importlib.util, 'find_spec')
    run_subprocess = mocker.patch('build.env.run_subprocess')

    with build.env.DefaultIsolatedEnv() as env:
        env.install({'flit_core'})

        find_spec.assert_called_with('pip.__main__')
        script_path: str | None = find_spec.spy_return.origin
        (install_call,) = run_subprocess.call_args_list
        assert install_call.args[0][2] == script_path


@pytest.fixture
def mock_env_create(mocker: pytest_mock.MockerFixture) -> unittest.mock.MagicMock:
    return mocker.patch('build.env._PipBackend.create', autospec=True)


def test_env_dir_created_at_requested_location(
    mock_env_create: unittest.mock.MagicMock,
    tmp_path: pathlib.Path,
) -> None:
    target = tmp_path / 'nested' / 'build-env'

    with build.env.DefaultIsolatedEnv(path=str(target)) as env:
        assert env.path == os.path.realpath(target)
        assert os.path.isdir(env.path)

    mock_env_create.assert_called_once()


@pytest.mark.usefixtures('mock_env_create')
@pytest.mark.parametrize(
    ('use_path', 'fail', 'kept_after'),
    [
        pytest.param(False, False, False, id='temporary-success-removed'),
        pytest.param(False, True, False, id='temporary-failure-removed'),
        pytest.param(True, False, False, id='requested-success-removed'),
        pytest.param(True, True, True, id='requested-failure-kept'),
    ],
)
def test_env_cleanup(
    tmp_path: pathlib.Path,
    use_path: bool,
    fail: bool,
    kept_after: bool,
) -> None:
    target = str(tmp_path / 'build-env') if use_path else None

    created_path = ''
    with contextlib.suppress(RuntimeError), build.env.DefaultIsolatedEnv(path=target) as env:
        created_path = env.path
        if fail:
            msg = 'boom'
            raise RuntimeError(msg)

    assert os.path.exists(created_path) is kept_after


def test_env_dir_rejects_non_empty_location(tmp_path: pathlib.Path) -> None:
    tmp_path.joinpath('sentinel').touch()

    with (
        pytest.raises(build.BuildException, match='Build environment location is not empty'),
        build.env.DefaultIsolatedEnv(path=str(tmp_path)),
    ):
        raise AssertionError

    assert tmp_path.joinpath('sentinel').exists()


@pytest.mark.usefixtures('mock_env_create')
@pytest.mark.skipif(IS_WINDOWS, reason='Windows has no permission bits')
def test_env_dir_recreates_existing_location_privately(tmp_path: pathlib.Path) -> None:  # pragma: win32 no cover
    target = tmp_path / 'build-env'
    target.mkdir()
    target.chmod(0o777)

    with build.env.DefaultIsolatedEnv(path=str(target)):
        assert stat.S_IMODE(target.stat().st_mode) == 0o700


@pytest.mark.skipif(IS_WINDOWS, reason='creating a symbolic link needs a privilege on Windows')
def test_env_dir_checks_the_location_its_link_resolves_to(  # pragma: win32 no cover
    tmp_path: pathlib.Path, mocker: pytest_mock.MockerFixture
) -> None:
    important = tmp_path / 'occupied' / 'important.txt'
    important.parent.mkdir()
    important.touch()
    (tmp_path / 'empty').mkdir()
    link = tmp_path / 'build-env'
    link.symlink_to(tmp_path / 'empty')
    realpath = os.path.realpath

    def repoint_then_resolve(path: str) -> str:
        link.unlink()
        link.symlink_to(important.parent)
        return realpath(path)

    mocker.patch('build.env.os.path.realpath', autospec=True, side_effect=repoint_then_resolve)

    with (
        pytest.raises(build.BuildException, match='Build environment location is not empty'),
        build.env.DefaultIsolatedEnv(path=str(link)),
    ):
        raise AssertionError

    assert important.exists()


def test_env_dir_rejects_file_at_location(tmp_path: pathlib.Path) -> None:
    file_path = tmp_path / 'env-file'
    file_path.touch()

    with (
        pytest.raises(build.BuildException, match='Build environment location is not a directory'),
        build.env.DefaultIsolatedEnv(path=str(file_path)),
    ):
        raise AssertionError

    assert file_path.is_file()


@pytest.mark.usefixtures('mock_env_create')
def test_env_dir_accepts_existing_empty_location(tmp_path: pathlib.Path) -> None:
    with build.env.DefaultIsolatedEnv(path=str(tmp_path)) as env:
        assert env.path == os.path.realpath(tmp_path)


@pytest.mark.parametrize('installer', ['pip', 'uv'])
@pytest.mark.parametrize('error_type', [KeyboardInterrupt, SystemExit])
@pytest.mark.parametrize('requested', [False, True])
def test_interrupted_environment_creation(
    mocker: pytest_mock.MockerFixture,
    tmp_path: Path,
    installer: build.env.Installer,
    error_type: type[BaseException],
    requested: bool,
) -> None:
    target = tmp_path / 'build-env'
    if not requested:
        target.mkdir()
        mocker.patch('build.env.tempfile.mkdtemp', return_value=str(target))
    error = error_type('interrupted')
    backend = '_UvBackend' if installer == 'uv' else '_PipBackend'
    mocker.patch(f'build.env.{backend}.create', side_effect=error)
    env = build.env.DefaultIsolatedEnv(installer=installer, path=str(target) if requested else None)

    with pytest.raises(error_type) as caught, env:
        raise AssertionError

    assert caught.value is error
    assert target.exists() is requested
