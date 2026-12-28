# SPDX-License-Identifier: Apache-2.0
# Copyright 2016-2021 The Meson development team

from __future__ import annotations

import subprocess
import tempfile
import textwrap
import os
import shutil
import functools
import threading
import sys
from itertools import chain
from unittest import mock, skipIf, SkipTest, TestCase
from pathlib import Path, PurePath
import typing as T

import mesonbuild.mlog
import mesonbuild.depfile
import mesonbuild.dependencies.factory
import mesonbuild.envconfig
import mesonbuild.environment
import mesonbuild.coredata
import mesonbuild.modules.gnome
from mesonbuild import mesonlib
from mesonbuild import machinefile

from mesonbuild.mesonlib import (
    MachineChoice, is_windows, is_osx, is_cygwin, is_haiku, is_sunos
)
from mesonbuild.compilers import (
    detect_swift_compiler, compiler_from_language
)
import mesonbuild.modules.pkgconfig


from run_tests import (
    Backend,
    get_fake_env
)

from .baseplatformtests import BasePlatformTests
from .helpers import (
    skip_if_not_language, skipIfNoExecutable, get_classpath, skip_if_env_set
)

@functools.lru_cache()
def is_real_gnu_compiler(path):
    '''
    Check if the gcc we have is a real gcc and not a macOS wrapper around clang
    '''
    if not path:
        return False
    out = subprocess.check_output([path, '--version'], encoding='utf-8', universal_newlines=True, stderr=subprocess.STDOUT)
    return 'Free Software Foundation' in out

cross_dir = Path(__file__).parent.parent / 'cross'

class MachineFileStoreTests(TestCase):

    def test_loading(self):
        store = machinefile.MachineFileStore([cross_dir / 'ubuntu-armhf.txt'], [], str(cross_dir))
        self.assertIsNotNone(store)

    def test_home_variable(self):
        """Test that ~ expands to the user's home directory."""
        with tempfile.NamedTemporaryFile(mode='w', suffix='.ini', delete=False) as f:
            f.write(textwrap.dedent('''\
                [constants]
                toolchain = ~ / 'sdk'

                [binaries]
                c = ~ / 'bin' / 'gcc'
                cpp = toolchain / 'bin' / 'g++'
                '''))
            fname = f.name

        try:
            parser = machinefile.MachineFileParser([fname], '/tmp')
            if sys.platform in ('linux', 'darwin'):
                home = PurePath(os.environ['HOME'])
            elif sys.platform in ('win32', 'cygwin'):
                # Even with MSYS2 and Cygwin, we must use the windows-native homedir
                # https://github.com/mesonbuild/meson/pull/15524#issuecomment-3864016608
                if 'USER' not in os.environ:
                    raise SkipTest('No USER in env')
                home = PurePath('C:\\', 'Users', os.environ['USER'])
            else:
                raise SkipTest('Don\'t know how to get homedir')

            # Check that ~ expands correctly in binaries section
            self.assertEqual(parser.sections['binaries']['c'], str(home / 'bin' / 'gcc'))
            self.assertEqual(parser.sections['binaries']['cpp'], str(home / 'sdk' / 'bin' / 'g++'))
        finally:
            os.unlink(fname)

class SubprojectsUpdateTests(TestCase):

    def test_subprojects_update_relpath_cross_mount(self):
        """msubprojects.run() must not crash with an unhandled ValueError
        when os.path.relpath() cannot compute a relative path (as happens
        on Windows when the source directory is on a different mount/UNC
        share than the current working directory)."""
        import mesonbuild.msubprojects as msubprojects

        with tempfile.TemporaryDirectory() as tmpdir:
            options = mock.Mock()
            options.sourcedir = tmpdir
            options.allow_insecure = False

            def raising_relpath(*args, **kwargs):
                raise ValueError("path is on mount 'Z:', start on mount 'C:'")

            with mock.patch('os.path.relpath', side_effect=raising_relpath):
                # No meson.build in tmpdir, so run() should reach the
                # "does not seem to be a Meson source directory" error
                # path and return 1, rather than raising ValueError.
                result = msubprojects.run(options)
            self.assertEqual(result, 1)

class NativeFileTests(BasePlatformTests):

    def setUp(self):
        super().setUp()
        self.testcase = os.path.join(self.unit_test_dir, '46 native file binary')
        self.current_config = 0
        self.current_wrapper = 0

    def helper_create_native_file(self, values: T.Dict[str, T.Dict[str, T.Union[str, int, float, bool, T.Sequence[T.Union[str, int, float, bool]]]]]) -> str:
        """Create a config file as a temporary file.

        values should be a nested dictionary structure of {section: {key:
        value}}
        """
        filename = os.path.join(self.builddir, f'generated{self.current_config}.config')
        self.current_config += 1
        with open(filename, 'wt', encoding='utf-8') as f:
            for section, entries in values.items():
                f.write(f'[{section}]\n')
                for k, v in entries.items():
                    if isinstance(v, (bool, int, float)):
                        f.write(f"{k}={v}\n")
                    elif isinstance(v, str):
                        f.write(f"{k}='{v}'\n")
                    else:
                        f.write("{}=[{}]\n".format(k, ', '.join([f"'{w}'" for w in v])))
        return filename

    def helper_create_binary_wrapper(self, binary, dir_=None, extra_args=None, **kwargs):
        """Creates a wrapper around a binary that overrides specific values."""
        filename = os.path.join(dir_ or self.builddir, f'binary_wrapper{self.current_wrapper}.py')
        extra_args = extra_args or {}
        self.current_wrapper += 1
        if is_haiku():
            chbang = '#!/bin/env python3'
        else:
            chbang = '#!/usr/bin/env python3'

        with open(filename, 'wt', encoding='utf-8') as f:
            f.write(textwrap.dedent('''\
                {}
                import argparse
                import subprocess
                import sys

                def main():
                    parser = argparse.ArgumentParser()
                '''.format(chbang)))
            for name in chain(extra_args, kwargs):
                f.write('    parser.add_argument("-{0}", "--{0}", action="store_true")\n'.format(name))
            f.write('    args, extra_args = parser.parse_known_args()\n')
            for name, value in chain(extra_args.items(), kwargs.items()):
                f.write(f'    if args.{name}:\n')
                f.write('        print("{}", file=sys.{})\n'.format(value, kwargs.get('outfile', 'stdout')))
                f.write('        sys.exit(0)\n')
            f.write(textwrap.dedent('''
                    ret = subprocess.run(
                        ["{}"] + extra_args,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE)
                    print(ret.stdout.decode('utf-8'))
                    print(ret.stderr.decode('utf-8'), file=sys.stderr)
                    sys.exit(ret.returncode)

                if __name__ == '__main__':
                    main()
                '''.format(binary)))

        if not is_windows():
            os.chmod(filename, 0o755)
            return filename

        # On windows we need yet another level of indirection, as cmd cannot
        # invoke python files itself, so instead we generate a .bat file, which
        # invokes our python wrapper
        batfile = os.path.join(self.builddir, f'binary_wrapper{self.current_wrapper}.bat')
        with open(batfile, 'wt', encoding='utf-8') as f:
            f.write(fr'@{sys.executable} {filename} %*')
        return batfile

    def helper_for_compiler(self, lang, cb, for_machine = MachineChoice.HOST):
        """Helper for generating tests for overriding compilers for languages
        with more than one implementation, such as C, C++, ObjC, ObjC++, and D.
        """
        env = get_fake_env()
        getter = lambda: compiler_from_language(env, lang, for_machine)
        cc = getter()
        binary, newid = cb(cc)
        env.binaries[for_machine].binaries[lang] = binary
        compiler = getter()
        self.assertEqual(compiler.id, newid)

    def test_multiple_native_files_override(self):
        wrapper = self.helper_create_binary_wrapper('bash', version='foo')
        config = self.helper_create_native_file({'binaries': {'bash': wrapper}})
        wrapper = self.helper_create_binary_wrapper('bash', version='12345')
        config2 = self.helper_create_native_file({'binaries': {'bash': wrapper}})
        self.init(self.testcase, extra_args=[
            '--native-file', config, '--native-file', config2,
            '-Dcase=find_program'])

    # This test hangs on cygwin.
    @skipIf(os.name != 'posix' or is_cygwin(), 'Uses fifos, which are not available on non Unix OSes.')
    def test_native_file_is_pipe(self):
        fifo = os.path.join(self.builddir, 'native.file')
        os.mkfifo(fifo)
        with tempfile.TemporaryDirectory() as d:
            wrapper = self.helper_create_binary_wrapper('bash', d, version='12345')

            def filler():
                with open(fifo, 'w', encoding='utf-8') as f:
                    f.write('[binaries]\n')
                    f.write(f"bash = '{wrapper}'\n")

            thread = threading.Thread(target=filler)
            thread.start()

            self.init(self.testcase, extra_args=['--native-file', fifo, '-Dcase=find_program'])

            thread.join()
            os.unlink(fifo)

            self.init(self.testcase, extra_args=['--wipe'])

    def test_multiple_native_files(self):
        wrapper = self.helper_create_binary_wrapper('bash', version='12345')
        config = self.helper_create_native_file({'binaries': {'bash': wrapper}})
        wrapper = self.helper_create_binary_wrapper('python')
        config2 = self.helper_create_native_file({'binaries': {'python': wrapper}})
        self.init(self.testcase, extra_args=[
            '--native-file', config, '--native-file', config2,
            '-Dcase=find_program'])

    def _simple_test(self, case, binary, entry=None):
        wrapper = self.helper_create_binary_wrapper(binary, version='12345')
        config = self.helper_create_native_file({'binaries': {entry or binary: wrapper}})
        self.init(self.testcase, extra_args=['--native-file', config, f'-Dcase={case}'])

    def test_find_program(self):
        self._simple_test('find_program', 'bash')

    def test_find_program_machine_file_version(self):
        old = self.helper_create_binary_wrapper('unused', version='1.0', release='1.0')
        new = self.helper_create_binary_wrapper('unused', version='2.0', release='4.0')
        system = self.helper_create_binary_wrapper('unused', version='3.0', release='5.0')
        config = self.helper_create_native_file({'binaries': {
            'meson-test-old': old,
            'meson-test-new': new,
            'meson-test-missing': 'meson-test-nonexistent-command',
            'meson-test-python3': old,
        }})
        cases = [
            ('unsuitable configured program',
             "'meson-test-old', version: '>=2.0', required: false",
             'assert(not prog.found())'),
            ('required unsuitable configured program',
             "'meson-test-old', version: '>=2.0'", None),
            ('unsuitable configured program with disabler',
             "'meson-test-old', version: '>=2.0', required: false, disabler: true",
             'assert(is_disabler(prog))'),
            ('next configured alternative',
             "'meson-test-old', 'meson-test-new', version: '>=2.0'",
             "assert(run_command(prog, '--version', check: true).stdout().strip() == '2.0')"),
            ('next unconfigured alternative',
             "'meson-test-old', 'meson-test-unconfigured', version: '>=2.0'",
             "assert(run_command(prog, '--version', check: true).stdout().strip() == '3.0')"),
            ('suitable configured program',
             "'meson-test-new', version: '>=2.0'",
             "assert(run_command(prog, '--version', check: true).stdout().strip() == '2.0')"),
            ('unconfigured alternative before configured alternative',
             "'meson-test-unconfigured', 'meson-test-new', version: '>=2.0'",
             "assert(run_command(prog, '--version', check: true).stdout().strip() == '3.0')"),
            ('unconfigured alternative first without version requirement',
             "'meson-test-unconfigured', 'meson-test-new'",
             "assert(run_command(prog, '--version', check: true).stdout().strip() == '3.0')"),
            ('configured python3 does not fall back to the current interpreter',
             "'meson-test-python3', version: '>=2.0', required: false",
             'assert(not prog.found())'),
            ('custom version argument',
             "'meson-test-old', 'meson-test-new', version: '>=4.0', version_argument: '--release'",
             "assert(run_command(prog, '--release', check: true).stdout().strip() == '4.0')"),
            ('custom version argument for unconfigured alternative',
             "'meson-test-old', 'meson-test-unconfigured', version: '>=5.0', version_argument: '--release'",
             "assert(run_command(prog, '--release', check: true).stdout().strip() == '5.0')"),
            ('missing configured program',
             "'meson-test-missing', version: '>=2.0', required: false",
             'assert(not prog.found())'),
            ('missing configured program with alternative',
             "'meson-test-missing', 'meson-test-new', version: '>=2.0'",
             "assert(run_command(prog, '--version', check: true).stdout().strip() == '2.0')"),
        ]
        with tempfile.TemporaryDirectory() as d:
            bindir = Path(d) / 'bin'
            bindir.mkdir()
            # Every configured name also has a newer program on PATH. A
            # machine-file binding must prevent searching PATH for that name.
            for name in ('old', 'new', 'missing', 'unconfigured'):
                suffix = '.bat' if is_windows() else ''
                shutil.copyfile(system, bindir / f'meson-test-{name}{suffix}')
                if not is_windows():
                    (bindir / f'meson-test-{name}').chmod(0o755)
            env = {'PATH': str(bindir) + os.pathsep + os.environ['PATH']}
            for name, args, assertion in cases:
                with self.subTest(name):
                    self.new_builddir()
                    (Path(d) / 'meson.build').write_text(
                        "project('machine-file program versions')\n"
                        f'prog = find_program({args})\n' + (assertion or ''),
                        encoding='utf-8')
                    if assertion is None:
                        with self.assertRaises(subprocess.CalledProcessError) as cm:
                            self.init(d, extra_args=['--native-file', config], override_envvars=env)
                        self.assertIn("Program 'meson-test-old' not found or not executable", cm.exception.output)
                    else:
                        self.init(d, extra_args=['--native-file', config], override_envvars=env)

    @skipIfNoExecutable('llvm-config')
    def test_config_tool_dep(self):
        # Do the skip at this level to avoid screwing up the cache
        if mesonbuild.envconfig.detect_msys2_arch():
            raise SkipTest('Skipped due to problems with LLVM on MSYS2')
        self._simple_test('config_dep', 'llvm-config')

    def test_python3_module(self):
        self._simple_test('python3', 'python3')

    def test_python_module(self):
        if is_windows():
            # Bat adds extra crap to stdout, so the version check logic in the
            # python module breaks. This is fine on other OSes because they
            # don't need the extra indirection.
            raise SkipTest('bat indirection breaks internal sanity checks.')
        elif is_osx():
            binary = 'python'
            if not shutil.which(binary):
                raise SkipTest('Not running Python2 tests because it was not found.')
        else:
            binary = 'python2'
            if not shutil.which(binary):
                raise SkipTest('Not running Python2 tests because it was not found.')

            # We not have python2, check for it
            for v in ['2', '2.7', '-2.7']:
                try:
                    rc = subprocess.call(['pkg-config', '--cflags', f'python{v}'],
                                         stdout=subprocess.DEVNULL,
                                         stderr=subprocess.DEVNULL)
                except FileNotFoundError:
                    raise SkipTest('Not running Python 2 tests because pkg-config not found.')
                if rc == 0:
                    break
            else:
                raise SkipTest('Not running Python 2 tests because dev packages not installed.')
        self._simple_test('python', binary, entry='python')

    @skipIf(is_windows(), 'Setting up multiple compilers on windows is hard')
    @skip_if_env_set('CC')
    def test_c_compiler(self):
        def cb(comp):
            if comp.id == 'gcc':
                if not shutil.which('clang'):
                    raise SkipTest('Only one compiler found, cannot test.')
                return 'clang', 'clang'
            if not is_real_gnu_compiler(shutil.which('gcc')):
                raise SkipTest('Only one compiler found, cannot test.')
            return 'gcc', 'gcc'
        self.helper_for_compiler('c', cb)

    @skipIf(is_windows(), 'Setting up multiple compilers on windows is hard')
    @skip_if_env_set('CXX')
    def test_cpp_compiler(self):
        def cb(comp):
            if comp.id == 'gcc':
                if not shutil.which('clang++'):
                    raise SkipTest('Only one compiler found, cannot test.')
                return 'clang++', 'clang'
            if not is_real_gnu_compiler(shutil.which('g++')):
                raise SkipTest('Only one compiler found, cannot test.')
            return 'g++', 'gcc'
        self.helper_for_compiler('cpp', cb)

    @skip_if_not_language('objc')
    @skip_if_env_set('OBJC')
    def test_objc_compiler(self):
        def cb(comp):
            if comp.id == 'gcc':
                if not shutil.which('clang'):
                    raise SkipTest('Only one compiler found, cannot test.')
                return 'clang', 'clang'
            if not is_real_gnu_compiler(shutil.which('gcc')):
                raise SkipTest('Only one compiler found, cannot test.')
            return 'gcc', 'gcc'
        try:
            self.helper_for_compiler('objc', cb)
        except mesonlib.EnvironmentException as e:
            if 'GCC was not built with support for objective-c' in str(e):
                raise SkipTest("GCC doesn't support objective-c, test cannot run")
            raise

    @skip_if_not_language('objcpp')
    @skip_if_env_set('OBJCXX')
    def test_objcpp_compiler(self):
        def cb(comp):
            if comp.id == 'gcc':
                if not shutil.which('clang++'):
                    raise SkipTest('Only one compiler found, cannot test.')
                return 'clang++', 'clang'
            if not is_real_gnu_compiler(shutil.which('g++')):
                raise SkipTest('Only one compiler found, cannot test.')
            return 'g++', 'gcc'
        try:
            self.helper_for_compiler('objcpp', cb)
        except mesonlib.EnvironmentException as e:
            if 'GCC was not built with support for objective-c++' in str(e):
                raise SkipTest("G++ doesn't support objective-c++, test cannot run")
            raise

    @skip_if_not_language('d')
    @skip_if_env_set('DC')
    def test_d_compiler(self):
        def cb(comp):
            if comp.id == 'dmd':
                if shutil.which('ldc'):
                    return 'ldc', 'ldc'
                elif shutil.which('gdc'):
                    return 'gdc', 'gdc'
                else:
                    raise SkipTest('No alternative dlang compiler found.')
            if shutil.which('dmd'):
                return 'dmd', 'dmd'
            raise SkipTest('No alternative dlang compiler found.')
        self.helper_for_compiler('d', cb)

    @skip_if_not_language('cs')
    @skip_if_env_set('CSC')
    def test_cs_compiler(self):
        def cb(comp):
            if comp.id == 'csc':
                if not shutil.which('mcs'):
                    raise SkipTest('No alternate C# implementation.')
                return 'mcs', 'mcs'
            if not shutil.which('csc'):
                raise SkipTest('No alternate C# implementation.')
            return 'csc', 'csc'
        self.helper_for_compiler('cs', cb)

    @skip_if_not_language('fortran')
    @skip_if_env_set('FC')
    def test_fortran_compiler(self):
        def cb(comp):
            if comp.id == 'lcc':
                if shutil.which('lfortran'):
                    return 'lfortran', 'lcc'
                raise SkipTest('No alternate Fortran implementation.')
            elif comp.id == 'gcc':
                if shutil.which('ifort'):
                    # There is an ICC for windows (windows build, linux host),
                    # but we don't support that ATM so let's not worry about it.
                    if is_windows():
                        return 'ifort', 'intel-cl'
                    return 'ifort', 'intel'
                elif shutil.which('flang'):
                    # No better idea than copying what mesonbuild/compilers/detect.py
                    # does, and look at the same help strings.
                    help_out = subprocess.run(['flang', '--help'], capture_output=True,
                                              text=True, check=False).stdout
                    if 'flang LLVM compiler' in help_out:
                        return 'flang', 'llvm-flang'
                    out = subprocess.run(['flang', '--version'], capture_output=True,
                                         text=True, check=False).stdout
                    if 'flang-new' in out:
                        return 'flang', 'llvm-flang'
                    return 'flang', 'flang'
                elif shutil.which('pgfortran'):
                    return 'pgfortran', 'pgi'
                # XXX: there are several other fortran compilers meson
                # supports, but I don't have any of them to test with
                raise SkipTest('No alternate Fortran implementation.')
            if not shutil.which('gfortran'):
                raise SkipTest('No alternate Fortran implementation.')
            return 'gfortran', 'gcc'
        self.helper_for_compiler('fortran', cb)

    def _single_implementation_compiler(self, lang: str, binary: str, version_str: str, version: str) -> None:
        """Helper for languages with a single (supported) implementation.

        Builds a wrapper around the compiler to override the version.
        """
        wrapper = self.helper_create_binary_wrapper(binary, version=version_str)
        env = get_fake_env()
        env.binaries[MachineChoice.HOST].binaries[lang] = [wrapper]
        compiler = compiler_from_language(env, lang, MachineChoice.HOST)
        self.assertEqual(compiler.version, version)

    @skip_if_not_language('vala')
    @skip_if_env_set('VALAC')
    def test_vala_compiler(self):
        self._single_implementation_compiler(
            'vala', 'valac', 'Vala 1.2345', '1.2345')

    @skip_if_not_language('rust')
    @skip_if_env_set('RUSTC')
    def test_rust_compiler(self):
        self._single_implementation_compiler(
            'rust', 'rustc', 'rustc 1.2345', '1.2345')

    @skip_if_not_language('java')
    def test_java_compiler(self):
        self._single_implementation_compiler(
            'java', 'javac', 'javac 9.99.77', '9.99.77')

    @skip_if_not_language('java')
    def test_java_classpath(self):
        if self.backend is not Backend.ninja:
            raise SkipTest('Jar is only supported with Ninja')
        testdir = os.path.join(self.unit_test_dir, '112 classpath')
        self.init(testdir)
        self.build()
        one_build_path = get_classpath(os.path.join(self.builddir, 'one.jar'))
        self.assertIsNone(one_build_path)
        two_build_path = get_classpath(os.path.join(self.builddir, 'two.jar'))
        self.assertEqual(two_build_path, 'one.jar')
        self.install()
        one_install_path = get_classpath(os.path.join(self.installdir, 'usr/bin/one.jar'))
        self.assertIsNone(one_install_path)
        two_install_path = get_classpath(os.path.join(self.installdir, 'usr/bin/two.jar'))
        self.assertIsNone(two_install_path)

    @skip_if_not_language('swift')
    def test_swift_compiler(self):
        wrapper = self.helper_create_binary_wrapper(
            'swiftc', version='Swift 1.2345', outfile='stderr',
            extra_args={'Xlinker': 'macosx_version. PROJECT:ld - 1.2.3'})
        env = get_fake_env()
        env.binaries[MachineChoice.HOST].binaries['swift'] = [wrapper]
        compiler = detect_swift_compiler(env, MachineChoice.HOST)
        self.assertEqual(compiler.version, '1.2345')

    def test_native_file_dirs(self):
        testcase = os.path.join(self.unit_test_dir, '59 native file override')
        self.init(testcase, default_args=False,
                  extra_args=['--native-file', os.path.join(testcase, 'nativefile')])

    def test_native_file_dirs_overridden(self):
        testcase = os.path.join(self.unit_test_dir, '59 native file override')
        self.init(testcase, default_args=False,
                  extra_args=['--native-file', os.path.join(testcase, 'nativefile'),
                              '-Ddef_libdir=liblib', '-Dlibdir=liblib'])

    def test_compile_sys_path(self):
        """Compiling with a native file stored in a system path works.

        There was a bug which caused the paths to be stored incorrectly and
        would result in ninja invoking meson in an infinite loop. This tests
        for that by actually invoking ninja.
        """
        testcase = os.path.join(self.common_test_dir, '1 trivial')

        # It really doesn't matter what's in the native file, just that it exists
        config = self.helper_create_native_file({'binaries': {'bash': 'false'}})

        self.init(testcase, extra_args=['--native-file', config])
        self.build()

    def test_user_options(self):
        testcase = os.path.join(self.common_test_dir, '40 options')
        for opt, value in [('testoption', 'some other val'), ('other_one', True),
                           ('combo_opt', 'one'), ('array_opt', ['two']),
                           ('integer_opt', 0),
                           ('CaseSenSiTivE', 'SOME other Value'),
                           ('CASESENSITIVE', 'some other Value')]:
            config = self.helper_create_native_file({'project options': {opt: value}})
            with self.assertRaises(subprocess.CalledProcessError) as cm:
                self.init(testcase, extra_args=['--native-file', config])
                self.assertRegex(cm.exception.stdout, r'Incorrect value to [a-z]+ option')

    def test_user_options_command_line_overrides(self):
        testcase = os.path.join(self.common_test_dir, '40 options')
        config = self.helper_create_native_file({'project options': {'other_one': True}})
        self.init(testcase, extra_args=['--native-file', config, '-Dother_one=false'])

    def test_user_options_subproject(self):
        testcase = os.path.join(self.unit_test_dir, '78 user options for subproject')

        s = os.path.join(testcase, 'subprojects')
        if not os.path.exists(s):
            os.mkdir(s)
        s = os.path.join(s, 'sub')
        if not os.path.exists(s):
            sub = os.path.join(self.common_test_dir, '40 options')
            shutil.copytree(sub, s)

        for opt, value in [('testoption', 'some other val'), ('other_one', True),
                           ('combo_opt', 'one'), ('array_opt', ['two']),
                           ('integer_opt', 0)]:
            config = self.helper_create_native_file({'sub:project options': {opt: value}})
            with self.assertRaises(subprocess.CalledProcessError) as cm:
                self.init(testcase, extra_args=['--native-file', config])
                self.assertRegex(cm.exception.stdout, r'Incorrect value to [a-z]+ option')

    def test_option_bool(self):
        # Bools are allowed to be unquoted
        testcase = os.path.join(self.common_test_dir, '1 trivial')
        config = self.helper_create_native_file({'built-in options': {'werror': True}})
        self.init(testcase, extra_args=['--native-file', config])
        configuration = self.introspect('--buildoptions')
        for each in configuration:
            # Test that no-per subproject options are inherited from the parent
            if 'werror' in each['name']:
                self.assertEqual(each['value'], True)
                break
        else:
            self.fail('Did not find werror in build options?')

    def test_option_integer(self):
        # Bools are allowed to be unquoted
        testcase = os.path.join(self.common_test_dir, '1 trivial')
        config = self.helper_create_native_file({'built-in options': {'unity_size': 100}})
        self.init(testcase, extra_args=['--native-file', config])
        configuration = self.introspect('--buildoptions')
        for each in configuration:
            # Test that no-per subproject options are inherited from the parent
            if 'unity_size' in each['name']:
                self.assertEqual(each['value'], 100)
                break
        else:
            self.fail('Did not find unity_size in build options?')

    def test_builtin_options(self):
        testcase = os.path.join(self.common_test_dir, '2 cpp')
        config = self.helper_create_native_file({'built-in options': {'cpp_std': 'c++14'}})

        self.init(testcase, extra_args=['--native-file', config])
        configuration = self.introspect('--buildoptions')
        for each in configuration:
            if each['name'] == 'cpp_std':
                self.assertEqual(each['value'], 'c++14')
                break
        else:
            self.fail('Did not find werror in build options?')

    def test_builtin_options_backend(self):
        # Backend options from the machine file must exist for the backend
        # that is in use, like those from the command line.
        if self.backend is not Backend.ninja:
            raise SkipTest('Test uses options of the Ninja backend')
        testcase = os.path.join(self.common_test_dir, '1 trivial')

        config = self.helper_create_native_file({'built-in options': {'backend_max_links': 2}})
        self.init(testcase, extra_args=['--native-file', config])
        self.assertEqual(self.getconf('backend_max_links'), 2)

        self.new_builddir()
        config = self.helper_create_native_file({'built-in options': {'backend_startup_project': 'foo'}})
        with self.assertRaises(subprocess.CalledProcessError) as cm:
            self.init(testcase, extra_args=['--native-file', config])
        self.assertIn('Unknown option', cm.exception.stdout)

    def test_builtin_options_conf_overrides_env(self):
        testcase = os.path.join(self.common_test_dir, '2 cpp')
        config = self.helper_create_native_file({'built-in options': {'pkg_config_path': '/foo'}})

        self.init(testcase, extra_args=['--native-file', config], override_envvars={'PKG_CONFIG_PATH': '/bar'})
        configuration = self.introspect('--buildoptions')
        for each in configuration:
            if each['name'] == 'pkg_config_path':
                self.assertEqual(each['value'], ['/foo'])
                break
        else:
            self.fail('Did not find pkg_config_path in build options?')

    def test_builtin_options_subprojects(self):
        testcase = os.path.join(self.common_test_dir, '98 subproject subdir')
        config = self.helper_create_native_file({'built-in options': {'default_library': 'both', 'c_args': ['-Dfoo']}, 'sub:built-in options': {'default_library': 'static'}})

        self.init(testcase, extra_args=['--native-file', config])
        configuration = self.introspect('--buildoptions')
        found = 0
        for each in configuration:
            # Test that no-per subproject options are inherited from the parent
            if 'c_args' in each['name']:
                # This path will be hit twice, once for build and once for host,
                self.assertEqual(each['value'], ['-Dfoo'])
                found += 1
            elif each['name'] == 'default_library':
                self.assertEqual(each['value'], 'both')
                found += 1
            elif each['name'] == 'sub:default_library':
                self.assertEqual(each['value'], 'static')
                found += 1
        self.assertEqual(found, 3, 'Did not find all three sections')

    def test_builtin_options_machinefile_overrides_subproject(self):
        # The buildfile says subproject(... default_library: static), the machinefile overrides it
        testcase = os.path.join(self.common_test_dir, '223 persubproject options')
        config = self.helper_create_native_file({'sub2:built-in options': {'default_library': 'shared'}})

        with self.assertRaises((RuntimeError, subprocess.CalledProcessError)) as cm:
            self.init(testcase, extra_args=['--native-file', config])
            if isinstance(cm, RuntimeError):
                check = str(cm.exception)
            else:
                check = cm.exception.stdout
            self.assertIn(check, 'Parent should override default_library')

    def test_builtin_options_machinefile_global_loses_over_subproject(self):
        # The buildfile says subproject(... default_library: static), ensure that it overrides the machinefile
        testcase = os.path.join(self.common_test_dir, '223 persubproject options')
        config = self.helper_create_native_file({'built-in options': {'default_library': 'both'}})
        self.init(testcase, extra_args=['--native-file', config])

    def test_builtin_options_compiler_properties(self):
        # the properties section can have lang_args, and those need to be
        # overwritten by the built-in options
        testcase = os.path.join(self.common_test_dir, '1 trivial')
        config = self.helper_create_native_file({
            'built-in options': {'c_args': ['-DFOO']},
            'properties': {'c_args': ['-DBAR']},
        })

        self.init(testcase, extra_args=['--native-file', config])
        configuration = self.introspect('--buildoptions')
        for each in configuration:
            if each['name'] == 'c_args':
                self.assertEqual(each['value'], ['-DFOO'])
                break
        else:
            self.fail('Did not find c_args in build options?')

    def test_builtin_options_compiler_properties_legacy(self):
        # The legacy placement in properties is still valid if a 'built-in
        # options' setting is present, but doesn't have the lang_args
        testcase = os.path.join(self.common_test_dir, '1 trivial')
        config = self.helper_create_native_file({
            'built-in options': {'default_library': 'static'},
            'properties': {'c_args': ['-DBAR']},
        })

        self.init(testcase, extra_args=['--native-file', config])
        configuration = self.introspect('--buildoptions')
        for each in configuration:
            if each['name'] == 'c_args':
                self.assertEqual(each['value'], ['-DBAR'])
                break
        else:
            self.fail('Did not find c_args in build options?')

    def test_builtin_options_paths(self):
        # the properties section can have lang_args, and those need to be
        # overwritten by the built-in options
        testcase = os.path.join(self.common_test_dir, '1 trivial')
        config = self.helper_create_native_file({
            'built-in options': {'bindir': 'foo'},
            'paths': {'bindir': 'bar'},
        })

        self.init(testcase, extra_args=['--native-file', config])
        configuration = self.introspect('--buildoptions')
        for each in configuration:
            if each['name'] == 'bindir':
                self.assertEqual(each['value'], 'foo')
                break
        else:
            self.fail('Did not find bindir in build options?')

    def test_builtin_options_paths_legacy(self):
        testcase = os.path.join(self.common_test_dir, '1 trivial')
        config = self.helper_create_native_file({
            'built-in options': {'default_library': 'static'},
            'paths': {'bindir': 'bar'},
        })

        self.init(testcase, extra_args=['--native-file', config])
        configuration = self.introspect('--buildoptions')
        for each in configuration:
            if each['name'] == 'bindir':
                self.assertEqual(each['value'], 'bar')
                break
        else:
            self.fail('Did not find bindir in build options?')

    @skip_if_not_language('rust')
    def test_bindgen_clang_arguments(self) -> None:
        if self.backend is not Backend.ninja:
            raise SkipTest('Rust is only supported with Ninja')

        testcase = os.path.join(self.rust_test_dir, '12 bindgen')
        config = self.helper_create_native_file({
            'properties': {'bindgen_clang_arguments': 'sentinel'}
        })

        self.init(testcase, extra_args=['--native-file', config])
        targets: T.List[T.Dict[str, T.Any]] = self.introspect('--targets')
        for t in targets:
            if t['id'].startswith('rustmod-bindgen'):
                args: T.List[str] = t['target_sources'][0]['compiler']
                self.assertIn('sentinel', args, msg="Did not find machine file value")
                cargs_start = args.index('--')
                sent_arg = args.index('sentinel')
                self.assertLess(cargs_start, sent_arg, msg='sentinel argument does not come after "--"')
                break
        else:
            self.fail('Did not find a bindgen target')


class CrossFileTests(BasePlatformTests):

    """Tests for cross file functionality not directly related to
    cross compiling.

    This is mainly aimed to testing overrides from cross files.
    """

    def setUp(self):
        super().setUp()
        self.current_config = 0
        self.current_wrapper = 0

    def _cross_file_generator(self, *, needs_exe_wrapper: bool = False,
                              exe_wrapper: T.Optional[T.List[str]] = None) -> str:
        if is_windows():
            raise SkipTest('Cannot run this test on non-mingw/non-cygwin windows')

        return textwrap.dedent(f"""\
            [binaries]
            c = '{shutil.which('gcc' if is_sunos() else 'cc')}'
            ar = '{shutil.which('ar')}'
            strip = '{shutil.which('strip')}'
            exe_wrapper = {str(exe_wrapper) if exe_wrapper is not None else '[]'}

            [properties]
            needs_exe_wrapper = {needs_exe_wrapper}

            [host_machine]
            system = 'linux'
            cpu_family = 'x86'
            cpu = 'i686'
            endian = 'little'
            """)

    def _stub_exe_wrapper(self) -> str:
        return textwrap.dedent('''\
            #!/usr/bin/env python3
            import subprocess
            import sys

            sys.exit(subprocess.run(sys.argv[1:]).returncode)
            ''')

    def test_needs_exe_wrapper_true(self):
        testdir = os.path.join(self.unit_test_dir, '70 cross test passed')
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / 'crossfile'
            with p.open('wt', encoding='utf-8') as f:
                f.write(self._cross_file_generator(needs_exe_wrapper=True))
            self.init(testdir, extra_args=['--cross-file=' + str(p)])
            out = self.run_target('test')
            self.assertRegex(out, r'Skipped:\s*1\s*\n')

    def test_needs_exe_wrapper_false(self):
        testdir = os.path.join(self.unit_test_dir, '70 cross test passed')
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / 'crossfile'
            with p.open('wt', encoding='utf-8') as f:
                f.write(self._cross_file_generator(needs_exe_wrapper=False))
            self.init(testdir, extra_args=['--cross-file=' + str(p)])
            out = self.run_target('test')
            self.assertNotRegex(out, r'Skipped:\s*1\n')

    def test_needs_exe_wrapper_true_wrapper(self):
        testdir = os.path.join(self.unit_test_dir, '70 cross test passed')
        with tempfile.TemporaryDirectory() as d:
            s = Path(d) / 'wrapper.py'
            with s.open('wt', encoding='utf-8') as f:
                f.write(self._stub_exe_wrapper())
            s.chmod(0o774)
            p = Path(d) / 'crossfile'
            with p.open('wt', encoding='utf-8') as f:
                f.write(self._cross_file_generator(
                    needs_exe_wrapper=True,
                    exe_wrapper=[str(s)]))

            self.init(testdir, extra_args=['--cross-file=' + str(p), '-Dexpect=true'])
            out = self.run_target('test')
            self.assertRegex(out, r'Ok:\s*3\s*\n')

    def test_cross_exe_passed_no_wrapper(self):
        testdir = os.path.join(self.unit_test_dir, '70 cross test passed')
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / 'crossfile'
            with p.open('wt', encoding='utf-8') as f:
                f.write(self._cross_file_generator(needs_exe_wrapper=True))

            self.init(testdir, extra_args=['--cross-file=' + str(p)])
            self.build()
            out = self.run_target('test')
            self.assertRegex(out, r'Skipped:\s*1\s*\n')

    # The test uses mocking and thus requires that the current process is the
    # one to run the Meson steps. If we are using an external test executable
    # (most commonly in Debian autopkgtests) then the mocking won't work.
    @skipIf('MESON_EXE' in os.environ, 'MESON_EXE is defined, cannot use mocking.')
    def test_cross_file_system_paths(self):
        if is_windows():
            raise SkipTest('system crossfile paths not defined for Windows (yet)')

        testdir = os.path.join(self.common_test_dir, '1 trivial')
        cross_content = self._cross_file_generator()
        with tempfile.TemporaryDirectory() as d:
            dir_ = os.path.join(d, 'meson', 'cross')
            os.makedirs(dir_)
            with tempfile.NamedTemporaryFile('w', dir=dir_, delete=False, encoding='utf-8') as f:
                f.write(cross_content)
            name = os.path.basename(f.name)

            with self.subTest('using XDG_DATA_HOME'):
                with mock.patch.dict(os.environ, {'XDG_DATA_HOME': d}):
                    self.init(testdir, extra_args=['--cross-file=' + name], inprocess=True)
                    self.wipe()

            with self.subTest('using XDG_DATA_DIRS'):
                with mock.patch.dict(os.environ, {'XDG_DATA_DIRS': d}):
                    os.environ.pop('XDG_DATA_HOME', None)
                    self.init(testdir, extra_args=['--cross-file=' + name], inprocess=True)
                    self.wipe()

        with tempfile.TemporaryDirectory() as d:
            dir_ = os.path.join(d, '.local', 'share', 'meson', 'cross')
            os.makedirs(dir_)
            with tempfile.NamedTemporaryFile('w', dir=dir_, delete=False, encoding='utf-8') as f:
                f.write(cross_content)
            name = os.path.basename(f.name)

            # If XDG_DATA_HOME is set in the environment running the
            # tests this test will fail, os mock the environment, pop
            # it, then test
            with self.subTest('env vars unset'):
                with mock.patch.dict(os.environ):
                    os.environ.pop('XDG_DATA_HOME', None)
                    with mock.patch('mesonbuild.coredata.os.path.expanduser', lambda x: x.replace('~', d)):
                        self.init(testdir, extra_args=['--cross-file=' + name], inprocess=True)
                        self.wipe()

    def helper_create_cross_file(self, values: T.Dict[str, T.Dict[str, T.Any]]) -> str:
        """Create a config file as a temporary file.

        values should be a nested dictionary structure of {section: {key:
        value}}
        """
        filename = os.path.join(self.builddir, f'generated{self.current_config}.config')
        self.current_config += 1
        with open(filename, 'wt', encoding='utf-8') as f:
            for section, entries in values.items():
                f.write(f'[{section}]\n')
                for k, v in entries.items():
                    f.write(f"{k}={v!r}\n")
        return filename

    def test_cross_file_dirs(self):
        testcase = os.path.join(self.unit_test_dir, '59 native file override')
        self.init(testcase, default_args=False,
                  extra_args=['--native-file', os.path.join(testcase, 'nativefile'),
                              '--cross-file', os.path.join(testcase, 'crossfile'),
                              '-Ddef_bindir=binbar',
                              '-Ddef_datadir=databar',
                              '-Ddef_includedir=includebar',
                              '-Ddef_infodir=infobar',
                              '-Ddef_libdir=libbar',
                              '-Ddef_libexecdir=libexecbar',
                              '-Ddef_localedir=localebar',
                              '-Ddef_localstatedir=localstatebar',
                              '-Ddef_mandir=manbar',
                              '-Ddef_sbindir=sbinbar',
                              '-Ddef_sharedstatedir=sharedstatebar',
                              '-Ddef_sysconfdir=sysconfbar'])

    def test_cross_file_dirs_overridden(self):
        testcase = os.path.join(self.unit_test_dir, '59 native file override')
        self.init(testcase, default_args=False,
                  extra_args=['--native-file', os.path.join(testcase, 'nativefile'),
                              '--cross-file', os.path.join(testcase, 'crossfile'),
                              '-Ddef_libdir=liblib', '-Dlibdir=liblib',
                              '-Ddef_bindir=binbar',
                              '-Ddef_datadir=databar',
                              '-Ddef_includedir=includebar',
                              '-Ddef_infodir=infobar',
                              '-Ddef_libexecdir=libexecbar',
                              '-Ddef_localedir=localebar',
                              '-Ddef_localstatedir=localstatebar',
                              '-Ddef_mandir=manbar',
                              '-Ddef_sbindir=sbinbar',
                              '-Ddef_sharedstatedir=sharedstatebar',
                              '-Ddef_sysconfdir=sysconfbar'])

    def test_cross_file_dirs_chain(self):
        # crossfile2 overrides crossfile overrides nativefile
        testcase = os.path.join(self.unit_test_dir, '59 native file override')
        self.init(testcase, default_args=False,
                  extra_args=['--native-file', os.path.join(testcase, 'nativefile'),
                              '--cross-file', os.path.join(testcase, 'crossfile'),
                              '--cross-file', os.path.join(testcase, 'crossfile2'),
                              '-Ddef_bindir=binbar2',
                              '-Ddef_datadir=databar',
                              '-Ddef_includedir=includebar',
                              '-Ddef_infodir=infobar',
                              '-Ddef_libdir=libbar',
                              '-Ddef_libexecdir=libexecbar',
                              '-Ddef_localedir=localebar',
                              '-Ddef_localstatedir=localstatebar',
                              '-Ddef_mandir=manbar',
                              '-Ddef_sbindir=sbinbar',
                              '-Ddef_sharedstatedir=sharedstatebar',
                              '-Ddef_sysconfdir=sysconfbar'])

    def test_user_options(self):
        # This is just a touch test for cross file, since the implementation
        # shares code after loading from the files
        testcase = os.path.join(self.common_test_dir, '40 options')
        config = self.helper_create_cross_file({'project options': {'testoption': 'some other value'}})
        with self.assertRaises(subprocess.CalledProcessError) as cm:
            self.init(testcase, extra_args=['--cross-file', config])
            self.assertRegex(cm.exception.stdout, r'Incorrect value to [a-z]+ option')

    def test_builtin_options(self):
        testcase = os.path.join(self.common_test_dir, '2 cpp')
        config = self.helper_create_cross_file({'built-in options': {'cpp_std': 'c++14'}})

        self.init(testcase, extra_args=['--cross-file', config])
        configuration = self.introspect('--buildoptions')
        for each in configuration:
            if each['name'] == 'cpp_std':
                self.assertEqual(each['value'], 'c++14')
                break
        else:
            self.fail('No c++ standard set?')

    def test_builtin_options_per_machine(self):
        """Test options that are allowed to be set on a per-machine basis.

        Such options could be passed twice, once for the build machine, and
        once for the host machine. I've picked pkg-config path, but any would
        do that can be set for both.
        """
        testcase = os.path.join(self.common_test_dir, '2 cpp')
        cross = self.helper_create_cross_file({'built-in options': {'pkg_config_path': '/cross/path', 'cpp_std': 'c++17'}})
        native = self.helper_create_cross_file({'built-in options': {'pkg_config_path': '/native/path', 'cpp_std': 'c++14'}})

        # Ensure that PKG_CONFIG_PATH is not set in the environment
        with mock.patch.dict('os.environ'):
            for k in ['PKG_CONFIG_PATH', 'PKG_CONFIG_PATH_FOR_BUILD']:
                try:
                    del os.environ[k]
                except KeyError:
                    pass
            self.init(testcase, extra_args=['--cross-file', cross, '--native-file', native])

        configuration = self.introspect('--buildoptions')
        found = 0
        for each in configuration:
            if each['name'] == 'pkg_config_path':
                self.assertEqual(each['value'], ['/cross/path'])
                found += 1
            elif each['name'] == 'cpp_std':
                self.assertEqual(each['value'], 'c++17')
                found += 1
            elif each['name'] == 'build.pkg_config_path':
                self.assertEqual(each['value'], ['/native/path'])
                found += 1
            elif each['name'] == 'build.cpp_std':
                self.assertEqual(each['value'], 'c++14')
                found += 1

            if found == 4:
                break
        self.assertEqual(found, 4, 'Did not find all sections.')

    def test_builtin_options_conf_overrides_env(self):
        testcase = os.path.join(self.common_test_dir, '2 cpp')
        config = self.helper_create_cross_file({'built-in options': {'pkg_config_path': '/native', 'cpp_args': '-DFILE'}})
        cross = self.helper_create_cross_file({'built-in options': {'pkg_config_path': '/cross', 'cpp_args': '-DFILE'}})

        self.init(testcase, extra_args=['--native-file', config, '--cross-file', cross],
                  override_envvars={'PKG_CONFIG_PATH': '/bar', 'PKG_CONFIG_PATH_FOR_BUILD': '/dir',
                                    'CXXFLAGS': '-DENV', 'CXXFLAGS_FOR_BUILD': '-DENV'})
        configuration = self.introspect('--buildoptions')
        found = 0
        expected = 4
        for each in configuration:
            if each['name'] == 'pkg_config_path':
                self.assertEqual(each['value'], ['/cross'])
                found += 1
            elif each['name'] == 'build.pkg_config_path':
                self.assertEqual(each['value'], ['/native'])
                found += 1
            elif each['name'].endswith('cpp_args'):
                self.assertEqual(each['value'], ['-DFILE'])
                found += 1
            if found == expected:
                break
        self.assertEqual(found, expected, 'Did not find all sections.')

    def test_for_build_env_vars(self) -> None:
        testcase = os.path.join(self.common_test_dir, '2 cpp')
        config = self.helper_create_cross_file({'built-in options': {}})
        cross = self.helper_create_cross_file({'built-in options': {}})

        self.init(testcase, extra_args=['--native-file', config, '--cross-file', cross],
                  override_envvars={'PKG_CONFIG_PATH': '/bar', 'PKG_CONFIG_PATH_FOR_BUILD': '/dir'})
        configuration = self.introspect('--buildoptions')
        found = 0
        for each in configuration:
            if each['name'] == 'pkg_config_path':
                self.assertEqual(each['value'], ['/bar'])
                found += 1
            elif each['name'] == 'build.pkg_config_path':
                self.assertEqual(each['value'], ['/dir'])
                found += 1
            if found == 2:
                break
        self.assertEqual(found, 2, 'Did not find all sections.')

    def test_external_property_build_machine_native(self):
        testdir = os.path.join(self.unit_test_dir, '137 external property nonexisting')
        self.meson_native_files = [os.path.join(testdir, "propfile")]
        out = self.init(testdir, allow_fail=True, extra_args=['-Dnative=true'])
        self.assertIn('Unknown property for host machine: nonexisting', out)

    def test_external_property_host_machine_native(self):
        testdir = os.path.join(self.unit_test_dir, '137 external property nonexisting')
        self.meson_native_files = [os.path.join(testdir, "propfile")]
        out = self.init(testdir, allow_fail=True, extra_args=['-Dnative=false'])
        self.assertIn('Unknown property for host machine: nonexisting', out)

    def test_external_property_build_machine_cross(self):
        # meson.get_external_property(..., native : true) refers to the build
        # machine. In a cross build the build and host machines are distinct, so
        # the error for a missing property must refer to the build machine.
        crossdir = os.path.join(self.unit_test_dir, '69 cross')
        # Reuse the cross test project to generate a native and a cross file
        # describing this machine, so the configuration below is treated as a
        # cross build (see test_identity_cross).
        self.init(crossdir, extra_args=['-Dgenerate=true'])

        nativefile = os.path.join(self.builddir, "nativefile")
        crossfile = os.path.join(self.builddir, "crossfile")

        self.new_builddir()
        testdir = os.path.join(self.unit_test_dir, '137 external property nonexisting')
        self.meson_native_files = [nativefile, os.path.join(testdir, "propfile")]
        self.meson_cross_files = [crossfile]
        out = self.init(testdir, allow_fail=True, extra_args=['-Dnative=true'])
        self.assertIn('Unknown property for build machine: nonexisting', out)

        self.new_builddir()
        testdir = os.path.join(self.unit_test_dir, '137 external property nonexisting')
        self.meson_native_files = [nativefile]
        self.meson_cross_files = [crossfile, os.path.join(testdir, "propfile")]
        out = self.init(testdir, allow_fail=True, extra_args=['-Dnative=false'])
        self.assertIn('Unknown property for host machine: nonexisting', out)

    def test_project_options_native_only(self) -> None:
        # Do not load project options from a native file when doing a cross
        # build
        testcase = os.path.join(self.unit_test_dir, '19 array option')
        config = self.helper_create_cross_file({'project options': {'list': ['bar', 'foo']}})
        cross = self.helper_create_cross_file({'binaries': {}})

        self.init(testcase, extra_args=['--native-file', config, '--cross-file', cross])
        configuration = self.introspect('--buildoptions')
        for each in configuration:
            if each['name'] == 'list':
                self.assertEqual(each['value'], ['foo', 'bar'])
                break
        else:
            self.fail('Did not find expected option.')

    @skip_if_not_language('rust')
    @skipIfNoExecutable('bindgen')
    def test_bindgen_finds_target_in_clang_options(self) -> None:
        testcase = os.path.join(self.unit_test_dir, '135 minimal bindgen')

        def check_target(include: T.Optional[str], exclude: T.Optional[str] = None) -> None:
            configuration = self.introspect('--targets')
            for each in configuration:
                if each['name'].startswith('rustmod-bindgen'):
                    if include:
                        self.assertIn(f'--target={include}', each['target_sources'][0]['compiler'])
                    if exclude:
                        self.assertNotIn(f'--target={exclude}', each['target_sources'][0]['compiler'])
                    if not (include or exclude):
                        self.assertFalse(any(x.startswith('--target') for x in each['target_sources'][0]['compiler']))
                    break
            else:
                self.fail('--target was not set')

        with self.subTest('none set'):
            self.init(testcase)
            check_target(None)

        rustc = shutil.which('rustc')
        assert rustc is not None, 'Should have skipped'
        build_tuple = subprocess.run([rustc, '--print', 'host-tuple'], universal_newlines=True, check=True, capture_output=True).stdout.strip()
        host_tuple = 'aarch64-unknown-linux-gnu'

        with self.subTest('properties only'):
            self.new_builddir()
            config = self.helper_create_cross_file({'properties': {'bindgen_clang_arguments': [f'--target={build_tuple}']}})
            self.init(testcase, extra_args=['--native-file', config])
            check_target(build_tuple)

        with self.subTest('compiler only'):
            self.new_builddir()
            config = self.helper_create_cross_file({'binaries': {'rust': [rustc, f'--target={build_tuple}']}})
            self.init(testcase, extra_args=['-Dadd_rust_language=true', '--cross-file', config])
            check_target(build_tuple)

        with self.subTest('properties and compiler'):
            # https://bugs.debian.org/cgi-bin/bugreport.cgi?bug=1132495
            if build_tuple == host_tuple:
                raise SkipTest('Do not run aarch64 cross compilation test on aarch64 itself.')
            self.new_builddir()
            config = self.helper_create_cross_file({
                'binaries': {'rust': [rustc, f'--target={build_tuple}']},
                'properties': {'bindgen_clang_arguments': [f'--target={host_tuple}']},
            })
            self.init(testcase, extra_args=['-Dadd_rust_language=true', '--cross-file', config])
            check_target(host_tuple, build_tuple)

        with self.subTest('unused compiler'):
            self.new_builddir()
            config = self.helper_create_cross_file({
                'binaries': {'rust': [rustc, f'--target={build_tuple}']},
            })
            self.init(testcase, extra_args=['--cross-file', config])
            check_target(None, build_tuple)

    @skip_if_not_language('rust')
    @skip_if_env_set('RUSTC')
    def test_bindgen_rust_target_per_machine(self) -> None:
        """--rust-target must match the rustc of the project calling bindgen()."""
        if self.backend is not Backend.ninja:
            raise SkipTest('Rust is only supported with Ninja')
        # Also skips on Windows, where the scripts below are not executable
        base_cross = self._cross_file_generator()

        HOST_VERSION = '1.80.0'
        BUILD_VERSION = '1.81.0'
        NO_RUST = "project('norust', meson_version: '>=1.12')"
        BINDGEN = "import('rust').bindgen(input: 'h.h', output: '{}.rs')"
        SUBPROJECT = "subproject('sub', native: true)"

        with tempfile.TemporaryDirectory() as d:
            def write(path: str, content: str, mode: int = 0o644) -> str:
                p = Path(d, path)
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(content, encoding='utf-8')
                p.chmod(mode)
                return str(p)

            def write_rustc(name: str, version: str) -> str:
                return write(name, textwrap.dedent(f'''\
                    #!{sys.executable}
                    import subprocess, sys
                    ret = subprocess.run([{shutil.which('rustc')!r}] + sys.argv[1:], stdout=subprocess.PIPE)
                    out = ret.stdout.decode()
                    if '--version' in sys.argv:
                        out = 'rustc {version}\\n' + out.partition('\\n')[2]
                    sys.stdout.write(out)
                    sys.exit(ret.returncode)
                    '''), 0o755)

            def write_bindgen(rejected: str) -> str:
                return write('bindgen', textwrap.dedent(f'''\
                    #!{sys.executable}
                    import sys
                    if {rejected!r} in sys.argv:
                        sys.exit('error: "{rejected}" is not a valid Rust target')
                    print('bindgen 0.72.0')
                    '''), 0o755)

            write('src/h.h', 'int f(void);\n')
            write('src/subprojects/sub/h.h', 'int f(void);\n')
            write('src/subprojects/norust/h.h', 'int f(void);\n')
            write('src/subprojects/sub/meson.build', '\n'.join([
                "project('sub', 'rust', meson_version: '>=1.12')", BINDGEN.format('sub')]))
            write('src/subprojects/norust/meson.build', '\n'.join([
                NO_RUST, BINDGEN.format('norust')]))

            cross = write('cross', base_cross)
            binaries = write('cross-binaries', textwrap.dedent(f'''\
                [binaries]
                rust = '{write_rustc('rustc-host', HOST_VERSION)}'
                bindgen = '{Path(d, 'bindgen')}'
                '''))
            native = write('native', textwrap.dedent(f'''\
                [binaries]
                rust = '{write_rustc('rustc-build', BUILD_VERSION)}'
                bindgen = '{Path(d, 'bindgen')}'
                '''))

            def check(calls: T.List[str], host: T.Optional[str], build: T.Optional[str],
                      rejected: str = 'nothing') -> None:
                write_bindgen(rejected)
                write('src/meson.build', '\n'.join(
                    ["project('main', 'c', 'rust', meson_version: '>=1.12')"] + calls))
                self.new_builddir()
                self.init(os.path.join(d, 'src'), extra_args=[
                    '--cross-file', cross, '--cross-file', binaries, '--native-file', native])
                actual: T.Dict[str, T.Optional[str]] = {}
                for t in self.introspect('--targets'):
                    if t['id'].endswith('@cus'):
                        cmd = t['target_sources'][0]['compiler']
                        name = Path(t['filename'][0]).stem
                        actual[name] = cmd[cmd.index('--rust-target') + 1] if '--rust-target' in cmd else None
                self.assertEqual(actual['main'], host)
                self.assertEqual(actual['sub'], build)

            main = BINDGEN.format('main')
            with self.subTest('build machine first'):
                check([SUBPROJECT, main], HOST_VERSION, BUILD_VERSION)
            with self.subTest('host machine first'):
                check([main, SUBPROJECT], HOST_VERSION, BUILD_VERSION)
            with self.subTest('target rejected for the second machine only'):
                check([SUBPROJECT, main], None, BUILD_VERSION, rejected=HOST_VERSION)
            with self.subTest('project without Rust first'):
                check(["subproject('norust')", main, SUBPROJECT], HOST_VERSION, BUILD_VERSION)
