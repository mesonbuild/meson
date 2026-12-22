# SPDX-License-Identifier: Apache-2.0
# Copyright 2016-2021 The Meson development team

from configparser import ConfigParser
from pathlib import Path
from unittest import mock
import argparse
import contextlib
import io
import json
import operator
import os
import pickle
import stat
import subprocess
import tempfile
import textwrap
import typing as T
import unittest

import mesonbuild.mlog
import mesonbuild.depfile
import mesonbuild.dependencies.base
import mesonbuild.dependencies.dev
import mesonbuild.dependencies.factory
import mesonbuild.envconfig
import mesonbuild.environment
import mesonbuild.modules.cuda
import mesonbuild.modules.gnome
import mesonbuild.scripts.depfixer
import mesonbuild.scripts.env2mfile
import mesonbuild.scripts.symbolextractor
from mesonbuild import coredata
from mesonbuild.compilers import Compiler
from mesonbuild.compilers.c import ClangCCompiler, GnuCCompiler, QccCCompiler, VisualStudioCCompiler
from mesonbuild.compilers.compilers import CompileCheckMode, ManyInOneLinkerOptionStyle
from mesonbuild.compilers.cpp import ClangCPPCompiler, GnuCPPCompiler, VisualStudioCPPCompiler, QccCPPCompiler
from mesonbuild.compilers.objcpp import ClangObjCPPCompiler, GnuObjCPPCompiler
from mesonbuild.compilers.d import DmdDCompiler, LLVMDCompiler
from mesonbuild.compilers.cuda import CudaCompiler
from mesonbuild.compilers.detect import detect_c_compiler
from mesonbuild.compilers.mixins.visualstudio import MSVCCompiler, ClangClCompiler
from mesonbuild.linkers import linkers
from mesonbuild.interpreterbase import (
    ObjectHolder, DefaultObject, InvalidArguments, TypedArgs, ContainerTypeInfo,
    KwargInfo, PosArgInfo, VarArgInfo,
)
from mesonbuild.mesonlib import (
    EnvironmentVariables, FileMode, LibType, MachineChoice, SimpleABC, Version, is_windows, is_osx,
    is_cygwin, is_openbsd, search_version, MesonException, EnvironmentException, python_command,
    version_check_to_range,
)
from mesonbuild.options import OptionKey, UserBooleanOption
from mesonbuild.interpreter.type_checking import (
    STR_PARG, INT_PARG, BOOL_PARG, STR_OARG, INT_OARG, STR_VARG,
    INSTALL_MODE_KW, in_set_validator, NoneType, _pkgconfig_define_feature_validator,
)
from mesonbuild.dependencies.pkgconfig import PkgConfigDependency, PkgConfigInterface, PkgConfigCLI
from mesonbuild.minstall import DirMaker
from mesonbuild.programs import ExternalProgram
import mesonbuild.modules.pkgconfig

from run_tests import get_fake_env, get_fake_options

from .helpers import IS_CI, chdir, skipIfNoPkgconfig

class InternalTests(unittest.TestCase):

    def test_cached_compiler_environment(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            old_env = get_fake_env(bdir=tmpdir)
            for machine in MachineChoice:
                linker = linkers.GnuBFDDynamicLinker(['ld'], old_env, machine, None, [])
                cpp = GnuCPPCompiler([], ['c++'], '12.0', machine, old_env, linker=linker)
                cpp.get_preprocessor()
                with mock.patch.object(cpp, 'get_default_include_dirs', return_value=[]):
                    cuda = CudaCompiler([], ['nvcc'], '12.0', machine, cpp, old_env, linker=linker)
                old_env.coredata.compilers[machine]['cuda'] = cuda
            old_env.dump_coredata()

            env = get_fake_env(bdir=tmpdir)
            self.assertFalse(env.first_invocation)
            for machine in MachineChoice:
                cuda = env.coredata.compilers[machine]['cuda']
                self.assertIsNot(cuda, old_env.coredata.compilers[machine]['cuda'])
                cpp = cuda.host_compiler
                for compiler in (cuda, cpp, cpp.get_preprocessor()):
                    self.assertIs(compiler.environment, env)
                    self.assertIs(compiler.linker.environment, env)

    @unittest.skipIf(is_windows() or is_cygwin() or os.geteuid() == 0, 'needs a directory the test user cannot traverse')
    def test_cmake_user_registry_unreadable_home(self):
        from mesonbuild.dependencies.cmake import CMakeDependency
        with tempfile.TemporaryDirectory() as tmpdir:
            home = Path(tmpdir) / 'home'
            (home / '.cmake' / 'packages' / 'Foo').mkdir(parents=True)
            with mock.patch.dict(os.environ, {'HOME': str(home)}):
                self.assertTrue(CMakeDependency._in_cmake_user_registry('Foo', 'foo'))
                self.assertFalse(CMakeDependency._in_cmake_user_registry('Bar', 'bar'))
                home.chmod(0)
                CMakeDependency._cached_isdir.cache_clear()
                self.assertFalse(CMakeDependency._in_cmake_user_registry('Foo', 'foo'))

    def test_cmake_skip_compiler_test_invalid(self):
        properties = mesonbuild.envconfig.Properties({'cmake_skip_compiler_test': True})
        with self.assertRaisesRegex(
                EnvironmentException,
                '"True" is not a valid value for cmake_skip_compiler_test'):
            properties.get_cmake_skip_compiler_test()

    def test_environment_variables_merge_can_use_env(self):
        # Only set(): the merged env can still be passed via /usr/bin/env
        env = EnvironmentVariables({'CC': 'cc'})
        env.merge(EnvironmentVariables({'FOO': 'bar'}))
        self.assertTrue(env.can_use_env)

        # append()/prepend() need the inherited value, so merging them in must
        # disable the shortcut
        for method, expected in (('append', ['/existing', '/build']),
                                 ('prepend', ['/build', '/existing'])):
            with self.subTest(method=method):
                other = EnvironmentVariables()
                getattr(other, method)('LD_LIBRARY_PATH', ['/build'])
                env = EnvironmentVariables({'CC': 'cc'})
                env.merge(other)
                self.assertFalse(env.can_use_env)
                result = env.get_env({'LD_LIBRARY_PATH': '/existing'})
                self.assertEqual(result['LD_LIBRARY_PATH'], os.pathsep.join(expected))

    def test_machine_info_is_ohos(self):
        def machine(system: str, subsystem: str) -> mesonbuild.envconfig.MachineInfo:
            return mesonbuild.envconfig.MachineInfo(
                system=system, cpu_family='aarch64', cpu='aarch64',
                endian='little', kernel='linux', subsystem=subsystem)

        # OHOS is modelled as an Android subsystem.
        ohos = machine('android', 'ohos')
        self.assertTrue(ohos.is_ohos())
        self.assertTrue(ohos.is_android())

        # Plain Android is not OHOS.
        self.assertFalse(machine('android', 'android').is_ohos())
        # A non-Android system with an 'ohos' subsystem is not OHOS either.
        self.assertFalse(machine('linux', 'ohos').is_ohos())

    def test_get_env_for_paths(self):
        machines = {
            system: mesonbuild.envconfig.MachineInfo(
                system=system, cpu_family='x86_64', cpu='x86_64',
                endian='little', kernel=None, subsystem=None)
            for system in ('linux', 'windows', 'cygwin', 'darwin')
        }

        env = get_fake_env()

        # Cross-compiling to Windows from a non-Windows build machine: Wine
        # is used to run host binaries. 'extra_paths' (PATH-only entries,
        # e.g. an executable's own directory) must still end up in WINEPATH
        # too, so that "wine foo.exe" can find any DLLs sitting next to it,
        # in addition to being in PATH itself (so "foo.exe" can be run
        # directly via wine-binfmt, and so bash completion works). Callers
        # such as Backend.get_devenv() rely on this to be able to put
        # Windows DLL search directories into 'extra_paths' and still have
        # them reach WINEPATH.
        with self.subTest('cross-compiling to windows via wine'):
            env.machines.build = machines['linux']
            env.machines.host = machines['windows']
            envvars = env.get_env_for_paths({'/lib/dir'}, {'/dll/dir'}).get_env({})
            self.assertIn('WINEPATH', envvars)
            self.assertIn('/lib/dir', envvars['WINEPATH'])
            self.assertIn('/dll/dir', envvars['WINEPATH'])
            self.assertIn('PATH', envvars)
            self.assertIn('/dll/dir', envvars['PATH'])
            self.assertNotIn('LD_LIBRARY_PATH', envvars)
            self.assertNotIn('DYLD_LIBRARY_PATH', envvars)

        # Natively building/running on Windows (build == host == windows, so
        # need_wine is False): there is no WINEPATH, and library_paths is
        # merged into extra_paths so everything ends up in PATH, since
        # Windows has no rpath equivalent.
        with self.subTest('native windows'):
            env.machines.build = machines['windows']
            env.machines.host = machines['windows']
            envvars = env.get_env_for_paths({'/lib/dir'}, {'/dll/dir'}).get_env({})
            self.assertNotIn('WINEPATH', envvars)
            self.assertIn('PATH', envvars)
            self.assertIn('/lib/dir', envvars['PATH'])
            self.assertIn('/dll/dir', envvars['PATH'])

        # Cygwin behaves like Windows here (no rpath), but is a distinct
        # 'system' from 'windows', so it needs its own check of the `or
        # host.is_cygwin()` branch. A Cygwin host also does not trigger
        # need_wine (Wine cannot run Cygwin binaries), even when
        # cross-compiling from a non-Windows build machine.
        with self.subTest('cygwin'):
            env.machines.build = machines['linux']
            env.machines.host = machines['cygwin']
            envvars = env.get_env_for_paths({'/lib/dir'}, {'/dll/dir'}).get_env({})
            self.assertNotIn('WINEPATH', envvars)
            self.assertIn('PATH', envvars)
            self.assertIn('/lib/dir', envvars['PATH'])
            self.assertIn('/dll/dir', envvars['PATH'])

        # On Darwin, rpath works, so library_paths and extra_paths are kept
        # separate instead of being merged: library_paths only need
        # DYLD_LIBRARY_PATH as a fallback and are not also added to PATH.
        with self.subTest('darwin'):
            env.machines.build = machines['darwin']
            env.machines.host = machines['darwin']
            envvars = env.get_env_for_paths({'/lib/dir'}, {'/dll/dir'}).get_env({})
            self.assertNotIn('WINEPATH', envvars)
            self.assertIn('DYLD_LIBRARY_PATH', envvars)
            self.assertIn('/lib/dir', envvars['DYLD_LIBRARY_PATH'])
            self.assertNotIn('/dll/dir', envvars['DYLD_LIBRARY_PATH'])
            self.assertIn('PATH', envvars)
            self.assertIn('/dll/dir', envvars['PATH'])
            self.assertNotIn('/lib/dir', envvars['PATH'])

        # On Linux (and other Unix-likes), same shape as Darwin but using
        # LD_LIBRARY_PATH instead.
        with self.subTest('linux'):
            env.machines.build = machines['linux']
            env.machines.host = machines['linux']
            envvars = env.get_env_for_paths({'/lib/dir'}, {'/dll/dir'}).get_env({})
            self.assertNotIn('WINEPATH', envvars)
            self.assertIn('LD_LIBRARY_PATH', envvars)
            self.assertIn('/lib/dir', envvars['LD_LIBRARY_PATH'])
            self.assertNotIn('/dll/dir', envvars['LD_LIBRARY_PATH'])
            self.assertIn('PATH', envvars)
            self.assertIn('/dll/dir', envvars['PATH'])
            self.assertNotIn('/lib/dir', envvars['PATH'])

        # Empty inputs should produce no environment variables at all.
        with self.subTest('empty paths'):
            envvars = env.get_env_for_paths(set(), set()).get_env({})
            self.assertEqual(envvars, {})

    def test_version_number(self):
        self.assertEqual(search_version('foobar 1.2.3'), '1.2.3')
        self.assertEqual(search_version('foobar 1.2.3-4and5.6-7-'), '1.2.3-4and5.6-7-')
        self.assertEqual(search_version('1.2.3'), '1.2.3')
        self.assertEqual(search_version('foobar 2016.10.28 1.2.3'), '1.2.3')
        self.assertEqual(search_version('2016.10.28 1.2.3'), '1.2.3')
        self.assertEqual(search_version('foobar 2016.10.128'), '2016.10.128')
        self.assertEqual(search_version('2016.10.128'), '2016.10.128')
        self.assertEqual(search_version('2016.10'), '2016.10')
        self.assertEqual(search_version('2016.10 1.2.3'), '1.2.3')
        self.assertEqual(search_version('oops v1.2.3'), '1.2.3')
        self.assertEqual(search_version('2016.oops 1.2.3'), '1.2.3')
        self.assertEqual(search_version('2016.x'), 'unknown version')
        self.assertEqual(search_version(r'something version is \033[32;2m1.2.0\033[0m.'), '1.2.0')

        self.assertEqual(search_version(r'''(FooBar LLVM-Linux 5.0.0) clang version 21.9.0
Target: riscv64-unknown-linux-gnu
Thread model: posix'''), '21.9.0')
        self.assertEqual(search_version(r'''Ubuntu clang version 14.0.0-1ubuntu1.1
Target: x86_64-pc-linux-gnu
Thread model: posix
InstalledDir: /usr/bin'''), '14.0.0-1ubuntu1.1')

        # Literal output of mvn
        self.assertEqual(search_version(r'''\
            \033[1mApache Maven 3.8.1 (05c21c65bdfed0f71a2f2ada8b84da59348c4c5d)\033[0m
            Maven home: /nix/store/g84a9wnid2h1d3z2wfydy16dky73wh7i-apache-maven-3.8.1/maven
            Java version: 11.0.10, vendor: Oracle Corporation, runtime: /nix/store/afsnl4ahmm9svvl7s1a0cj41vw4nkmz4-openjdk-11.0.10+9/lib/openjdk
            Default locale: en_US, platform encoding: UTF-8
            OS name: "linux", version: "5.12.17", arch: "amd64", family: "unix"'''),
            '3.8.1')

    def test_simple_abc(self):
        from abc import abstractmethod

        # The whole point is for isinstance() to stay on the C fast path
        self.assertNotIn('__instancecheck__', vars(SimpleABC))
        self.assertNotIn('__subclasscheck__', vars(SimpleABC))

        class A(metaclass=SimpleABC):
            @abstractmethod
            def foo(self): ...

        class B(A, metaclass=SimpleABC):
            def foo(self):
                return 1

            @abstractmethod
            def bar(self): ...

        class C(B):
            def foo(self):
                return 2

        class D(B):
            def bar(self):
                return 3

        self.assertEqual(A.__abstractmethods__, frozenset({'foo'}))
        with self.assertRaises(TypeError):
            A()

        self.assertEqual(B.__abstractmethods__, frozenset({'bar'}))
        self.assertTrue(issubclass(B, A))
        with self.assertRaises(TypeError):
            B()

        self.assertEqual(C.__abstractmethods__, frozenset({'bar'}))
        self.assertTrue(issubclass(C, A))
        self.assertTrue(issubclass(C, B))
        with self.assertRaises(TypeError):
            # subclass inheriting SimpleABC
            C()

        self.assertEqual(D.__abstractmethods__, frozenset())
        self.assertTrue(issubclass(D, A))
        self.assertTrue(issubclass(D, B))
        self.assertTrue(issubclass(D, D))
        self.assertIsInstance(D(), A)
        self.assertIsInstance(D(), B)
        self.assertIsInstance(D(), D)

    def test_mode_symbolic_to_bits(self):
        modefunc = mesonbuild.mesonlib.FileMode.perms_s_to_bits
        self.assertEqual(modefunc('---------'), 0)
        self.assertEqual(modefunc('r--------'), stat.S_IRUSR)
        self.assertEqual(modefunc('---r-----'), stat.S_IRGRP)
        self.assertEqual(modefunc('------r--'), stat.S_IROTH)
        self.assertEqual(modefunc('-w-------'), stat.S_IWUSR)
        self.assertEqual(modefunc('----w----'), stat.S_IWGRP)
        self.assertEqual(modefunc('-------w-'), stat.S_IWOTH)
        self.assertEqual(modefunc('--x------'), stat.S_IXUSR)
        self.assertEqual(modefunc('-----x---'), stat.S_IXGRP)
        self.assertEqual(modefunc('--------x'), stat.S_IXOTH)
        self.assertEqual(modefunc('--S------'), stat.S_ISUID)
        self.assertEqual(modefunc('-----S---'), stat.S_ISGID)
        self.assertEqual(modefunc('--------T'), stat.S_ISVTX)
        self.assertEqual(modefunc('--s------'), stat.S_ISUID | stat.S_IXUSR)
        self.assertEqual(modefunc('-----s---'), stat.S_ISGID | stat.S_IXGRP)
        self.assertEqual(modefunc('--------t'), stat.S_ISVTX | stat.S_IXOTH)
        self.assertEqual(modefunc('rwx------'), stat.S_IRWXU)
        self.assertEqual(modefunc('---rwx---'), stat.S_IRWXG)
        self.assertEqual(modefunc('------rwx'), stat.S_IRWXO)
        # We could keep listing combinations exhaustively but that seems
        # tedious and pointless. Just test a few more.
        self.assertEqual(modefunc('rwxr-xr-x'),
                         stat.S_IRWXU |
                         stat.S_IRGRP | stat.S_IXGRP |
                         stat.S_IROTH | stat.S_IXOTH)
        self.assertEqual(modefunc('rw-r--r--'),
                         stat.S_IRUSR | stat.S_IWUSR |
                         stat.S_IRGRP |
                         stat.S_IROTH)
        self.assertEqual(modefunc('rwsr-x---'),
                         stat.S_IRWXU | stat.S_ISUID |
                         stat.S_IRGRP | stat.S_IXGRP)

    def test_compiler_args_class_none_flush(self):
        cc = ClangCCompiler([], [], 'fake', MachineChoice.HOST, get_fake_env())
        a = cc.compiler_args(['-I.'])
        #first we are checking if the tree construction deduplicates the correct -I argument
        a += ['-I..']
        a += ['-I./tests/']
        a += ['-I./tests2/']
        #think this here as assertion, we cannot apply it, otherwise the CompilerArgs would already flush the changes:
        # assertEqual(a, ['-I.', '-I./tests2/', '-I./tests/', '-I..', '-I.'])
        a += ['-I.']
        a += ['-I.', '-I./tests/']
        self.assertEqual(a, ['-I.', '-I./tests/', '-I./tests2/', '-I..'])

        #then we are checking that when CompilerArgs already have a build container list, that the deduplication is taking the correct one
        a += ['-I.', '-I./tests2/']
        self.assertEqual(a, ['-I.', '-I./tests2/', '-I./tests/', '-I..'])

    def test_compiler_args_class_d(self):
        d = DmdDCompiler([], 'fake', MachineChoice.HOST, get_fake_env(), 'arch')
        # check include order is kept when deduplicating
        a = d.compiler_args(['-Ifirst', '-Isecond', '-Ithird'])
        a += ['-Ifirst']
        self.assertEqual(a, ['-Ifirst', '-Isecond', '-Ithird'])

    def test_compiler_args_class_clike(self):
        cc = ClangCCompiler([], [], 'fake', MachineChoice.HOST, get_fake_env())
        # Test that empty initialization works
        a = cc.compiler_args()
        self.assertEqual(a, [])
        # Test that list initialization works
        a = cc.compiler_args(['-I.', '-I..'])
        self.assertEqual(a, ['-I.', '-I..'])
        # Test that there is no de-dup on initialization
        self.assertEqual(cc.compiler_args(['-I.', '-I.']), ['-I.', '-I.'])

        ## Test that appending works
        a.append('-I..')
        self.assertEqual(a, ['-I..', '-I.'])
        a.append('-O3')
        self.assertEqual(a, ['-I..', '-I.', '-O3'])

        ## Test that in-place addition works
        a += ['-O2', '-O2']
        self.assertEqual(a, ['-I..', '-I.', '-O3', '-O2', '-O2'])
        # Test that removal works
        a.remove('-O2')
        self.assertEqual(a, ['-I..', '-I.', '-O3', '-O2'])
        # Test that de-dup happens on addition
        a += ['-Ifoo', '-Ifoo']
        self.assertEqual(a, ['-Ifoo', '-I..', '-I.', '-O3', '-O2'])

        # .extend() is just +=, so we don't test it

        ## Test that addition works
        # Test that adding a list with just one old arg works and yields the same array
        a = a + ['-Ifoo']
        self.assertEqual(a, ['-Ifoo', '-I..', '-I.', '-O3', '-O2'])
        # Test that adding a list with one arg new and one old works
        a = a + ['-Ifoo', '-Ibaz']
        self.assertEqual(a, ['-Ifoo', '-Ibaz', '-I..', '-I.', '-O3', '-O2'])
        # Test that adding args that must be prepended and appended works
        a = a + ['-Ibar', '-Wall']
        self.assertEqual(a, ['-Ibar', '-Ifoo', '-Ibaz', '-I..', '-I.', '-O3', '-O2', '-Wall'])

        ## Test that reflected addition works
        # Test that adding to a list with just one old arg works and yields the same array
        a = ['-Ifoo'] + a
        self.assertEqual(a, ['-Ibar', '-Ifoo', '-Ibaz', '-I..', '-I.', '-O3', '-O2', '-Wall'])
        # Test that adding to a list with just one new arg that is not pre-pended works
        a = ['-Werror'] + a
        self.assertEqual(a, ['-Ibar', '-Ifoo', '-Ibaz', '-I..', '-I.', '-Werror', '-O3', '-O2', '-Wall'])
        # Test that adding to a list with two new args preserves the order
        a = ['-Ldir', '-Lbah'] + a
        self.assertEqual(a, ['-Ibar', '-Ifoo', '-Ibaz', '-I..', '-I.', '-Ldir', '-Lbah', '-Werror', '-O3', '-O2', '-Wall'])
        # Test that adding to a list with old args does nothing
        a = ['-Ibar', '-Ibaz', '-Ifoo'] + a
        self.assertEqual(a, ['-Ibar', '-Ifoo', '-Ibaz', '-I..', '-I.', '-Ldir', '-Lbah', '-Werror', '-O3', '-O2', '-Wall'])

        ## Test that adding libraries works
        l = cc.compiler_args(['-Lfoodir', '-lfoo'])
        self.assertEqual(l, ['-Lfoodir', '-lfoo'])
        # Adding a library and a libpath appends both correctly
        l += ['-Lbardir', '-lbar']
        self.assertEqual(l, ['-Lbardir', '-Lfoodir', '-lfoo', '-lbar'])
        # Adding the same library again does nothing
        l += ['-lbar']
        self.assertEqual(l, ['-Lbardir', '-Lfoodir', '-lfoo', '-lbar'])

        ## Test that 'direct' append and extend works
        l = cc.compiler_args(['-Lfoodir', '-lfoo'])
        self.assertEqual(l, ['-Lfoodir', '-lfoo'])
        # Direct-adding a library and a libpath appends both correctly
        l.extend_direct(['-Lbardir', '-lbar'])
        self.assertEqual(l, ['-Lfoodir', '-lfoo', '-Lbardir', '-lbar'])
        # Direct-adding the same library again still adds it
        l.append_direct('-lbar')
        self.assertEqual(l, ['-Lfoodir', '-lfoo', '-Lbardir', '-lbar', '-lbar'])
        # Direct-adding with absolute path deduplicates
        abspath = str(Path('/libbaz.a').resolve())
        l.append_direct(abspath)
        self.assertEqual(l, ['-Lfoodir', '-lfoo', '-Lbardir', '-lbar', '-lbar', abspath])
        # Adding libbaz again does nothing
        l.append_direct(abspath)
        self.assertEqual(l, ['-Lfoodir', '-lfoo', '-Lbardir', '-lbar', '-lbar', abspath])


    def test_objcpp_cpp_rtti(self) -> None:
        # Objective-C++ shares the cpp_rtti option, so it must produce
        # the same flags as the matching C++ compiler.
        # https://github.com/mesonbuild/meson/issues/16189
        key = OptionKey('cpp_rtti', machine=MachineChoice.HOST)
        compilers = (
            (GnuObjCPPCompiler, GnuCPPCompiler),
            (ClangObjCPPCompiler, ClangCPPCompiler),
        )
        for objcpp_cls, cpp_cls in compilers:
            for value in (True, False):
                env = get_fake_env()
                ref = cpp_cls([], ['c++'], 'fake', MachineChoice.HOST, env)
                for k, o in ref.get_options().items():
                    if k.name == 'rtti':
                        o = UserBooleanOption('cpp_rtti', 'Enable RTTI', value)
                    env.coredata.optstore.add_compiler_option('cpp', k, o)
                comp = objcpp_cls([], ['c++'], 'fake', MachineChoice.HOST, env)
                self.assertEqual(comp.form_compileropt_key('rtti'), key)
                self.assertIn(key, comp.get_options())
                self.assertEqual(comp.get_option_compile_args(None),
                                 ref.get_option_compile_args(None))

    def test_detect_clang_scan_deps(self):
        from mesonbuild.compilers.detect import _detect_clang_scan_deps
        env = get_fake_env()
        installed = {'clang++-19': '/llvm/bin/clang++-19',
                     'clang-scan-deps-19': '/llvm/bin/clang-scan-deps-19',
                     'clang-scan-deps': '/usr/bin/clang-scan-deps'}

        def which(cmd, path=None):
            found = installed.get(os.path.basename(cmd))
            if found is None or (path is not None and os.path.dirname(found) != path):
                return None
            return found

        def detect(compiler):
            with mock.patch('shutil.which', which), mock.patch('os.path.realpath', lambda p: p):
                return _detect_clang_scan_deps(env, MachineChoice.HOST, [compiler])

        # Next to the compiler, with the same version
        self.assertEqual(detect('clang++-19'), ['/llvm/bin/clang-scan-deps-19'])
        # Not found next to the compiler, search in PATH
        installed['clang++-18'] = '/llvm18/bin/clang++-18'
        self.assertEqual(detect('clang++-18'), ['/usr/bin/clang-scan-deps'])
        # Nothing found
        del installed['clang-scan-deps']
        del installed['clang-scan-deps-19']
        self.assertIsNone(detect('clang++-18'))
        installed['clang-scan-deps-19'] = '/llvm/bin/clang-scan-deps-19'
        # The machine file has the last word
        env.binaries[MachineChoice.HOST].binaries['clang-scan-deps'] = ['/custom/scan-deps']
        self.assertEqual(detect('clang++-19'), ['/custom/scan-deps'])

    def test_cpp_modules_scan_command_clang(self):
        env = get_fake_env()

        cc = ClangCPPCompiler(['ccache'], ['clang++'], '19.1.0', MachineChoice.HOST, env)
        # Without clang-scan-deps
        self.assertIsNone(cc.get_cpp_modules_scan_command())
        cc.scan_deps = ['clang-scan-deps']
        self.assertEqual(cc.get_cpp_modules_scan_command(),
                         ['clang-scan-deps', '-format=p1689', '-o', '$out', '--',
                          'clang++', '$ARGS', '-MD', '-MQ', '$out', '-MF', '$DEPFILE',
                          '-c', '-o', '$OBJ', '$in'])

        cc = ClangCPPCompiler([], ['clang++'], '18.1.3', MachineChoice.HOST, env)
        cc.scan_deps = ['clang-scan-deps']
        self.assertIsNone(cc.get_cpp_modules_scan_command())

    def test_depaccumulate(self):
        from mesonbuild.scripts import depaccumulate
        with tempfile.TemporaryDirectory() as tmpdir:
            def write(name, *rules):
                path = os.path.join(tmpdir, name)
                with open(path, 'w', encoding='utf-8') as f:
                    json.dump({'version': 1, 'revision': 0, 'rules': list(rules)}, f)
                return path

            # Descriptions as written by the compilers, without the path of the compiled modules
            a = write('a.json', {'primary-output': 'a.o', 'provides': [{'logical-name': 'a'}],
                                 'requires': [{'logical-name': 'a:part'}, {'logical-name': 'lib'}]})
            part = write('part.json', {'primary-output': 'part.o', 'provides': [{'logical-name': 'a:part'}],
                                       'requires': []})
            main = write('main.json', {'primary-output': 'main.o', 'requires': [{'logical-name': 'a'}]})
            lib = write('lib.json', {'primary-output': 'lib.o', 'provides': [{'logical-name': 'lib'}]})
            out = os.path.join(tmpdir, 'out.dd')

            self.assertEqual(depaccumulate.run(['--own', '3', '--bmi-pattern', '{module}.ifc', out,
                                                a, part, main, lib]), 0)
            with open(out, encoding='utf-8') as f:
                lines = [line for line in f.read().splitlines() if line]
            self.assertEqual(lines, ['ninja_dyndep_version = 1',
                                     # Modules of the target use the compiled module, others use the object
                                     'build a.o | a.ifc: dyndep | a-part.ifc lib.o',
                                     'build part.o | a-part.ifc: dyndep ',
                                     'build main.o : dyndep | a.ifc'])

    def test_depaccumulate_directories(self):
        from mesonbuild.scripts import depaccumulate
        with tempfile.TemporaryDirectory() as tmpdir:
            def write(name, *rules):
                path = os.path.join(tmpdir, name)
                with open(path, 'w', encoding='utf-8') as f:
                    json.dump({'version': 1, 'revision': 0, 'rules': list(rules)}, f)
                return path

            def run(*files, own):
                out = os.path.join(tmpdir, 'out.dd')
                args = ['--own', str(own), '--bmi-pattern', '{dir}/{module}.ifc', out, *files]
                self.assertEqual(depaccumulate.run(args), 0)
                with open(out, encoding='utf-8') as f:
                    return [line for line in f.read().splitlines() if line][1:]

            # Two targets provide a module named m, in their own directory
            app = write('app.json', {'primary-output': 'app.p/main.o', 'requires': [{'logical-name': 'a'}]})
            liba = write('liba.json', {'primary-output': 'liba.p/a.o', 'provides': [{'logical-name': 'a'}],
                                       'requires': [{'logical-name': 'a:part'}]})
            part = write('part.json', {'primary-output': 'liba.p/part.o', 'provides': [{'logical-name': 'a:part'}]})
            libb = write('libb.json', {'primary-output': 'libb.p/b.o', 'provides': [{'logical-name': 'b'}]})
            self.assertEqual(run(liba, part, libb, own=2),
                             ['build liba.p/a.o | liba.p/a.ifc: dyndep | liba.p/a-part.ifc',
                              'build liba.p/part.o | liba.p/a-part.ifc: dyndep '])
            # The module of another target is not known by the file, its object file is used
            self.assertEqual(run(app, liba, part, own=1), ['build app.p/main.o : dyndep | liba.p/a.o'])

            # The same module provided by two targets
            other = write('other.json', {'primary-output': 'libb.p/a.o', 'provides': [{'logical-name': 'a'}]})
            with self.assertRaisesRegex(RuntimeError, 'Module a, required by app.p/main.o, is provided by several targets'):
                run(app, liba, other, own=1)
            # ... which does not matter if it is not required
            self.assertEqual(run(libb, liba, other, own=1), ['build libb.p/b.o | libb.p/b.ifc: dyndep '])
            # The same module provided by two sources of a target
            with self.assertRaisesRegex(RuntimeError, 'Module a is provided by several sources'):
                run(liba, other, own=2)

    def test_cpp_modules_bmi_args(self):
        env = get_fake_env()
        linker = linkers.MSVCDynamicLinker(env, MachineChoice.HOST, [])

        # MSVC writes the modules of a target to its directory, and searches the ones of its dependencies
        msvc = VisualStudioCPPCompiler([], ['cl'], '19.32', MachineChoice.HOST, env, 'x64', linker=linker)
        self.assertEqual(msvc.get_cpp_modules_bmi_args('app.p', []),
                         ['/ifcOutput', 'app.p/', '/ifcSearchDir', 'app.p'])
        self.assertEqual(msvc.get_cpp_modules_bmi_args('app.p', ['liba.p', 'libb.p', 'liba.p']),
                         ['/ifcOutput', 'app.p/', '/ifcSearchDir', 'app.p',
                          '/ifcSearchDir', 'liba.p', '/ifcSearchDir', 'libb.p'])

        self.assertIsNone(msvc.get_cpp_modules_mapper('app.p'))

        # GCC is told where the modules are by a file, written after the scan, with all of them
        gcc = GnuCPPCompiler([], ['g++'], '14.1', MachineChoice.HOST, env)
        self.assertEqual(gcc.get_cpp_modules_mapper('app.p'), 'app.p/depscan.map')
        self.assertEqual(gcc.get_cpp_modules_bmi_args('app.p', ['liba.p']), ['-fmodule-mapper=app.p/depscan.map'])
        # ... which does not exist yet when the sources are scanned
        self.assertEqual(gcc.filter_cpp_modules_scan_args(['-O2', '-fmodule-mapper=app.p/depscan.map', '-Ia']),
                         ['-O2', '-Ia'])
        self.assertEqual(msvc.filter_cpp_modules_scan_args(['/O2', '/ifcOutput', 'app.p/']),
                         ['/O2', '/ifcOutput', 'app.p/'])

    def test_depaccumulate_module_map(self):
        from mesonbuild.scripts import depaccumulate
        with tempfile.TemporaryDirectory() as tmpdir:
            def write(name, *rules):
                path = os.path.join(tmpdir, name)
                with open(path, 'w', encoding='utf-8') as f:
                    json.dump({'version': 1, 'revision': 0, 'rules': list(rules)}, f)
                return path

            app = write('app.json', {'primary-output': 'app.p/main.o', 'requires': [{'logical-name': 'a:part'}]})
            liba = write('liba.json', {'primary-output': 'liba.p/a.o', 'provides': [{'logical-name': 'a'}]})
            part = write('part.json', {'primary-output': 'liba.p/part.o', 'provides': [{'logical-name': 'a:part'}]})
            out = os.path.join(tmpdir, 'out.dd')
            mapper = os.path.join(tmpdir, 'out.map')

            # The modules of the target and of the targets it links with, and the extra one
            args = ['--own', '1', '--bmi-pattern', '{dir}/{module}.gcm', '--module-map', mapper,
                    '--module-map-extra', 'std=gcm.cache/std.gcm', out, app, liba, part]
            self.assertEqual(depaccumulate.run(args), 0)
            with open(mapper, encoding='utf-8') as f:
                self.assertEqual(f.read(), 'a liba.p/a.gcm\na:part liba.p/a-part.gcm\nstd gcm.cache/std.gcm\n')

            # Nothing is written without a file
            os.remove(mapper)
            self.assertEqual(depaccumulate.run(['--own', '1', '--bmi-pattern', '{dir}/{module}.gcm',
                                                '--module-map', '', '--module-map-extra', '', out, app, liba, part]), 0)
            self.assertFalse(os.path.exists(mapper))

    def test_cpp_modules_bmi_pattern(self):
        env = get_fake_env()
        linker = linkers.MSVCDynamicLinker(env, MachineChoice.HOST, [])

        gcc = GnuCPPCompiler([], ['g++'], '14.1', MachineChoice.HOST, env)
        self.assertEqual(gcc.get_cpp_modules_bmi_pattern().format(dir='app.p', module='a-b'), 'app.p/a-b.gcm')

        msvc = VisualStudioCPPCompiler([], ['cl'], '19.32', MachineChoice.HOST, env, 'x64', linker=linker)
        self.assertEqual(msvc.get_cpp_modules_bmi_pattern().format(dir='app.p', module='a.b'), 'app.p/a.b.ifc')

        # Clang names the file after the object file, it needs to be told where to write it
        clang = ClangCPPCompiler([], ['clang++'], '19.1.0', MachineChoice.HOST, env)
        self.assertIsNone(clang.get_cpp_modules_bmi_pattern())

    def test_cpp_modules_scan_command_visualstudio(self):
        env = get_fake_env()
        linker = linkers.MSVCDynamicLinker(env, MachineChoice.HOST, [])

        cc = VisualStudioCPPCompiler(['ccache'], ['cl'], '19.32', MachineChoice.HOST, env, 'x64', linker=linker)
        self.assertEqual(cc.get_cpp_modules_scan_command(),
                         ['cl', '$ARGS', '/scanDependencies', '$out', '/Fo$OBJ', '$in'])

        cc = VisualStudioCPPCompiler([], ['cl'], '19.31', MachineChoice.HOST, env, 'x64', linker=linker)
        self.assertIsNone(cc.get_cpp_modules_scan_command())

    def test_cpp_modules_scan_command_gcc(self):
        env = get_fake_env()

        cc = GnuCPPCompiler(['ccache'], ['g++'], '14.1', MachineChoice.HOST, env)
        self.assertEqual(cc.get_cpp_modules_scan_command(),
                         ['g++', '$ARGS', '-E', '-MD', '-MQ', '$out', '-MF', '$DEPFILE',
                          '-fdeps-format=p1689r5', '-fdeps-file=$out', '-fdeps-target=$OBJ',
                          '-o', os.devnull, '$in'])

        cc = GnuCPPCompiler([], ['g++'], '13.3', MachineChoice.HOST, env)
        self.assertIsNone(cc.get_cpp_modules_scan_command())

    def test_msvc_import_std_id(self):
        env = get_fake_env()
        linker = linkers.MSVCDynamicLinker(env, MachineChoice.HOST, [])
        cc = VisualStudioCPPCompiler([], ['cl'], '19.44.35219', MachineChoice.HOST, env, 'x64', linker=linker)
        std_id = cc.get_import_std_id
        base = ['/MD', '/nologo', '/utf-8', '/EHsc', '/std:c++latest', '/permissive-']

        # What does not matter to the standard library module
        for irrelevant in (['-Isome/dir', '/I.'], ['/W4', '/wd4251', '/WX'], ['/Od'], ['/O2'], ['/Z7'],
                           ['/Fdtarget.pdb', '/Fofile.obj'], ['/showIncludes'], ['/GL', '/Gy'],
                           ['/DNOMINMAX', '-DFOO=1'], ['file.cpp']):
            with self.subTest(irrelevant=irrelevant):
                self.assertEqual(std_id(base + irrelevant), std_id(base))

        # The same arguments in another form
        self.assertEqual(std_id(reversed(base)), std_id(base))
        self.assertEqual(std_id(base + base), std_id(base))
        self.assertEqual(std_id(['-MD', '-nologo', '-utf-8', '-EHsc', '-std:c++latest', '-permissive-']), std_id(base))
        self.assertEqual(std_id(['/MDd', '/MT'] + base), std_id(base))  # the last C runtime wins
        self.assertEqual(std_id(base + ['/D_HAS_EXCEPTIONS']), std_id(base + ['/D_HAS_EXCEPTIONS=1']))

        # What matters, as reported by MSVC with the warning C5050
        for relevant in (['/MDd'], ['/MT'], ['/MTd'], ['/GR-'], ['/fp:fast'], ['/J'], ['/sdl'],
                         ['/guard:cf'], ['/std:c++20'], ['/openmp'], ['/D_ITERATOR_DEBUG_LEVEL=0'],
                         ['/D_HAS_EXCEPTIONS=0'], ['/Zc:wchar_t-'], ['/Zp4'], ['/arch:AVX2'], ['/Gz']):
            with self.subTest(relevant=relevant):
                self.assertNotEqual(std_id(base + relevant), std_id(base))
        self.assertNotEqual(std_id([a for a in base if a != '/utf-8']), std_id(base))

        # A module is only valid for the compiler which built it
        other_version = VisualStudioCPPCompiler([], ['cl'], '19.50.0', MachineChoice.HOST, env, 'x64', linker=linker)
        self.assertNotEqual(other_version.get_import_std_id(base), std_id(base))
        other_arch = VisualStudioCPPCompiler([], ['cl'], '19.44.35219', MachineChoice.HOST, env, 'x86', linker=linker)
        self.assertNotEqual(other_arch.get_import_std_id(base), std_id(base))

        # The arguments are the ones to compile the module with
        self.assertEqual(cc.get_import_std_args(base + ['/Isome', '/Od', '/D_HAS_EXCEPTIONS']),
                         ['/D_HAS_EXCEPTIONS=1', '/EHsc', '/MD', '/permissive-', '/std:c++latest', '/utf-8'])

    def test_intel_fortran_standard_args(self):
        from mesonbuild.compilers.fortran import (
            IntelFortranCompiler, IntelLLVMFortranCompiler,
            IntelClFortranCompiler, IntelLLVMClFortranCompiler,
        )
        standards = {'none': None, 'legacy': 'none', 'f95': 'f95',
                     'f2003': 'f03', 'f2008': 'f08', 'f2018': 'f18'}
        for compiler_class in (IntelFortranCompiler, IntelLLVMFortranCompiler,
                               IntelClFortranCompiler, IntelLLVMClFortranCompiler):
            compiler = object.__new__(compiler_class)
            for standard, value in standards.items():
                with self.subTest(compiler=compiler_class.id, standard=standard):
                    if value is None:
                        expected = []
                    elif compiler_class is IntelLLVMFortranCompiler:
                        expected = ['-stand', value]
                    elif compiler_class is IntelFortranCompiler:
                        expected = ['-stand=' + value]
                    else:
                        expected = ['/stand:' + value]
                    with mock.patch.object(compiler, 'get_compileropt_value', return_value=standard):
                        self.assertEqual(compiler.get_option_std_args(None), expected)

    def test_compiler_args_class_visualstudio(self):
        env = get_fake_env()
        linker = linkers.MSVCDynamicLinker(env, MachineChoice.HOST, [])
        # Version just needs to be > 19.0.0
        cc = VisualStudioCPPCompiler([], [], '20.00', MachineChoice.HOST, env, 'x64', linker=linker)

        a = cc.compiler_args(cc.get_always_args())
        self.assertEqual(a.to_native(copy=True), ['/nologo', '/utf-8', '/Zc:__cplusplus'])

        # Ensure /source-charset: removes /utf-8
        a.append('/source-charset:utf-8')
        self.assertEqual(a.to_native(copy=True), ['/nologo', '/Zc:__cplusplus', '/source-charset:utf-8'])

        # Ensure /execution-charset: removes /utf-8
        a = cc.compiler_args(cc.get_always_args() + ['/execution-charset:utf-8'])
        self.assertEqual(a.to_native(copy=True), ['/nologo', '/Zc:__cplusplus', '/execution-charset:utf-8'])

        # Ensure /validate-charset- removes /utf-8
        a = cc.compiler_args(cc.get_always_args() + ['/validate-charset-'])
        self.assertEqual(a.to_native(copy=True), ['/nologo', '/Zc:__cplusplus', '/validate-charset-'])

        # /showIncludes is needed for build dependency tracking in Ninja
        # See: https://ninja-build.org/manual.html#_deps
        a = cc.compiler_args(cc.get_show_dep_args())
        self.assertEqual(a.to_native(copy=True), ['/showIncludes'])


    def test_clike_sanity_check_drops_link_only_args_when_compile_only(self):
        # When cross-compiling without an exe wrapper, CLikeCompiler's sanity
        # check only compiles and never links because we can't run the
        # executable. Therefore, it doesn't make sense for link-only arguments
        # to be added on the command line. Some compilers warn about unused
        # command line arguments.
        env = get_fake_env()
        linker = linkers.MoldDynamicLinker([], env, MachineChoice.HOST, '-Wl,', [])
        cc = ClangCCompiler([], [], '14.0.0', MachineChoice.HOST, env, linker=linker)
        cc.is_cross = True

        with mock.patch.object(env, 'has_exe_wrapper', return_value=False), \
             mock.patch.object(cc, '_get_basic_compiler_args', return_value=([], ['-fake-cross-link-arg'])), \
             mock.patch.object(Compiler, '_sanity_check_compile_args', return_value=([], ['-Lfake-ldflags-arg'])):
            _, largs = cc._sanity_check_compile_args('foo.c', 'foo.exe')

        self.assertEqual(largs, [])


    def test_msvc_unix_args_to_native(self):
        # joined
        self.assertEqual(MSVCCompiler.unix_args_to_native(['-isystemfoo']), ['/Ifoo'])
        self.assertEqual(MSVCCompiler.unix_args_to_native(['-idirafterfoo']), ['/Ifoo'])
        self.assertEqual(MSVCCompiler.unix_args_to_native(['-iquotefoo']), ['/Ifoo'])

        # with = separator
        self.assertEqual(MSVCCompiler.unix_args_to_native(['-isystem=foo']), ['/Ifoo'])
        self.assertEqual(MSVCCompiler.unix_args_to_native(['-idirafter=foo']), ['/Ifoo'])
        self.assertEqual(MSVCCompiler.unix_args_to_native(['-iquote=foo']), ['/Ifoo'])

        # as separate argument
        self.assertEqual(MSVCCompiler.unix_args_to_native(['-isystem', 'foo']), ['/Ifoo'])
        self.assertEqual(MSVCCompiler.unix_args_to_native(['-idirafter', 'foo']), ['/Ifoo'])
        self.assertEqual(MSVCCompiler.unix_args_to_native(['-iquote', 'foo']), ['/Ifoo'])

    def test_clangcl_unix_args_to_native(self):
        # joined
        self.assertEqual(ClangClCompiler.unix_args_to_native(['-isystemfoo']), ['/clang:-isystemfoo'])
        self.assertEqual(ClangClCompiler.unix_args_to_native(['-idirafterfoo']), ['/clang:-idirafterfoo'])
        self.assertEqual(ClangClCompiler.unix_args_to_native(['-iquotefoo']), ['/clang:-iquotefoo'])

        # with = separator
        self.assertEqual(ClangClCompiler.unix_args_to_native(['-isystem=foo']), ['/clang:-isystemfoo'])
        self.assertEqual(ClangClCompiler.unix_args_to_native(['-idirafter=foo']), ['/clang:-idirafterfoo'])
        self.assertEqual(ClangClCompiler.unix_args_to_native(['-iquote=foo']), ['/clang:-iquotefoo'])

        # as separate argument
        self.assertEqual(ClangClCompiler.unix_args_to_native(['-isystem', 'foo']), ['/clang:-isystemfoo'])
        self.assertEqual(ClangClCompiler.unix_args_to_native(['-idirafter', 'foo']), ['/clang:-idirafterfoo'])
        self.assertEqual(ClangClCompiler.unix_args_to_native(['-iquote', 'foo']), ['/clang:-iquotefoo'])

    def test_d_unix_args_to_native(self):
        env = get_fake_env()
        linker = linkers.GnuBFDDynamicLinker([], env, MachineChoice.HOST, ManyInOneLinkerOptionStyle('-Wl,', ','), [])
        dmd = DmdDCompiler([], 'fake', MachineChoice.HOST, env, 'arch', linker=linker)
        ldc = LLVMDCompiler([], 'fake', MachineChoice.HOST, env, 'arch', linker=linker)

        for comp in (dmd, ldc):
            with self.subTest(compiler=comp.id):
                self.assertEqual(
                    comp.unix_args_to_native(['/usr/lib/libfoo.so', 'libbar.so', 'libbaz.a', 'libqux.lib']),
                    ['-L=/usr/lib/libfoo.so', '-L=libbar.so', '-L=libbaz.a', '-L=libqux.lib']
                )
                self.assertEqual(
                    comp.unix_args_to_native(['-lfoo', '-L/usr/local/lib', '-pthread', '-Wl,-rpath=/foo']),
                    ['-L=-lfoo', '-L=-L/usr/local/lib', '-L=-rpath=/foo']
                )

    def _fake_msvc_cc(self, cflags='-DCFLAG', ldflags='/SUBSYSTEM:CONSOLE'):
        with mock.patch.dict(os.environ, {'CFLAGS': cflags, 'LDFLAGS': ldflags}):
            env = get_fake_env()
        env.add_lang_args('c', VisualStudioCCompiler, MachineChoice.HOST)
        linker = linkers.MSVCDynamicLinker(env, MachineChoice.HOST, [])
        return VisualStudioCCompiler([], [], '20.00', MachineChoice.HOST, env, 'x64', linker=linker)

    def _fake_gnu_cc(self, cflags='-DCFLAG', ldflags='-Wl,-O1',
                     linker_cls=linkers.GnuBFDDynamicLinker):
        with mock.patch.dict(os.environ, {'CFLAGS': cflags, 'LDFLAGS': ldflags}):
            env = get_fake_env()
        env.add_lang_args('c', GnuCCompiler, MachineChoice.HOST)
        linker = linker_cls([], env, MachineChoice.HOST,
                            ManyInOneLinkerOptionStyle('-Wl,', ','), [])
        return GnuCCompiler([], [], 'fake', MachineChoice.HOST, env, linker=linker)

    def assertAfterLink(self, args: T.List[str], flag: str) -> None:
        '''Assert that a linker-only flag is passed exactly once, after /link.'''
        self.assertEqual(args.count(flag), 1, f'{flag} not passed exactly once in {args}')
        self.assertIn('/link', args)
        self.assertLess(args.index('/link'), args.index(flag), f'{flag} passed before /link in {args}')

    def test_sanity_check_args_msvc(self):
        cc = self._fake_msvc_cc()
        args, largs = cc._sanity_check_compile_args('t.c', 't.exe')
        # external link args are passed once, and after /link
        self.assertAfterLink(largs, '/SUBSYSTEM:CONSOLE')
        self.assertNotIn('/SUBSYSTEM:CONSOLE', args)
        # so are the linker's own always args
        self.assertAfterLink(largs, '/release')
        self.assertNotIn('/release', args)
        # external compile args are passed to the compiler, not to the linker
        self.assertNotIn('-DCFLAG', largs)
        self.assertEqual(args.count('-DCFLAG'), 1, args)
        # linking, so name the executable with /Fe even if it is not a .exe
        self.assertIn('/Fet.exe', args)
        dll_args, _ = cc._sanity_check_compile_args('t.c', 't.dll')
        self.assertIn('/Fet.dll', dll_args)

    def test_sanity_check_args_msvc_compile_only(self):
        cc = self._fake_msvc_cc()
        cc.is_cross = True
        with mock.patch.object(cc.environment, 'has_exe_wrapper', lambda: False):
            args, largs = cc._sanity_check_compile_args('t.c', 't.exe')
        # not linking: no linker arguments at all, and the output is an object
        self.assertEqual(largs, [])
        self.assertNotIn('/link', args)
        self.assertNotIn('/SUBSYSTEM:CONSOLE', args)
        self.assertIn('/Fot.exe', args)
        self.assertIn(cc.get_compile_only_args()[0], args)

    def test_sanity_check_args_gnu(self):
        cc = self._fake_gnu_cc()
        args, largs = cc._sanity_check_compile_args('t.c', 't.exe')
        # external args must reach the probe, but only once
        self.assertEqual(args.count('-DCFLAG'), 1, args)
        self.assertEqual((args + largs).count('-Wl,-O1'), 1, (args, largs))
        self.assertIn('-Wl,-O1', largs)

    def test_compiler_check_args_msvc(self):
        cc = self._fake_msvc_cc()
        args = cc.build_wrapper_args(None, None, CompileCheckMode.LINK).to_native()
        # linker-only flags belong after /link, not on the compiler command line
        self.assertAfterLink(args, '/release')
        self.assertAfterLink(args, '/SUBSYSTEM:CONSOLE')
        args = cc.build_wrapper_args(None, None, CompileCheckMode.COMPILE).to_native()
        self.assertNotIn('/release', args)
        self.assertNotIn('/link', args)

    def test_compiler_check_args_os2(self):
        # the linker's always args (-Zomf on OS/2) must reach link mode checks
        cc = self._fake_gnu_cc(linker_cls=linkers.OS2OmfDynamicLinker)
        args = cc.build_wrapper_args(None, None, CompileCheckMode.LINK)
        self.assertEqual(list(args).count('-Zomf'), 1, args)
        self.assertNotIn('-Zomf', cc.build_wrapper_args(None, None, CompileCheckMode.COMPILE))

    def test_find_library_args_msvc(self):
        cc = self._fake_msvc_cc()

        def fake_links(code, *, extra_args=None, **kwargs):
            args = cc.build_wrapper_args(extra_args, None, CompileCheckMode.LINK).to_native()
            self.assertAfterLink(args, '/release')
            return (True, False)

        with mock.patch.object(cc, 'links', fake_links):
            cc.find_library('foo', [])

    def test_compiler_args_class_gnuld(self):
        ## Test --start/end-group
        # QccCCompiler shares GnuCCompiler's GNU-linker group/dedup handling
        # unmodified, so it must behave identically here.
        for cls in (GnuCCompiler, QccCCompiler):
            with self.subTest(compiler=cls.__name__):
                env = get_fake_env()
                linker = linkers.GnuBFDDynamicLinker([], env, MachineChoice.HOST, ManyInOneLinkerOptionStyle('-Wl,', ','), [])
                gcc = cls([], [], 'fake', MachineChoice.HOST, env, linker=linker)
                ## Ensure that the fake compiler is never called by overriding the relevant function
                gcc.get_default_include_dirs = mock.Mock(return_value=['/usr/include', '/usr/share/include', '/usr/local/include'])
                ## Test that 'direct' append and extend works
                l = gcc.compiler_args(['-Lfoodir', '-lfoo'])
                self.assertEqual(l.to_native(copy=True), ['-Lfoodir', '-lfoo'])
                # Direct-adding a library and a libpath appends both correctly
                l.extend_direct(['-Lbardir', '-lbar'])
                self.assertEqual(l.to_native(copy=True), ['-Lfoodir', '-Wl,--start-group', '-lfoo', '-Lbardir', '-lbar', '-Wl,--end-group'])
                # Direct-adding the same library again still adds it
                l.append_direct('-lbar')
                self.assertEqual(l.to_native(copy=True), ['-Lfoodir', '-Wl,--start-group', '-lfoo', '-Lbardir', '-lbar', '-lbar', '-Wl,--end-group'])
                # Direct-adding with absolute path deduplicates
                abspath = str(Path('/libbaz.a').resolve())
                l.append_direct(abspath)
                self.assertEqual(l.to_native(copy=True), ['-Lfoodir', '-Wl,--start-group', '-lfoo', '-Lbardir', '-lbar', '-lbar', abspath, '-Wl,--end-group'])
                # Adding libbaz again does nothing
                l.append_direct(abspath)
                self.assertEqual(l.to_native(copy=True), ['-Lfoodir', '-Wl,--start-group', '-lfoo', '-Lbardir', '-lbar', '-lbar', abspath, '-Wl,--end-group'])
                # Adding a non-library argument doesn't include it in the group
                l += ['-Lfoo', '-Wl,--export-dynamic']
                self.assertEqual(l.to_native(copy=True), ['-Lfoo', '-Lfoodir', '-Wl,--start-group', '-lfoo', '-Lbardir', '-lbar', '-lbar', abspath, '-Wl,--end-group', '-Wl,--export-dynamic'])
                # -Wl,-lfoo is detected as a library and gets added to the group
                l.append('-Wl,-ldl')
                self.assertEqual(l.to_native(copy=True), ['-Lfoo', '-Lfoodir', '-Wl,--start-group', '-lfoo', '-Lbardir', '-lbar', '-lbar', abspath, '-Wl,--export-dynamic', '-Wl,-ldl', '-Wl,--end-group'])

    def test_compiler_args_remove_system(self):
        ## Test --start/end-group
        # See test_compiler_args_class_gnuld for why QccCCompiler is included
        # here too.
        for cls in (GnuCCompiler, QccCCompiler):
            with self.subTest(compiler=cls.__name__):
                env = get_fake_env()
                linker = linkers.GnuBFDDynamicLinker([], env, MachineChoice.HOST, ManyInOneLinkerOptionStyle('-Wl,', ','), [])
                gcc = cls([], [], 'fake', MachineChoice.HOST, env, linker=linker)
                ## Ensure that the fake compiler is never called by overriding the relevant function
                gcc.get_default_include_dirs = mock.Mock(return_value=['/usr/include', '/usr/share/include', '/usr/local/include'])
                ## Test that 'direct' append and extend works
                l = gcc.compiler_args(['-Lfoodir', '-lfoo'])
                self.assertEqual(l.to_native(copy=True), ['-Lfoodir', '-lfoo'])
                ## Test that to_native removes all system includes
                l += ['-isystem/usr/include', '-isystem=/usr/share/include', '-DSOMETHING_IMPORTANT=1', '-isystem', '/usr/local/include']
                self.assertEqual(l.to_native(copy=True), ['-Lfoodir', '-lfoo', '-DSOMETHING_IMPORTANT=1'])

    def test_qnx_platform_disables_pthread_flags(self):
        # Threading is a platform property (QNX's libc includes pthreads)
        # handled via MachineInfo.is_qnx() - so this applies to any compiler on QNX.
        qnx = mesonbuild.envconfig.MachineInfo(
            system='qnx', cpu_family='x86_64', cpu='x86_64',
            endian='little', kernel=None, subsystem=None)

        for cls in (GnuCCompiler, QccCCompiler):
            with self.subTest(compiler=cls.__name__):
                env = get_fake_env()
                env.machines.host = qnx
                linker = linkers.GnuBFDDynamicLinker([], env, MachineChoice.HOST, ManyInOneLinkerOptionStyle('-Wl,', ','), [])
                cc = cls([], [], 'fake', MachineChoice.HOST, env, linker=linker)

                self.assertEqual(cc.thread_flags(), [])
                self.assertEqual(cc.thread_link_flags(), [])

        # A non-QNX target still gets the normal -pthread.
        linux = mesonbuild.envconfig.MachineInfo(
            system='linux', cpu_family='x86_64', cpu='x86_64',
            endian='little', kernel='linux', subsystem=None)
        for cls in (GnuCCompiler, QccCCompiler):
            with self.subTest(compiler=cls.__name__):
                env = get_fake_env()
                env.machines.host = linux
                linker = linkers.GnuBFDDynamicLinker([], env, MachineChoice.HOST, ManyInOneLinkerOptionStyle('-Wl,', ','), [])
                cc = cls([], [], 'fake', MachineChoice.HOST, env, linker=linker)

                self.assertEqual(cc.thread_flags(), ['-pthread'])
                self.assertEqual(cc.thread_link_flags(), ['-pthread'])

    def test_symbolextractor_dispatches_qnx_to_gnu_syms(self):
        # QNX ships GNU binutils, so a native QNX build should use the same
        # readelf/nm-based extraction as Linux/Hurd/Haiku, not dummy_syms()
        # (which forces a relink every time).
        se = mesonbuild.scripts.symbolextractor
        with mock.patch.object(se.mesonlib, 'is_linux', return_value=False), \
             mock.patch.object(se.mesonlib, 'is_hurd', return_value=False), \
             mock.patch.object(se.mesonlib, 'is_haiku', return_value=False), \
             mock.patch.object(se.mesonlib, 'is_qnx', return_value=True), \
             mock.patch.object(se, 'gnu_syms') as mock_gnu_syms, \
             mock.patch.object(se, 'dummy_syms') as mock_dummy_syms:
            options = argparse.Namespace(cross_host=None, builddir='builddir',
                                         libfilename='lib.so', impfilename='lib.imp',
                                         outfilename='out.symbols')
            se.gen_symbols(options)
            mock_gnu_syms.assert_called_once_with('lib.so', 'out.symbols')
            mock_dummy_syms.assert_not_called()

    def test_jni_platform_include_dir_qnx(self):
        # JNI's jni_md.h lives in a per-OS subdirectory of a JDK's include/
        # dir; QNX-targeting JDKs use 'qnx', matching the lowercase-OS-name
        # convention used for every other platform here.
        to_dir = mesonbuild.dependencies.dev.JNISystemDependency.get_platform_include_dir

        def machine(system: str) -> mesonbuild.envconfig.MachineInfo:
            return mesonbuild.envconfig.MachineInfo(
                system=system, cpu_family='x86_64', cpu='x86_64',
                endian='little', kernel=None, subsystem=None)

        self.assertEqual(to_dir(machine('qnx')), 'qnx')
        self.assertEqual(to_dir(machine('linux')), 'linux')
        self.assertIsNone(to_dir(machine('some-made-up-os')))

    def test_qcc_dependency_and_coverage_args(self):
        # qcc/q++ mixin overrides that are pure argument-list transforms and
        # need no real compiler binary or environment plumbing to exercise.
        for cls in (QccCCompiler, QccCPPCompiler):
            with self.subTest(compiler=cls.__name__):
                env = get_fake_env()
                qcc = cls([], [], 'fake', MachineChoice.HOST, env)

                # Plain '-MD'/'-MF'/'-MQ' collide with qcc's own flag meanings; see
                # get_dependency_gen_args().
                self.assertEqual(
                    qcc.get_dependency_gen_args('out.o', 'out.o.d'),
                    ['-Wc,-MQ,out.o', '-Wc,-MMD', '-Wc,-MP', '-Wc,-MF,out.o.d'])

                self.assertEqual(qcc.get_coverage_args(), ['-fprofile-arcs', '-ftest-coverage'])
                self.assertEqual(qcc.get_coverage_link_args(), ['-fprofile-arcs', '-ftest-coverage'])

    def test_qcc_runtime_library_auto_link_args(self):
        # qcc's driver doesn't auto-link the runtime for '-fopenmp',
        # '-fprofile-generate', or '-fsanitize=<name>' like gcc's driver does.
        for cls in (QccCCompiler, QccCPPCompiler):
            with self.subTest(compiler=cls.__name__):
                env = get_fake_env()
                linker = linkers.GnuBFDDynamicLinker([], env, MachineChoice.HOST, ManyInOneLinkerOptionStyle('-Wl,', ','), [])
                qcc = cls([], [], 'fake', MachineChoice.HOST, env, linker=linker)

                self.assertEqual(qcc.openmp_link_flags(), ['-fopenmp', '-lgomp'])

                self.assertEqual(qcc.get_profile_generate_args(), ['-fprofile-generate', '-fprofile-arcs'])

                # A trailing forced '-lc' accompanies any linked sanitizer runtime:
                # on SDP 8.0, libgcc_eh.a's __gthread_once needs pthread_once,
                # which '-Wl,--as-needed' will otherwise drop from a shared
                # library link with no other pthread-touching reference.
                keep_libc = ['-Wl,--no-as-needed', '-lc', '-Wl,--as-needed']
                self.assertEqual(qcc.sanitizer_link_args(None, ['address']),
                                 ['-fsanitize=address', '-lasan'] + keep_libc)
                self.assertEqual(qcc.sanitizer_link_args(None, ['undefined']),
                                 ['-fsanitize=undefined', '-lubsan'] + keep_libc)
                self.assertEqual(qcc.sanitizer_link_args(None, ['address', 'leak']),
                                 ['-fsanitize=address,leak', '-lasan', '-llsan'] + keep_libc)
                # No libtsan in this SDP, so 'thread' passes through unaugmented,
                # and since no runtime was linked, '-lc' isn't forced either.
                self.assertEqual(qcc.sanitizer_link_args(None, ['thread']), ['-fsanitize=thread'])
                self.assertEqual(qcc.sanitizer_link_args(None, []), [])

    def test_qcc_preprocess_only_args(self):
        # Bare '-P' is silently dropped by qcc's driver; '-Wp,-P' is required.
        for cls, suffix in ((QccCCompiler, '-xc'), (QccCPPCompiler, '-xc++')):
            with self.subTest(compiler=cls.__name__):
                env = get_fake_env()
                qcc = cls([], [], 'fake', MachineChoice.HOST, env)

                self.assertEqual(qcc.get_preprocess_only_args(), ['-E', '-Wp,-P'])
                # get_preprocess_to_file_args() builds on get_preprocess_only_args().
                self.assertEqual(qcc.get_preprocess_to_file_args(), ['-E', '-Wp,-P', suffix])

    def test_pkgconfig_define_feature_validator(self):
        # One pair is a flat list of two strings, and needs no newer Meson.
        self.assertEqual(list(_pkgconfig_define_feature_validator([])), [])
        self.assertEqual(list(_pkgconfig_define_feature_validator(['prefix', '/tmp'])), [])
        self.assertEqual(len(list(_pkgconfig_define_feature_validator(['prefix', '/tmp', 'libdir', '/x']))), 1)

    def test_dirmaker_makedirs_raises_on_file_conflict(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmpdir:
            # Create a file where makedirs later expects a directory.
            conflict = os.path.join(tmpdir, 'bin', 'p11-kit')
            os.makedirs(os.path.join(tmpdir, 'bin'))
            with open(conflict, 'w') as f:
                f.write('')
            dm = DirMaker(open(os.devnull, 'w'), os.makedirs)
            # Trying to treat the file as a directory must raise a MesonException
            # rather than the cryptic FileExistsError from os.makedirs.
            with self.assertRaises(MesonException) as ctx:
                dm.makedirs(os.path.join(tmpdir, 'bin', 'p11-kit', 'sub'), exist_ok=True)
            self.assertIn('p11-kit', str(ctx.exception))

    def test_qcc_unsupported_features_raise(self):
        # qcc/q++ have no alternate-linker-selection equivalent, so Meson
        # must refuse it instead of silently emitting a flag known not to work.
        for cls in (QccCCompiler, QccCPPCompiler):
            with self.subTest(compiler=cls.__name__):
                with self.assertRaises(MesonException):
                    cls.use_linker_args('lld', '1.0')

    def test_qcc_lto_works_but_thinlto_cache_raises(self):
        # Plain LTO uses GnuCompiler's unmodified flags and needs no
        # override; ThinLTO's incremental-cache flag is rejected by cc1.
        for cls in (QccCCompiler, QccCPPCompiler):
            with self.subTest(compiler=cls.__name__):
                env = get_fake_env()
                qcc = cls([], [], '12.2.0', MachineChoice.HOST, env, defines={})

                self.assertEqual(qcc.get_lto_compile_args(threads=0), ['-flto=auto'])
                self.assertEqual(qcc.get_lto_compile_args(threads=4), ['-flto=4'])
                self.assertEqual(qcc.get_lto_link_args(threads=0), ['-flto=auto'])

                with self.assertRaises(EnvironmentException):
                    qcc.get_lto_compile_args(threads=0, thinlto_cache_dir='/tmp/cache')
                with self.assertRaises(EnvironmentException):
                    qcc.get_thinlto_cache_args('/tmp/cache')

    def test_qcc_default_include_dirs_uses_double_verbose(self):
        # qcc/q++ print no banner for plain '-v'; '-vv' is required.
        with mock.patch('mesonbuild.compilers.mixins.gnu.gnulike_default_include_dirs') as m:
            m.return_value = ['/usr/include']
            env = get_fake_env()
            qcc = QccCCompiler([], ['qcc'], 'fake', MachineChoice.HOST, env)
            self.assertEqual(qcc.get_default_include_dirs(), ['/usr/include'])
            self.assertEqual(m.call_args.kwargs.get('verbosity_arg'), '-vv')

    def test_qcc_sanity_check_compile_args(self):
        # qcc rejects '-c' mixed into an already link-shaped command, so
        # compile and link modes must stay mutually exclusive.

        # Each subtest gets its own environment and compiler, so neither can
        # see state left behind by the other.
        def make_qcc() -> QccCCompiler:
            env = get_fake_env()
            linker = linkers.GnuBFDDynamicLinker([], env, MachineChoice.HOST, ManyInOneLinkerOptionStyle('-Wl,', ','), [])
            qcc = QccCCompiler([], ['qcc'], 'fake', MachineChoice.HOST, env, linker=linker)
            env.add_lang_args('c', QccCCompiler, MachineChoice.HOST)
            env.coredata.process_compiler_options('c', qcc, '')
            return qcc

        # Not cross (or cross with an exe wrapper): a link-shaped command,
        # source and output named directly, no '-c'.
        with self.subTest('native'):
            qcc = make_qcc()
            self.assertFalse(qcc.is_cross)
            args, largs = qcc._sanity_check_compile_args('sanity.c', 'sanity.exe')
            self.assertNotIn('-c', args)
            self.assertIn('sanity.c', args)
            self.assertIn('sanity.exe', args)
            self.assertEqual(largs, [])

        # Cross without an exe wrapper: a compile-only command instead.
        with self.subTest('cross without exe wrapper'):
            qcc = make_qcc()
            qcc.is_cross = True
            with mock.patch.object(qcc.environment, 'has_exe_wrapper', return_value=False):
                args, largs = qcc._sanity_check_compile_args('sanity.c', 'sanity.exe')
            self.assertIn('-c', args)
            self.assertIn('sanity.c', args)

    def test_string_templates_substitution(self):
        dictfunc = mesonbuild.mesonlib.get_filenames_templates_dict
        substfunc = mesonbuild.mesonlib.substitute_values
        ME = mesonbuild.mesonlib.MesonException

        # Identity
        self.assertEqual(dictfunc([], []), {})

        # One input, no outputs
        inputs = ['bar/foo.c.in']
        outputs = []
        ret = dictfunc(inputs, outputs)
        d = {'@INPUT@': inputs, '@INPUT0@': inputs[0],
             '@PLAINNAME0@': 'foo.c.in', '@BASENAME0@': 'foo.c',
             '@PLAINNAME@': 'foo.c.in', '@BASENAME@': 'foo.c'}
        # Check dictionary
        self.assertEqual(ret, d)
        # Check substitutions
        cmd = ['some', 'ordinary', 'strings']
        self.assertEqual(substfunc(cmd, d), cmd)
        cmd = ['@INPUT@.out', 'ordinary', 'strings']
        self.assertEqual(substfunc(cmd, d), [inputs[0] + '.out'] + cmd[1:])
        cmd = ['@INPUT0@.out', '@PLAINNAME@.ok', 'strings']
        self.assertEqual(substfunc(cmd, d),
                         [inputs[0] + '.out'] + [d['@PLAINNAME@'] + '.ok'] + cmd[2:])
        cmd = ['@INPUT@', '@BASENAME@.hah', 'strings']
        self.assertEqual(substfunc(cmd, d),
                         inputs + [d['@BASENAME@'] + '.hah'] + cmd[2:])
        cmd = ['@OUTPUT@']
        self.assertRaises(ME, substfunc, cmd, d)

        # One input, one output
        inputs = ['bar/foo.c.in']
        outputs = ['out.c']
        ret = dictfunc(inputs, outputs)
        d = {'@INPUT@': inputs, '@INPUT0@': inputs[0],
             '@PLAINNAME0@': 'foo.c.in', '@BASENAME0@': 'foo.c',
             '@PLAINNAME@': 'foo.c.in', '@BASENAME@': 'foo.c',
             '@OUTPUT@': outputs, '@OUTPUT0@': outputs[0], '@OUTDIR@': '.'}
        # Check dictionary
        self.assertEqual(ret, d)
        # Check substitutions
        cmd = ['some', 'ordinary', 'strings']
        self.assertEqual(substfunc(cmd, d), cmd)
        cmd = ['@INPUT@ @OUTPUT@']
        self.assertEqual(substfunc(cmd, d),
                         [f'{inputs[0]} {outputs[0]}'])
        cmd = ['@INPUT@.out', '@OUTPUT@', 'strings']
        self.assertEqual(substfunc(cmd, d),
                         [inputs[0] + '.out'] + outputs + cmd[2:])
        cmd = ['@INPUT0@.out', '@PLAINNAME@.ok', '@OUTPUT0@']
        self.assertEqual(substfunc(cmd, d),
                         [inputs[0] + '.out', d['@PLAINNAME@'] + '.ok'] + outputs)
        cmd = ['@INPUT@', '@BASENAME@.hah', 'strings']
        self.assertEqual(substfunc(cmd, d),
                         inputs + [d['@BASENAME@'] + '.hah'] + cmd[2:])

        # One input, one output with a subdir
        outputs = ['dir/out.c']
        ret = dictfunc(inputs, outputs)
        d = {'@INPUT@': inputs, '@INPUT0@': inputs[0],
             '@PLAINNAME0@': 'foo.c.in', '@BASENAME0@': 'foo.c',
             '@PLAINNAME@': 'foo.c.in', '@BASENAME@': 'foo.c',
             '@OUTPUT@': outputs, '@OUTPUT0@': outputs[0], '@OUTDIR@': 'dir'}
        # Check dictionary
        self.assertEqual(ret, d)

        # Two inputs, no outputs
        inputs = ['bar/foo.c.in', 'baz/foo.c.in']
        outputs = []
        ret = dictfunc(inputs, outputs)
        d = {'@INPUT@': inputs, '@INPUT0@': inputs[0], '@INPUT1@': inputs[1],
             '@PLAINNAME0@': 'foo.c.in', '@PLAINNAME1@': 'foo.c.in',
             '@BASENAME0@': 'foo.c', '@BASENAME1@': 'foo.c'}
        # Check dictionary
        self.assertEqual(ret, d)
        # Check substitutions
        cmd = ['some', 'ordinary', 'strings']
        self.assertEqual(substfunc(cmd, d), cmd)
        cmd = ['@INPUT@', 'ordinary', 'strings']
        self.assertEqual(substfunc(cmd, d), inputs + cmd[1:])
        cmd = ['@INPUT0@.out', 'ordinary', 'strings']
        self.assertEqual(substfunc(cmd, d), [inputs[0] + '.out'] + cmd[1:])
        cmd = ['@INPUT0@.out', '@INPUT1@.ok', 'strings']
        self.assertEqual(substfunc(cmd, d), [inputs[0] + '.out', inputs[1] + '.ok'] + cmd[2:])
        cmd = ['@INPUT0@', '@INPUT1@', 'strings']
        self.assertEqual(substfunc(cmd, d), inputs + cmd[2:])
        # Many inputs, can't use @INPUT@ like this
        cmd = ['@INPUT@.out', 'ordinary', 'strings']
        self.assertRaises(ME, substfunc, cmd, d)
        # Not enough inputs
        cmd = ['@INPUT2@.out', 'ordinary', 'strings']
        self.assertRaises(ME, substfunc, cmd, d)
        # Too many inputs
        cmd = ['@PLAINNAME@']
        self.assertRaises(ME, substfunc, cmd, d)
        cmd = ['@BASENAME@']
        self.assertRaises(ME, substfunc, cmd, d)
        # No outputs
        cmd = ['@OUTPUT@']
        self.assertRaises(ME, substfunc, cmd, d)
        cmd = ['@OUTPUT0@']
        self.assertRaises(ME, substfunc, cmd, d)
        cmd = ['@OUTDIR@']
        self.assertRaises(ME, substfunc, cmd, d)

        # Two inputs, one output
        outputs = ['dir/out.c']
        ret = dictfunc(inputs, outputs)
        d = {'@INPUT@': inputs, '@INPUT0@': inputs[0], '@INPUT1@': inputs[1],
             '@PLAINNAME0@': 'foo.c.in', '@PLAINNAME1@': 'foo.c.in',
             '@BASENAME0@': 'foo.c', '@BASENAME1@': 'foo.c',
             '@OUTPUT@': outputs, '@OUTPUT0@': outputs[0], '@OUTDIR@': 'dir'}
        # Check dictionary
        self.assertEqual(ret, d)
        # Check substitutions
        cmd = ['some', 'ordinary', 'strings']
        self.assertEqual(substfunc(cmd, d), cmd)
        cmd = ['@OUTPUT@', 'ordinary', 'strings']
        self.assertEqual(substfunc(cmd, d), outputs + cmd[1:])
        cmd = ['@OUTPUT@.out', 'ordinary', 'strings']
        self.assertEqual(substfunc(cmd, d), [outputs[0] + '.out'] + cmd[1:])
        cmd = ['@OUTPUT0@.out', '@INPUT1@.ok', 'strings']
        self.assertEqual(substfunc(cmd, d), [outputs[0] + '.out', inputs[1] + '.ok'] + cmd[2:])
        # Many inputs, can't use @INPUT@ like this
        cmd = ['@INPUT@.out', 'ordinary', 'strings']
        self.assertRaises(ME, substfunc, cmd, d)
        # Not enough inputs
        cmd = ['@INPUT2@.out', 'ordinary', 'strings']
        self.assertRaises(ME, substfunc, cmd, d)
        # Not enough outputs
        cmd = ['@OUTPUT2@.out', 'ordinary', 'strings']
        self.assertRaises(ME, substfunc, cmd, d)

        # Two inputs, two outputs
        outputs = ['dir/out.c', 'dir/out2.c']
        ret = dictfunc(inputs, outputs)
        d = {'@INPUT@': inputs, '@INPUT0@': inputs[0], '@INPUT1@': inputs[1],
             '@PLAINNAME0@': 'foo.c.in', '@PLAINNAME1@': 'foo.c.in',
             '@BASENAME0@': 'foo.c', '@BASENAME1@': 'foo.c',
             '@OUTPUT@': outputs, '@OUTPUT0@': outputs[0], '@OUTPUT1@': outputs[1],
             '@OUTDIR@': 'dir'}
        # Check dictionary
        self.assertEqual(ret, d)
        # Check substitutions
        cmd = ['some', 'ordinary', 'strings']
        self.assertEqual(substfunc(cmd, d), cmd)
        cmd = ['@OUTPUT@', 'ordinary', 'strings']
        self.assertEqual(substfunc(cmd, d), outputs + cmd[1:])
        cmd = ['@OUTPUT0@', '@OUTPUT1@', 'strings']
        self.assertEqual(substfunc(cmd, d), outputs + cmd[2:])
        cmd = ['@OUTPUT0@.out', '@INPUT1@.ok', '@OUTDIR@']
        self.assertEqual(substfunc(cmd, d), [outputs[0] + '.out', inputs[1] + '.ok', 'dir'])
        # Many inputs, can't use @INPUT@ like this
        cmd = ['@INPUT@.out', 'ordinary', 'strings']
        self.assertRaises(ME, substfunc, cmd, d)
        # Not enough inputs
        cmd = ['@INPUT2@.out', 'ordinary', 'strings']
        self.assertRaises(ME, substfunc, cmd, d)
        # Not enough outputs
        cmd = ['@OUTPUT2@.out', 'ordinary', 'strings']
        self.assertRaises(ME, substfunc, cmd, d)
        # Many outputs, can't use @OUTPUT@ like this
        cmd = ['@OUTPUT@.out', 'ordinary', 'strings']
        self.assertRaises(ME, substfunc, cmd, d)

    def test_needs_exe_wrapper_override(self):
        config = ConfigParser()
        config['binaries'] = {
            'c': '\'/usr/bin/gcc\'',
        }
        config['host_machine'] = {
            'system': '\'linux\'',
            'cpu_family': '\'arm\'',
            'cpu': '\'armv7\'',
            'endian': '\'little\'',
        }
        # Can not be used as context manager because we need to
        # open it a second time and this is not possible on
        # Windows.
        configfile = tempfile.NamedTemporaryFile(mode='w+', delete=False, encoding='utf-8')
        configfilename = configfile.name
        config.write(configfile)
        configfile.flush()
        configfile.close()
        opts = get_fake_options()
        opts.cross_file = (configfilename,)
        env = get_fake_env(opts=opts)
        detected_value = env.need_exe_wrapper()
        os.unlink(configfilename)

        desired_value = not detected_value
        config['properties'] = {
            'needs_exe_wrapper': 'true' if desired_value else 'false'
        }

        configfile = tempfile.NamedTemporaryFile(mode='w+', delete=False, encoding='utf-8')
        configfilename = configfile.name
        config.write(configfile)
        configfile.close()
        opts = get_fake_options()
        opts.cross_file = (configfilename,)
        env = get_fake_env(opts=opts)
        forced_value = env.need_exe_wrapper()
        os.unlink(configfilename)

        self.assertEqual(forced_value, desired_value)

    def test_listify(self):
        listify = mesonbuild.mesonlib.listify
        # Test sanity
        self.assertEqual([1], listify(1))
        self.assertEqual([], listify([]))
        self.assertEqual([1], listify([1]))
        # Test flattening
        self.assertEqual([1, 2, 3], listify([1, [2, 3]]))
        self.assertEqual([1, 2, 3], listify([1, [2, [3]]]))
        self.assertEqual([1, [2, [3]]], listify([1, [2, [3]]], flatten=False))
        # Test flattening and unholdering
        class TestHeldObj(mesonbuild.mesonlib.HoldableObject):
            def __init__(self, val: int) -> None:
                self._val = val
        class MockInterpreter:
            def __init__(self) -> None:
                self.subproject = ''
                self.environment = None
        heldObj1 = TestHeldObj(1)
        holder1 = ObjectHolder(heldObj1, MockInterpreter())
        self.assertEqual([holder1], listify(holder1))
        self.assertEqual([holder1], listify([holder1]))
        self.assertEqual([holder1, 2], listify([holder1, 2]))
        self.assertEqual([holder1, 2, 3], listify([holder1, 2, [3]]))

    def test_extract_as_list(self):
        extract = mesonbuild.mesonlib.extract_as_list
        # Test sanity
        kwargs = {'sources': [1, 2, 3]}
        self.assertEqual([1, 2, 3], extract(kwargs, 'sources'))
        self.assertEqual(kwargs, {'sources': [1, 2, 3]})
        self.assertEqual([1, 2, 3], extract(kwargs, 'sources', pop=True))
        self.assertEqual(kwargs, {})

        class TestHeldObj(mesonbuild.mesonlib.HoldableObject):
            pass
        class MockInterpreter:
            def __init__(self) -> None:
                self.subproject = ''
                self.environment = None
        heldObj = TestHeldObj()

        # Test unholding
        holder3 = ObjectHolder(heldObj, MockInterpreter())
        kwargs = {'sources': [1, 2, holder3]}
        self.assertEqual(kwargs, {'sources': [1, 2, holder3]})

        # flatten nested lists
        kwargs = {'sources': [1, [2, [3]]]}
        self.assertEqual([1, 2, 3], extract(kwargs, 'sources'))

    def _test_all_naming(self, cc, patterns, platform):
        shr = patterns[platform]['shared']
        stc = patterns[platform]['static']
        shrstc = shr + tuple(x for x in stc if x not in shr)
        stcshr = stc + tuple(x for x in shr if x not in stc)
        p = cc.get_library_naming(LibType.SHARED)
        self.assertEqual(p, shr)
        p = cc.get_library_naming(LibType.STATIC)
        self.assertEqual(p, stc)
        p = cc.get_library_naming(LibType.PREFER_STATIC)
        self.assertEqual(p, stcshr)
        p = cc.get_library_naming(LibType.PREFER_SHARED)
        self.assertEqual(p, shrstc)
        # Test find library by mocking up openbsd
        if platform != 'openbsd':
            return
        with tempfile.TemporaryDirectory() as tmpdir:
            for i in ['libfoo.so.6.0', 'libfoo.so.5.0', 'libfoo.so.54.0', 'libfoo.so.66a.0b', 'libfoo.so.70.0.so.1',
                      'libbar.so.7.10', 'libbar.so.7.9', 'libbar.so.7.9.3']:
                libpath = Path(tmpdir) / i
                src = libpath.with_suffix('.c')
                with src.open('w', encoding='utf-8') as f:
                    f.write('int meson_foobar (void) { return 0; }')
                subprocess.check_call(['gcc', str(src), '-o', str(libpath), '-shared'])

            found = cc._find_library_real('foo', [tmpdir], 'int main(void) { return 0; }', LibType.PREFER_SHARED, lib_prefix_warning=True, ignore_system_dirs=False)
            self.assertEqual(os.path.basename(found[0]), 'libfoo.so.54.0')
            found = cc._find_library_real('bar', [tmpdir], 'int main(void) { return 0; }', LibType.PREFER_SHARED, lib_prefix_warning=True, ignore_system_dirs=False)
            self.assertEqual(os.path.basename(found[0]), 'libbar.so.7.10')

    def test_find_library_patterns(self):
        '''
        Unit test for the library search patterns used by find_library()
        '''
        unix_static = ('lib{}.a', '{}.a')
        msvc_static = ('lib{}.a', 'lib{}.lib', '{}.a', '{}.lib')
        # This is the priority list of pattern matching for library searching
        patterns = {'openbsd': {'shared': ('lib{}.so', '{}.so', 'lib{}.so.[0-9]*.[0-9]*', '{}.so.[0-9]*.[0-9]*'),
                                'static': unix_static},
                    'linux': {'shared': ('lib{}.so', '{}.so'),
                              'static': unix_static},
                    'darwin': {'shared': ('lib{}.dylib', 'lib{}.so', '{}.dylib', '{}.so'),
                               'static': unix_static},
                    'cygwin': {'shared': ('cyg{}.dll', 'cyg{}.dll.a', 'lib{}.dll',
                                          'lib{}.dll.a', '{}.dll', '{}.dll.a'),
                               'static': ('cyg{}.a',) + unix_static},
                    'windows-msvc': {'shared': ('lib{}.lib', '{}.lib'),
                                     'static': msvc_static},
                    'windows-mingw': {'shared': ('lib{}.dll.a', 'lib{}.lib', 'lib{}.dll',
                                                 '{}.dll.a', '{}.lib', '{}.dll'),
                                      'static': msvc_static}}
        env = get_fake_env()
        cc = detect_c_compiler(env, MachineChoice.HOST)
        if is_osx():
            self._test_all_naming(cc, patterns, 'darwin')
        elif is_cygwin():
            self._test_all_naming(cc, patterns, 'cygwin')
        elif is_windows():
            if cc.get_argument_syntax() == 'msvc':
                self._test_all_naming(cc, patterns, 'windows-msvc')
            else:
                self._test_all_naming(cc, patterns, 'windows-mingw')
        elif is_openbsd():
            self._test_all_naming(cc, patterns, 'openbsd')
        else:
            self._test_all_naming(cc, patterns, 'linux')
            env.machines.host.system = 'openbsd'
            self._test_all_naming(cc, patterns, 'openbsd')
            env.machines.host.system = 'darwin'
            self._test_all_naming(cc, patterns, 'darwin')
            env.machines.host.system = 'cygwin'
            self._test_all_naming(cc, patterns, 'cygwin')
            env.machines.host.system = 'windows'
            self._test_all_naming(cc, patterns, 'windows-mingw')

        self._test_find_library_undefined(cc)

    def _test_find_library_undefined(self, cc):
        '''
        find_library checks if its argument both exists and can be
        linked against, but it must tolerate underlinked static
        libraries.

        https://github.com/mesonbuild/meson/issues/15601
        '''
        def create_static_lib_with_undefined(name):
            src = name.with_suffix('.c')
            out = name.with_suffix('.o')
            with src.open('w', encoding='utf-8') as f:
                f.write('extern int get_cookie();')
                f.write('int meson_foobar (void) { return get_cookie(); }')
            # use of x86_64 is hardcoded in run_tests.py:get_fake_env()
            if is_osx():
                subprocess.check_call(['clang', '-c', str(src), '-o', str(out), '-arch', 'x86_64'])
            else:
                subprocess.check_call(['gcc', '-c', str(src), '-o', str(out)])
            subprocess.check_call(['ar', 'csr', str(name), str(out)])

        def create_static_lib_empty(name):
            with name.open('w', encoding='utf-8') as f:
                f.write("garbage")

        # The test relies on some open-coded toolchain invocations for
        # library creation in create_static_lib_with_undefined.
        if is_windows() or is_cygwin():
            return

        with tempfile.TemporaryDirectory() as tmpdir:
            p1 = Path(tmpdir)
            create_static_lib_with_undefined(p1 / 'libfoo.a')

            code = 'int meson_foobar (void); int main(void) { return meson_foobar(); }'

            # Check that we always tolerate undefined references in a static
            # library regardless of the library type.
            for type in (LibType.STATIC, LibType.PREFER_STATIC, LibType.PREFER_SHARED):
                found = cc._find_library_real('foo', [tmpdir],
                                              code,
                                              type, lib_prefix_warning=True, ignore_system_dirs=False)
                self.assertEqual(os.path.basename(found[0]), 'libfoo.a')

            # Check that we reject broken static libraries unless we were
            # told to only find a static library.
            create_static_lib_empty(p1 / 'libbar.a')

            # We have a broken static library *and* we indicated we want a static
            # library, so we don't perform a link test.
            found = cc._find_library_real('bar', [tmpdir],
                                          code,
                                          LibType.STATIC, lib_prefix_warning=True, ignore_system_dirs=False)
            self.assertEqual(os.path.basename(found[0]), 'libbar.a')

            # We have a broken static library we're testing against but we only said
            # we'd prefer static, not that it must be static: the heuristic
            # says it likely isn't a special toolchain library, so we perform a
            # link test.
            found = cc._find_library_real('bar', [tmpdir],
                                          code,
                                          LibType.PREFER_STATIC, lib_prefix_warning=True, ignore_system_dirs=False)
            self.assertIsNone(found, 'Unexpectedly found a library with PREFER_STATIC, link test expected to reject it')

            # We have a broken static library we're testing against but we only said
            # we'd prefer shared, not that it must be shared: the heuristic
            # says it likely isn't a special toolchain library, so we perform a
            # link test.
            found = cc._find_library_real('bar', [tmpdir],
                                          code,
                                          LibType.PREFER_SHARED, lib_prefix_warning=True, ignore_system_dirs=False)
            self.assertIsNone(found, 'Unexpectedly found a library with PREFER_SHARED, link test expected to reject it')

            # We asked for a shared library and we only got a broken
            # static one. We only tolerate them being broken if people
            # explicitly ask for it w/ static: true, so we perform a link
            # test.
            found = cc._find_library_real('bar', [tmpdir],
                                          code,
                                          LibType.SHARED, lib_prefix_warning=True, ignore_system_dirs=False)
            self.assertIsNone(found, 'Unexpectedly found a library with SHARED')

    @skipIfNoPkgconfig
    def test_pkgconfig_parse_libs(self):
        '''
        Unit test for parsing of pkg-config output to search for libraries

        https://github.com/mesonbuild/meson/issues/3951
        '''
        def create_static_lib(name):
            src = name.with_suffix('.c')
            out = name.with_suffix('.o')
            with src.open('w', encoding='utf-8') as f:
                f.write('int meson_foobar (void) { return 0; }')
            # use of x86_64 is hardcoded in run_tests.py:get_fake_env()
            if is_osx():
                subprocess.check_call(['clang', '-c', str(src), '-o', str(out), '-arch', 'x86_64'])
            else:
                subprocess.check_call(['gcc', '-c', str(src), '-o', str(out)])
            subprocess.check_call(['ar', 'csr', str(name), str(out)])

        # The test relies on some open-coded toolchain invocations for
        # library creation in create_static_lib.
        if is_windows() or is_cygwin():
            return

        with tempfile.TemporaryDirectory() as tmpdir:
            env = get_fake_env()
            compiler = detect_c_compiler(env, MachineChoice.HOST)
            env.coredata.compilers.host = {'c': compiler}
            p1 = Path(tmpdir) / '1'
            p2 = Path(tmpdir) / '2'
            p1.mkdir()
            p2.mkdir()
            # libfoo.a is in one prefix
            create_static_lib(p1 / 'libfoo.a')
            # libbar.a is in both prefixes
            create_static_lib(p1 / 'libbar.a')
            create_static_lib(p2 / 'libbar.a')
            # Ensure that we never statically link to these
            create_static_lib(p1 / 'libpthread.a')
            create_static_lib(p1 / 'libm.a')
            create_static_lib(p1 / 'libc.a')
            create_static_lib(p1 / 'libdl.a')
            create_static_lib(p1 / 'librt.a')

            class FakeInstance(PkgConfigCLI):
                def _call_pkgbin(self, args, env=None):
                    if '--libs' not in args:
                        return 0, '', ''
                    if args[-1] == 'foo':
                        return 0, f'-L{p2.as_posix()} -lfoo -L{p1.as_posix()} -lbar', ''
                    if args[-1] == 'bar':
                        return 0, f'-L{p2.as_posix()} -lbar', ''
                    if args[-1] == 'internal':
                        return 0, f'-L{p1.as_posix()} -lpthread -lm -lc -lrt -ldl', ''

            with mock.patch.object(PkgConfigInterface, 'instance') as instance_method:
                instance_method.return_value = FakeInstance(env, MachineChoice.HOST, silent=True)
                kwargs = {'required': True, 'silent': True, 'native': MachineChoice.HOST}
                foo_dep = PkgConfigDependency('foo', env, kwargs)
                self.assertEqual(foo_dep.get_link_args(),
                                 [(p1 / 'libfoo.a').as_posix(), (p2 / 'libbar.a').as_posix()])
                bar_dep = PkgConfigDependency('bar', env, kwargs)
                self.assertEqual(bar_dep.get_link_args(), [(p2 / 'libbar.a').as_posix()])
                internal_dep = PkgConfigDependency('internal', env, kwargs)
                if compiler.get_argument_syntax() == 'msvc':
                    self.assertEqual(internal_dep.get_link_args(), [])
                else:
                    link_args = internal_dep.get_link_args()
                    for link_arg in link_args:
                        for lib in ('pthread', 'm', 'c', 'dl', 'rt'):
                            self.assertNotIn(f'lib{lib}.a', link_arg, msg=link_args)

    def test_program_version(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            script_path = Path(tmpdir) / 'script.py'
            script_path.write_text('import sys\nprint(sys.argv[1])\n', encoding='utf-8')
            script_path.chmod(0o755)

            inputs: list[tuple[str, str | None]] = [
                ('',  None),
                ('1',  None),
                ('1.2.4',  '1.2.4'),
                ('1 1.2.4',  '1.2.4'),
                ('foo version 1.2.4',  '1.2.4'),
                ('foo 1.2.4.',  '1.2.4'),
                ('foo 1.2.4',  '1.2.4'),
                ('foo 1.2.4 bar',  '1.2.4'),
                ('foo 10.0.0',  '10.0.0'),
                ('50 5.4.0',  '5.4.0'),
                ('This is perl 5, version 40, subversion 0 (v5.40.0)',  '5.40.0'),
                ('git version 2.48.0.rc1',  '2.48.0'),
            ]

            for output, expected in inputs:
                prog = ExternalProgram('script', command=python_command + [str(script_path), output], silent=True)

                with self.subTest(output=output, expected=expected):
                    if expected is None:
                        with self.assertRaisesRegex(MesonException, 'Could not find a version number'):
                            prog.get_version()
                    else:
                        self.assertEqual(prog.get_version(), expected)

    def test_version_compare(self):
        comparefunc = mesonbuild.mesonlib.version_compare_many
        for (a, b, result) in [
                ('0.99.beta19', '>= 0.99.beta14', True),
        ]:
            self.assertEqual(comparefunc(a, b)[0], result)

        for (a, b, op) in [
                # examples from https://fedoraproject.org/wiki/Archive:Tools/RPM/VersionComparison
                ("1.0010", "1.9", operator.gt),
                ("1.05", "1.5", operator.eq),
                ("1.0", "1", operator.gt),
                ("2.50", "2.5", operator.gt),
                ("fc4", "fc.4", operator.eq),
                ("FC5", "fc4", operator.lt),
                ("2a", "2.0", operator.lt),
                ("1.0", "1.fc4", operator.gt),
                ("3.0.0_fc", "3.0.0.fc", operator.eq),
                # from RPM tests
                ("1.0", "1.0", operator.eq),
                ("1.0", "2.0", operator.lt),
                ("2.0", "1.0", operator.gt),
                ("2.0.1", "2.0.1", operator.eq),
                ("2.0", "2.0.1", operator.lt),
                ("2.0.1", "2.0", operator.gt),
                ("2.0.1a", "2.0.1a", operator.eq),
                ("2.0.1a", "2.0.1", operator.gt),
                ("2.0.1", "2.0.1a", operator.lt),
                ("5.5p1", "5.5p1", operator.eq),
                ("5.5p1", "5.5p2", operator.lt),
                ("5.5p2", "5.5p1", operator.gt),
                ("5.5p10", "5.5p10", operator.eq),
                ("5.5p1", "5.5p10", operator.lt),
                ("5.5p10", "5.5p1", operator.gt),
                ("10xyz", "10.1xyz", operator.lt),
                ("10.1xyz", "10xyz", operator.gt),
                ("xyz10", "xyz10", operator.eq),
                ("xyz10", "xyz10.1", operator.lt),
                ("xyz10.1", "xyz10", operator.gt),
                ("xyz.4", "xyz.4", operator.eq),
                ("xyz.4", "8", operator.lt),
                ("8", "xyz.4", operator.gt),
                ("xyz.4", "2", operator.lt),
                ("2", "xyz.4", operator.gt),
                ("5.5p2", "5.6p1", operator.lt),
                ("5.6p1", "5.5p2", operator.gt),
                ("5.6p1", "6.5p1", operator.lt),
                ("6.5p1", "5.6p1", operator.gt),
                ("6.0.rc1", "6.0", operator.gt),
                ("6.0", "6.0.rc1", operator.lt),
                ("10b2", "10a1", operator.gt),
                ("10a2", "10b2", operator.lt),
                ("1.0aa", "1.0aa", operator.eq),
                ("1.0a", "1.0aa", operator.lt),
                ("1.0aa", "1.0a", operator.gt),
                ("10.0001", "10.0001", operator.eq),
                ("10.0001", "10.1", operator.eq),
                ("10.1", "10.0001", operator.eq),
                ("10.0001", "10.0039", operator.lt),
                ("10.0039", "10.0001", operator.gt),
                ("4.999.9", "5.0", operator.lt),
                ("5.0", "4.999.9", operator.gt),
                ("20101121", "20101121", operator.eq),
                ("20101121", "20101122", operator.lt),
                ("20101122", "20101121", operator.gt),
                ("2_0", "2_0", operator.eq),
                ("2.0", "2_0", operator.eq),
                ("2_0", "2.0", operator.eq),
                ("a", "a", operator.eq),
                ("a+", "a+", operator.eq),
                ("a+", "a_", operator.eq),
                ("a_", "a+", operator.eq),
                ("+a", "+a", operator.eq),
                ("+a", "_a", operator.eq),
                ("_a", "+a", operator.eq),
                ("+_", "+_", operator.eq),
                ("_+", "+_", operator.eq),
                ("_+", "_+", operator.eq),
                ("+", "_", operator.eq),
                ("_", "+", operator.eq),
                # other tests
                ('0.99.beta19', '0.99.beta14', operator.gt),
                ("1.0.0", "2.0.0", operator.lt),
                (".0.0", "2.0.0", operator.lt),
                ("alpha", "beta", operator.lt),
                ("1.0", "1.0.0", operator.lt),
                ("2.456", "2.1000", operator.lt),
                ("2.1000", "3.111", operator.lt),
                ("2.001", "2.1", operator.eq),
                ("2.34", "2.34", operator.eq),
                ("6.1.2", "6.3.8", operator.lt),
                ("1.7.3.0", "2.0.0", operator.lt),
                ("2.24.51", "2.25", operator.lt),
                ("2.1.5+20120813+gitdcbe778", "2.1.5", operator.gt),
                ("3.4.1", "3.4b1", operator.gt),
                ("041206", "200090325", operator.lt),
                ("0.6.2+git20130413", "0.6.2", operator.gt),
                ("2.6.0+bzr6602", "2.6.0", operator.gt),
                ("2.6.0", "2.6b2", operator.gt),
                ("2.6.0+bzr6602", "2.6b2x", operator.gt),
                ("0.6.7+20150214+git3a710f9", "0.6.7", operator.gt),
                ("15.8b", "15.8.0.1", operator.lt),
                ("1.2rc1", "1.2.0", operator.lt),
        ]:
            ver_a = Version(a)
            ver_b = Version(b)
            if op is operator.eq:
                for o, name in [(op, 'eq'), (operator.ge, 'ge'), (operator.le, 'le')]:
                    self.assertTrue(o(ver_a, ver_b), f'{ver_a} {name} {ver_b}')
            if op is operator.lt:
                for o, name in [(op, 'lt'), (operator.le, 'le'), (operator.ne, 'ne')]:
                    self.assertTrue(o(ver_a, ver_b), f'{ver_a} {name} {ver_b}')
                for o, name in [(operator.gt, 'gt'), (operator.ge, 'ge'), (operator.eq, 'eq')]:
                    self.assertFalse(o(ver_a, ver_b), f'{ver_a} {name} {ver_b}')
            if op is operator.gt:
                for o, name in [(op, 'gt'), (operator.ge, 'ge'), (operator.ne, 'ne')]:
                    self.assertTrue(o(ver_a, ver_b), f'{ver_a} {name} {ver_b}')
                for o, name in [(operator.lt, 'lt'), (operator.le, 'le'), (operator.eq, 'eq')]:
                    self.assertFalse(o(ver_a, ver_b), f'{ver_a} {name} {ver_b}')

    def test_split_args(self):
        split_args = mesonbuild.mesonlib.split_args
        join_args = mesonbuild.mesonlib.join_args
        if is_windows():
            test_data = [
                # examples from https://docs.microsoft.com/en-us/cpp/c-language/parsing-c-command-line-arguments
                (r'"a b c" d e', ['a b c', 'd', 'e'], True),
                (r'"ab\"c" "\\" d', ['ab"c', '\\', 'd'], False),
                (r'a\\\b d"e f"g h', [r'a\\\b', 'de fg', 'h'], False),
                (r'a\\\"b c d', [r'a\"b', 'c', 'd'], False),
                (r'a\\\\"b c" d e', [r'a\\b c', 'd', 'e'], False),
                # other basics
                (r'""', [''], True),
                (r'a b c d "" e', ['a', 'b', 'c', 'd', '', 'e'], True),
                (r"'a b c' d e", ["'a", 'b', "c'", 'd', 'e'], True),
                (r"'a&b&c' d e", ["'a&b&c'", 'd', 'e'], True),
                (r"a & b & c d e", ['a', '&', 'b', '&', 'c', 'd', 'e'], True),
                (r"'a & b & c d e'", ["'a", '&', 'b', '&', 'c', 'd', "e'"], True),
                ('a  b\nc\rd \n\re', ['a', 'b', 'c', 'd', 'e'], False),
                # more illustrative tests
                (r'cl test.cpp /O1 /Fe:test.exe', ['cl', 'test.cpp', '/O1', '/Fe:test.exe'], True),
                (r'cl "test.cpp /O1 /Fe:test.exe"', ['cl', 'test.cpp /O1 /Fe:test.exe'], True),
                (r'cl /DNAME=\"Bob\" test.cpp', ['cl', '/DNAME="Bob"', 'test.cpp'], False),
                (r'cl "/DNAME=\"Bob\"" test.cpp', ['cl', '/DNAME="Bob"', 'test.cpp'], True),
                (r'cl /DNAME=\"Bob, Alice\" test.cpp', ['cl', '/DNAME="Bob,', 'Alice"', 'test.cpp'], False),
                (r'cl "/DNAME=\"Bob, Alice\"" test.cpp', ['cl', '/DNAME="Bob, Alice"', 'test.cpp'], True),
                (r'cl C:\path\with\backslashes.cpp', ['cl', r'C:\path\with\backslashes.cpp'], True),
                (r'cl C:\\path\\with\\double\\backslashes.cpp', ['cl', r'C:\\path\\with\\double\\backslashes.cpp'], True),
                (r'cl "C:\\path\\with\\double\\backslashes.cpp"', ['cl', r'C:\\path\\with\\double\\backslashes.cpp'], False),
                (r'cl C:\path with spaces\test.cpp', ['cl', r'C:\path', 'with', r'spaces\test.cpp'], False),
                (r'cl "C:\path with spaces\test.cpp"', ['cl', r'C:\path with spaces\test.cpp'], True),
                (r'cl /DPATH="C:\path\with\backslashes test.cpp', ['cl', r'/DPATH=C:\path\with\backslashes test.cpp'], False),
                (r'cl /DPATH=\"C:\\ends\\with\\backslashes\\\" test.cpp', ['cl', r'/DPATH="C:\\ends\\with\\backslashes\"', 'test.cpp'], False),
                (r'cl /DPATH="C:\\ends\\with\\backslashes\\" test.cpp', ['cl', '/DPATH=C:\\\\ends\\\\with\\\\backslashes\\', 'test.cpp'], False),
                (r'cl "/DNAME=\"C:\\ends\\with\\backslashes\\\"" test.cpp', ['cl', r'/DNAME="C:\\ends\\with\\backslashes\"', 'test.cpp'], True),
                (r'cl "/DNAME=\"C:\\ends\\with\\backslashes\\\\"" test.cpp', ['cl', r'/DNAME="C:\\ends\\with\\backslashes\\ test.cpp'], False),
                (r'cl "/DNAME=\"C:\\ends\\with\\backslashes\\\\\"" test.cpp', ['cl', r'/DNAME="C:\\ends\\with\\backslashes\\"', 'test.cpp'], True),
            ]
        else:
            test_data = [
                (r"'a b c' d e", ['a b c', 'd', 'e'], True),
                (r"a/b/c d e", ['a/b/c', 'd', 'e'], True),
                (r"a\b\c d e", [r'abc', 'd', 'e'], False),
                (r"a\\b\\c d e", [r'a\b\c', 'd', 'e'], False),
                (r'"a b c" d e', ['a b c', 'd', 'e'], False),
                (r'"a\\b\\c\\" d e', ['a\\b\\c\\', 'd', 'e'], False),
                (r"'a\b\c\' d e", ['a\\b\\c\\', 'd', 'e'], True),
                (r"'a&b&c' d e", ['a&b&c', 'd', 'e'], True),
                (r"a & b & c d e", ['a', '&', 'b', '&', 'c', 'd', 'e'], False),
                (r"'a & b & c d e'", ['a & b & c d e'], True),
                (r"abd'e f'g h", [r'abde fg', 'h'], False),
                ('a  b\nc\rd \n\re', ['a', 'b', 'c', 'd', 'e'], False),

                ('g++ -DNAME="Bob" test.cpp', ['g++', '-DNAME=Bob', 'test.cpp'], False),
                ("g++ '-DNAME=\"Bob\"' test.cpp", ['g++', '-DNAME="Bob"', 'test.cpp'], True),
                ('g++ -DNAME="Bob, Alice" test.cpp', ['g++', '-DNAME=Bob, Alice', 'test.cpp'], False),
                ("g++ '-DNAME=\"Bob, Alice\"' test.cpp", ['g++', '-DNAME="Bob, Alice"', 'test.cpp'], True),
            ]

        for (cmd, expected, roundtrip) in test_data:
            self.assertEqual(split_args(cmd), expected)
            if roundtrip:
                self.assertEqual(join_args(expected), cmd)

    def test_quote_arg(self):
        split_args = mesonbuild.mesonlib.split_args
        quote_arg = mesonbuild.mesonlib.quote_arg
        if is_windows():
            test_data = [
                ('', '""'),
                ('arg1', 'arg1'),
                ('/option1', '/option1'),
                ('/Ovalue', '/Ovalue'),
                ('/OBob&Alice', '/OBob&Alice'),
                ('/Ovalue with spaces', r'"/Ovalue with spaces"'),
                (r'/O"value with spaces"', r'"/O\"value with spaces\""'),
                (r'/OC:\path with spaces\test.exe', r'"/OC:\path with spaces\test.exe"'),
                ('/LIBPATH:C:\\path with spaces\\ends\\with\\backslashes\\', r'"/LIBPATH:C:\path with spaces\ends\with\backslashes\\"'),
                ('/LIBPATH:"C:\\path with spaces\\ends\\with\\backslashes\\\\"', r'"/LIBPATH:\"C:\path with spaces\ends\with\backslashes\\\\\""'),
                (r'/DMSG="Alice said: \"Let\'s go\""', r'"/DMSG=\"Alice said: \\\"Let\'s go\\\"\""'),
            ]
        else:
            test_data = [
                ('arg1', 'arg1'),
                ('--option1', '--option1'),
                ('-O=value', '-O=value'),
                ('-O=Bob&Alice', "'-O=Bob&Alice'"),
                ('-O=value with spaces', "'-O=value with spaces'"),
                ('-O="value with spaces"', '\'-O=\"value with spaces\"\''),
                ('-O=/path with spaces/test', '\'-O=/path with spaces/test\''),
                ('-DMSG="Alice said: \\"Let\'s go\\""', "'-DMSG=\"Alice said: \\\"Let'\"'\"'s go\\\"\"'"),
            ]

        for (arg, expected) in test_data:
            self.assertEqual(quote_arg(arg), expected)
            self.assertEqual(split_args(expected)[0], arg)

    def test_depfile(self):
        for (f, target, expdeps) in [
                # empty, unknown target
                ([''], 'unknown', set()),
                # simple target & deps
                (['meson/foo.o  : foo.c   foo.h'], 'meson/foo.o', set({'foo.c', 'foo.h'})),
                (['meson/foo.o: foo.c foo.h'], 'foo.c', set()),
                # get all deps
                (['meson/foo.o: foo.c foo.h',
                  'foo.c: gen.py'], 'meson/foo.o', set({'foo.c', 'foo.h', 'gen.py'})),
                (['meson/foo.o: foo.c foo.h',
                  'foo.c: gen.py'], 'foo.c', set({'gen.py'})),
                # linue continuation, multiple targets
                (['foo.o \\', 'foo.h: bar'], 'foo.h', set({'bar'})),
                (['foo.o \\', 'foo.h: bar'], 'foo.o', set({'bar'})),
                # \\ handling
                (['foo: Program\\ F\\iles\\\\X'], 'foo',
                 set({'Program Files/X' if os.path.sep == '\\' else r'Program Files\X'})),
                # $ handling
                (['f$o.o: c/b'], 'f$o.o', set({'c/b'})),
                (['f$$o.o: c/b'], 'f$o.o', set({'c/b'})),
                # cycles
                (['a: b', 'b: a'], 'a', set({'a', 'b'})),
                (['a: b', 'b: a'], 'b', set({'a', 'b'})),
        ]:
            d = mesonbuild.depfile.DepFile(f)
            deps = d.get_all_dependencies(target)
            self.assertEqual(sorted(deps), sorted(expdeps))

    def test_depfile_join_paths(self):
        for (f, target, expdeps) in [
                # relative paths
                (['meson/foo.o  : foo.c'], 'meson/foo.o', set({'/path/to/src/foo.c'})),
                # absolute paths
                (['meson/foo.o  : /usr/include/foo.h'], 'meson/foo.o', set({'/usr/include/foo.h'})),
        ]:
            d = mesonbuild.depfile.DepFile(f, '/path/to/src')
            deps = d.get_all_dependencies(target)
            self.assertEqual(sorted(deps), sorted(expdeps))

    def test_log_once(self):
        f = io.StringIO()
        with mock.patch('mesonbuild.mlog._logger.log_file', f), \
                mock.patch('mesonbuild.mlog._logger.logged_once', set()):
            mesonbuild.mlog.log('foo', once=True)
            mesonbuild.mlog.log('foo', once=True)
            actual = f.getvalue().strip()
            self.assertEqual(actual, 'foo', actual)

    def test_log_once_ansi(self):
        f = io.StringIO()
        with mock.patch('mesonbuild.mlog._logger.log_file', f), \
                mock.patch('mesonbuild.mlog._logger.logged_once', set()):
            mesonbuild.mlog.log(mesonbuild.mlog.bold('foo'), once=True)
            mesonbuild.mlog.log(mesonbuild.mlog.bold('foo'), once=True)
            actual = f.getvalue().strip()
            self.assertEqual(actual.count('foo'), 1, actual)

            mesonbuild.mlog.log('foo', once=True)
            actual = f.getvalue().strip()
            self.assertEqual(actual.count('foo'), 1, actual)

            f.truncate()

            mesonbuild.mlog.warning('bar', once=True)
            mesonbuild.mlog.warning('bar', once=True)
            actual = f.getvalue().strip()
            self.assertEqual(actual.count('bar'), 1, actual)

    def test_sort_libpaths(self):
        sort_libpaths = mesonbuild.dependencies.base.sort_libpaths
        self.assertEqual(sort_libpaths(
            ['/home/mesonuser/.local/lib', '/usr/local/lib', '/usr/lib'],
            ['/home/mesonuser/.local/lib/pkgconfig', '/usr/local/lib/pkgconfig']),
            ['/home/mesonuser/.local/lib', '/usr/local/lib', '/usr/lib'])
        self.assertEqual(sort_libpaths(
            ['/usr/local/lib', '/home/mesonuser/.local/lib', '/usr/lib'],
            ['/home/mesonuser/.local/lib/pkgconfig', '/usr/local/lib/pkgconfig']),
            ['/home/mesonuser/.local/lib', '/usr/local/lib', '/usr/lib'])
        self.assertEqual(sort_libpaths(
            ['/usr/lib', '/usr/local/lib', '/home/mesonuser/.local/lib'],
            ['/home/mesonuser/.local/lib/pkgconfig', '/usr/local/lib/pkgconfig']),
            ['/home/mesonuser/.local/lib', '/usr/local/lib', '/usr/lib'])
        self.assertEqual(sort_libpaths(
            ['/usr/lib', '/usr/local/lib', '/home/mesonuser/.local/lib'],
            ['/home/mesonuser/.local/lib/pkgconfig', '/usr/local/libdata/pkgconfig']),
            ['/home/mesonuser/.local/lib', '/usr/local/lib', '/usr/lib'])

    def test_dependency_factory_order(self):
        b = mesonbuild.dependencies.base
        F = mesonbuild.dependencies.factory
        with tempfile.TemporaryDirectory() as tmpdir:
            with chdir(tmpdir):
                env = get_fake_env()
                env.scratch_dir = tmpdir

                f = F.DependencyFactory(
                    'test_dep',
                    methods=[b.DependencyMethods.PKGCONFIG, b.DependencyMethods.CMAKE]
                )
                actual = [m() for m in f(env, {'required': False, 'native': MachineChoice.HOST})]
                self.assertListEqual([m.type_name for m in actual], ['pkgconfig', 'cmake'])

                f = F.DependencyFactory(
                    'test_dep',
                    methods=[b.DependencyMethods.CMAKE, b.DependencyMethods.PKGCONFIG]
                )
                actual = [m() for m in f(env, {'required': False, 'native': MachineChoice.HOST})]
                self.assertListEqual([m.type_name for m in actual], ['cmake', 'pkgconfig'])

    def test_validate_json(self) -> None:
        """Validate the json schema for the test cases."""
        try:
            from fastjsonschema import compile, JsonSchemaValueException as JsonSchemaFailure
            fast = True
        except ImportError:
            try:
                from jsonschema import validate, ValidationError as JsonSchemaFailure
                fast = False
            except:
                if IS_CI:
                    raise
                raise unittest.SkipTest('neither Python fastjsonschema nor jsonschema module not found.')

        with open('data/test.schema.json', 'r', encoding='utf-8') as f:
            data = json.loads(f.read())

        if fast:
            schema_validator = compile(data)
        else:
            schema_validator = lambda x: validate(x, schema=data)

        errors: T.List[T.Tuple[Path, Exception]] = []
        for p in Path('test cases').glob('**/test.json'):
            try:
                schema_validator(json.loads(p.read_text(encoding='utf-8')))
            except JsonSchemaFailure as e:
                errors.append((p.resolve(), e))

        for f, e in errors:
            print(f'Failed to validate: "{f}"')
            print(str(e))

        self.assertFalse(errors)

    def test_typed_pos_args_types(self) -> None:
        @TypedArgs('foo', pos_types=[STR_PARG, INT_PARG, BOOL_PARG])
        def _(obj, node, args: T.Tuple[str, int, bool], kwargs) -> None:
            self.assertIsInstance(args, tuple)
            self.assertIsInstance(args[0], str)
            self.assertIsInstance(args[1], int)
            self.assertIsInstance(args[2], bool)

        _(None, mock.Mock(), ['string', 1, False], {})

    def test_typed_pos_args_types_invalid(self) -> None:
        @TypedArgs('foo', pos_types=[STR_PARG, INT_PARG, BOOL_PARG])
        def _(obj, node, args: T.Tuple[str, int, bool], kwargs) -> None:
            self.fail('Should not be reachable')

        with self.assertRaises(InvalidArguments) as cm:
            _(None, mock.Mock(), ['string', 1.0, False], {})
        self.assertEqual(str(cm.exception), '"foo" positional argument "2" was of type "float" but should have been "int"')

    def test_typed_pos_args_types_wrong_number(self) -> None:
        @TypedArgs('foo', pos_types=[STR_PARG, INT_PARG, BOOL_PARG])
        def _(obj, node, args: T.Tuple[str, int, bool], kwargs) -> None:
            self.fail('Should not be reachable')

        with self.assertRaises(InvalidArguments) as cm:
            _(None, mock.Mock(), ['string', 1], {})
        self.assertEqual(str(cm.exception), '"foo" takes exactly 3 arguments, but got 2.')

        with self.assertRaises(InvalidArguments) as cm:
            _(None, mock.Mock(), ['string', 1, True, True], {})
        self.assertEqual(str(cm.exception), '"foo" takes exactly 3 arguments, but got 4.')

    def test_typed_pos_args_varargs(self) -> None:
        @TypedArgs(
            'foo',
            pos_types=[STR_PARG],
            var_types=STR_VARG,
        )
        def _(obj, node, args: T.Tuple[str, T.List[str]], kwargs) -> None:
            self.assertIsInstance(args, tuple)
            self.assertIsInstance(args[0], str)
            self.assertIsInstance(args[1], list)
            self.assertIsInstance(args[1][0], str)
            self.assertIsInstance(args[1][1], str)

        _(None, mock.Mock(), ['string', 'var', 'args'], {})

    def test_typed_pos_args_varargs_not_given(self) -> None:
        @TypedArgs(
            'foo',
            pos_types=[STR_PARG],
            var_types=STR_VARG,
        )
        def _(obj, node, args: T.Tuple[str, T.List[str]], kwargs) -> None:
            self.assertIsInstance(args, tuple)
            self.assertIsInstance(args[0], str)
            self.assertIsInstance(args[1], list)
            self.assertEqual(args[1], [])

        _(None, mock.Mock(), ['string'], {})

    def test_typed_pos_args_varargs_invalid(self) -> None:
        @TypedArgs(
            'foo',
            pos_types=[STR_PARG],
            var_types=STR_VARG,
        )
        def _(obj, node, args: T.Tuple[str, T.List[str]], kwargs) -> None:
            self.fail('Should not be reachable')

        with self.assertRaises(InvalidArguments) as cm:
            _(None, mock.Mock(), ['string', 'var', 'args', 0], {})
        self.assertEqual(str(cm.exception), '"foo" positional argument "4" was of type "int" but should have been "str"')

    def test_typed_pos_args_varargs_invalid_multiple_types(self) -> None:
        @TypedArgs(
            'foo',
            pos_types=[STR_PARG],
            var_types=VarArgInfo((str, list)),
        )
        def _(obj, node, args: T.Tuple[str, T.List[str]], kwargs) -> None:
            self.fail('Should not be reachable')

        with self.assertRaises(InvalidArguments) as cm:
            _(None, mock.Mock(), ['string', 'var', 'args', 0], {})
        self.assertEqual(str(cm.exception), '"foo" positional argument "4" was of type "int" but should have been one of: "str", "list"')

    def test_typed_pos_args_max_varargs(self) -> None:
        @TypedArgs(
            'foo',
            pos_types=[STR_PARG],
            var_types=STR_VARG.evolve(max_args=5),
        )
        def _(obj, node, args: T.Tuple[str, T.List[str]], kwargs) -> None:
            self.assertIsInstance(args, tuple)
            self.assertIsInstance(args[0], str)
            self.assertIsInstance(args[1], list)
            self.assertIsInstance(args[1][0], str)
            self.assertIsInstance(args[1][1], str)

        _(None, mock.Mock(), ['string', 'var', 'args'], {})

    def test_typed_pos_args_max_varargs_exceeded(self) -> None:
        @TypedArgs(
            'foo',
            pos_types=[STR_PARG],
            var_types=STR_VARG.evolve(max_args=1),
        )
        def _(obj, node, args: T.Tuple[str, T.Tuple[str, ...]], kwargs) -> None:
            self.fail('Should not be reachable')

        with self.assertRaises(InvalidArguments) as cm:
            _(None, mock.Mock(), ['string', 'var', 'args'], {})
        self.assertEqual(str(cm.exception), '"foo" takes between 1 and 2 arguments, but got 3.')

    def test_typed_pos_args_min_varargs(self) -> None:
        @TypedArgs(
            'foo',
            var_types=STR_VARG.evolve(max_args=2, min_args=1),
        )
        def _(obj, node, args: T.Tuple[str, T.List[str]], kwargs) -> None:
            self.assertIsInstance(args, tuple)
            self.assertIsInstance(args[0], list)
            self.assertIsInstance(args[0][0], str)
            self.assertIsInstance(args[0][1], str)

        _(None, mock.Mock(), ['string', 'var'], {})

    def test_typed_pos_args_min_varargs_not_met(self) -> None:
        @TypedArgs(
            'foo',
            pos_types=[STR_PARG],
            var_types=STR_VARG.evolve(min_args=1),
        )
        def _(obj, node, args: T.Tuple[str, T.List[str]], kwargs) -> None:
            self.fail('Should not be reachable')

        with self.assertRaises(InvalidArguments) as cm:
            _(None, mock.Mock(), ['string'], {})
        self.assertEqual(str(cm.exception), '"foo" takes at least 2 arguments, but got 1.')

    def test_typed_pos_args_min_and_max_varargs_exceeded(self) -> None:
        @TypedArgs(
            'foo',
            pos_types=[STR_PARG],
            var_types=STR_VARG.evolve(min_args=1, max_args=2),
        )
        def _(obj, node, args: T.Tuple[str, T.Tuple[str, ...]], kwargs) -> None:
            self.fail('Should not be reachable')

        with self.assertRaises(InvalidArguments) as cm:
            _(None, mock.Mock(), ['string', 'var', 'args', 'bar'], {})
        self.assertEqual(str(cm.exception), '"foo" takes between 2 and 3 arguments, but got 4.')

    def test_typed_pos_args_min_and_max_varargs_not_met(self) -> None:
        @TypedArgs(
            'foo',
            pos_types=[STR_PARG],
            var_types=STR_VARG.evolve(min_args=1, max_args=2),
        )
        def _(obj, node, args: T.Tuple[str, T.Tuple[str, ...]], kwargs) -> None:
            self.fail('Should not be reachable')

        with self.assertRaises(InvalidArguments) as cm:
            _(None, mock.Mock(), ['string'], {})
        self.assertEqual(str(cm.exception), '"foo" takes between 2 and 3 arguments, but got 1.')

    def test_typed_pos_args_variadic_and_optional(self) -> None:
        @TypedArgs(
            'foo',
            pos_types=[STR_PARG],
            opt_types=[STR_OARG],
            var_types=STR_VARG.evolve(min_args=0),
        )
        def _(obj, node, args: T.Tuple[str, T.List[str]], kwargs) -> None:
            self.fail('Should not be reachable')

        with self.assertRaises(AssertionError) as cm:
            _(None, mock.Mock(), ['string'], {})
        self.assertEqual(
            str(cm.exception),
            'Cannot use optional arguments and variadic arguments together due to ambiguity')

    def test_typed_pos_args_min_optargs_not_met(self) -> None:
        @TypedArgs(
            'foo',
            pos_types=[STR_PARG, STR_PARG],
            opt_types=[STR_OARG],
        )
        def _(obj, node, args: T.Tuple[str, T.Optional[str]], kwargs) -> None:
            self.fail('Should not be reachable')

        with self.assertRaises(InvalidArguments) as cm:
            _(None, mock.Mock(), ['string'], {})
        self.assertEqual(str(cm.exception), '"foo" takes at least 2 arguments, but got 1.')

    def test_typed_pos_args_min_optargs_max_exceeded(self) -> None:
        @TypedArgs(
            'foo',
            pos_types=[STR_PARG],
            opt_types=[STR_OARG],
        )
        def _(obj, node, args: T.Tuple[str, T.Optional[str]], kwargs) -> None:
            self.fail('Should not be reachable')

        with self.assertRaises(InvalidArguments) as cm:
            _(None, mock.Mock(), ['string', '1', '2'], {})
        self.assertEqual(str(cm.exception), '"foo" takes at most 2 arguments, but got 3.')

    def test_typed_pos_args_optargs_not_given(self) -> None:
        @TypedArgs(
            'foo',
            pos_types=[STR_PARG],
            opt_types=[STR_OARG],
        )
        def _(obj, node, args: T.Tuple[str, T.Optional[str]], kwargs) -> None:
            self.assertEqual(len(args), 2)
            self.assertIsInstance(args[0], str)
            self.assertEqual(args[0], 'string')
            self.assertIsNone(args[1])

        _(None, mock.Mock(), ['string'], {})

    def test_typed_pos_args_optargs_some_given(self) -> None:
        @TypedArgs(
            'foo',
            pos_types=[STR_PARG],
            opt_types=[STR_OARG, INT_OARG],
        )
        def _(obj, node, args: T.Tuple[str, T.Optional[str], T.Optional[int]], kwargs) -> None:
            self.assertEqual(len(args), 3)
            self.assertIsInstance(args[0], str)
            self.assertEqual(args[0], 'string')
            self.assertIsInstance(args[1], str)
            self.assertEqual(args[1], '1')
            self.assertIsNone(args[2])

        _(None, mock.Mock(), ['string', '1'], {})

    def test_typed_pos_args_optargs_all_given(self) -> None:
        @TypedArgs(
            'foo',
            pos_types=[STR_PARG],
            opt_types=[STR_OARG],
        )
        def _(obj, node, args: T.Tuple[str, T.Optional[str]], kwargs) -> None:
            self.assertEqual(len(args), 2)
            self.assertIsInstance(args[0], str)
            self.assertEqual(args[0], 'string')
            self.assertIsInstance(args[1], str)

        _(None, mock.Mock(), ['string', '1'], {})

    def test_typed_pos_args_since(self) -> None:
        @TypedArgs(
            'testfunc',
            pos_types=[
                STR_PARG.evolve(
                    since='1.0',
                    since_message='It\'s awesome, use it',
                    deprecated='2.0',
                    deprecated_message='It\'s terrible, don\'t use it'),
            ],
        )
        def _(obj, node, args: tuple[str], kwargs: dict) -> None:
            self.assertIsInstance(args[0], str)
            self.assertEqual(args[0], 'foo')

        with self.subTest('use before available'), \
                mock.patch('sys.stdout', io.StringIO()) as out, \
                mock.patch('mesonbuild.mesonlib.project_meson_versions', {'': version_check_to_range(['>=0.1'])}):
            # With Meson 0.1 it should trigger the "introduced" warning but not the "deprecated" warning
            _(None, mock.Mock(subproject=''), ['foo'], {})
            self.assertRegex(out.getvalue(), r'WARNING:.*introduced.*positional argument "\d" in testfunc. It\'s awesome, use it')
            self.assertNotRegex(out.getvalue(), r'WARNING:.*deprecated.*argument "\d" in testfunc. It\'s terrible, don\'t use it')

        with self.subTest('no warnings should be triggered'), \
                mock.patch('sys.stdout', io.StringIO()) as out, \
                mock.patch('mesonbuild.mesonlib.project_meson_versions', {'': version_check_to_range(['>=1.5'])}):
            # With Meson 1.5 it shouldn't trigger any warning
            _(None, mock.Mock(subproject=''), ['foo'], {})
            self.assertNotRegex(out.getvalue(), r'WARNING:.*')

        with self.subTest('use after deprecated'), \
                mock.patch('sys.stdout', io.StringIO()) as out, \
                mock.patch('mesonbuild.mesonlib.project_meson_versions', {'': version_check_to_range(['>=2.0'])}):
            # With Meson 2.0 it should trigger the "deprecated" warning but not the "introduced" warning
            _(None, mock.Mock(subproject=''), ['foo'], {})
            self.assertRegex(out.getvalue(), r'WARNING:.*deprecated.*positional argument "\d" in testfunc. It\'s terrible, don\'t use it')
            self.assertNotRegex(out.getvalue(), r'WARNING:.*introduced.*positional argument "\d" in testfunc. It\'s awesome, use it')

    def test_typed_pos_args_optional_since(self) -> None:
        @TypedArgs(
            'testfunc',
            opt_types=[
                STR_OARG.evolve(
                    default='foo',
                    optional_since='1.0',
                    optional_since_message='Woo!',
                )
            ],
        )
        def _(obj, node, args: tuple[str], kwargs: dict) -> None:
            self.assertIsInstance(args[0], str)
            self.assertEqual(args[0], 'foo')

        with self.subTest('use before available'), \
                mock.patch('sys.stdout', io.StringIO()) as out, \
                mock.patch('mesonbuild.mesonlib.project_meson_versions', {'': version_check_to_range(['>=0.1'])}):
            # With Meson 0.1 it should trigger the "introduced" warning but not the "deprecated" warning
            _(None, mock.Mock(subproject=''), [], {})
            self.assertIn('WARNING: Project targets \'>= 0.1\' but uses feature introduced in \'1.0\': positional argument "0" in testfunc as optional. Woo!',
                          out.getvalue())

        with self.subTest('no warnings should be triggered'), \
                mock.patch('sys.stdout', io.StringIO()) as out, \
                mock.patch('mesonbuild.mesonlib.project_meson_versions', {'': version_check_to_range(['>=1.5'])}):
            # With Meson 1.5 it shouldn't trigger any warning
            _(None, mock.Mock(subproject=''), [], {})
            self.assertNotRegex(out.getvalue(), r'WARNING:.*')

        with self.subTest('use after deprecated'), \
                mock.patch('sys.stdout', io.StringIO()) as out, \
                mock.patch('mesonbuild.mesonlib.project_meson_versions', {'': version_check_to_range(['>=2.0'])}):
            # With Meson 2.0 it should trigger the "deprecated" warning but not the "introduced" warning
            _(None, mock.Mock(subproject=''), [], {})
            self.assertNotIn('WARNING: Project targets \'>= 0.1\' but uses feature introduced in \'1.0\': positional argument "0" in testfunc as optional. Woo!',
                             out.getvalue())

    def test_typed_pos_args_container(self) -> None:
        @TypedArgs(
            'testfunc',
            pos_types=[PosArgInfo(ContainerTypeInfo(list, str))],
        )
        def _(obj, node, args: T.Tuple[list[str]], kwargs: dict) -> None:
            self.assertEqual(args[0], ['str'])

        with self.subTest('valid'):
            _(None, mock.Mock(), [['str']], {})

        with self.subTest('invalid'):
            with self.assertRaises(InvalidArguments) as cm:
                _(None, mock.Mock(), [0], {})
            self.assertEqual(str(cm.exception), '"testfunc" positional argument "1" was of type "int" but should have been "array[str]"')

    def test_typed_pos_args_contained(self) -> None:
        @TypedArgs(
            'testfunc',
            pos_types=[PosArgInfo(ContainerTypeInfo(dict, str))],
        )
        def _(obj, node, args: T.Tuple, kwargs: T.Dict[str, T.Dict[str, str]]) -> None:
            self.assertEqual(args[0], {'key': 'value'})

        with self.subTest('valid'):
            _(None, mock.Mock(), [{'key': 'value'}], {})

        with self.subTest('invalid'):
            with self.assertRaises(InvalidArguments) as cm:
                _(None, mock.Mock(), [{'key': 0}], {})
            self.assertEqual(str(cm.exception), '"testfunc" positional argument "1" was of type "dict[int]" but should have been "dict[str]"')

    def test_typed_pos_args_validator(self) -> None:
        @TypedArgs(
            'testfunc',
            pos_types=[
                STR_PARG.evolve(validator=lambda x: 'invalid!' if x != 'foo' else None)
            ]
        )
        def _(obj, node, args: T.Tuple[str], kwargs: dict) -> None:
            pass

        # Should be valid
        _(None, mock.Mock(), ['foo'], {})

        with self.assertRaises(MesonException) as cm:
            _(None, mock.Mock(), ['bar'], {})
        self.assertEqual(str(cm.exception), "\"testfunc\" positional argument \"1\" invalid!")

    def test_typed_pos_args_convertor(self) -> None:
        @TypedArgs(
            'testfunc',
            pos_types=[
                BOOL_PARG.evolve(convertor=lambda n: MachineChoice.BUILD if n else MachineChoice.HOST)
            ],
        )
        def _(obj, node, args: T.Tuple[MachineChoice], kwargs: dict) -> None:
            assert isinstance(args[0], MachineChoice)

        _(None, mock.Mock(), [True], {})

    @mock.patch('mesonbuild.mesonlib.project_meson_versions', {'': version_check_to_range(['>=1.0'])})
    def test_typed_pos_args_since_values(self) -> None:
        @TypedArgs(
            'testfunc',
            pos_types=[
                PosArgInfo(ContainerTypeInfo(list, str), listify=True, deprecated_values={'foo': '0.9'}, since_values={'bar': '1.1'}),
            ]
        )
        def _(obj, node, args: T.Tuple[str], kwargs: dict) -> None:
            pass

        with self.subTest('deprecated array string value'), mock.patch('sys.stdout', io.StringIO()) as out:
            _(None, mock.Mock(subproject=''), [['foo']], {})
            self.assertRegex(out.getvalue(), r"""WARNING:.Project targets '>= 1.0'.*deprecated since '0.9': "testfunc" positional argument "1" value "foo".*""")

        with self.subTest('new array string value'), mock.patch('sys.stdout', io.StringIO()) as out:
            _(None, mock.Mock(subproject=''), [['bar']], {})
            self.assertRegex(out.getvalue(), r"""WARNING:.Project targets '>= 1.0'.*introduced in '1.1': "testfunc" positional argument "1" value "bar".*""")

        with self.subTest('deprecated array string value'), mock.patch('sys.stdout', io.StringIO()) as out:
            _(None, mock.Mock(subproject=''), ['foo'], {})
            self.assertRegex(out.getvalue(), r"""WARNING:.Project targets '>= 1.0'.*deprecated since '0.9': "testfunc" positional argument "1" value "foo".*""")

        with self.subTest('new array string value'), mock.patch('sys.stdout', io.StringIO()) as out:
            _(None, mock.Mock(subproject=''), ['bar'], {})
            self.assertRegex(out.getvalue(), r"""WARNING:.Project targets '>= 1.0'.*introduced in '1.1': "testfunc" positional argument "1" value "bar".*""")

        @TypedArgs(
            'testfunc',
            pos_types=[
                PosArgInfo(ContainerTypeInfo(dict, str), deprecated_values={'foo': '0.9', 'foo2': ('0.9', 'don\'t use it')}, since_values={'bar': '1.1', 'bar2': ('1.1', 'use this')}),
            ]
        )
        def _(obj, node, args: T.Tuple[str], kwargs: dict) -> None:
            pass

        with self.subTest('deprecated dict string value'), mock.patch('sys.stdout', io.StringIO()) as out:
            _(None, mock.Mock(subproject=''), [{'foo': 'a'}], {})
            self.assertRegex(out.getvalue(), r"""WARNING:.Project targets '>= 1.0'.*deprecated since '0.9': "testfunc" positional argument "1" value "foo".*""")

        with self.subTest('deprecated dict string value with msg'), mock.patch('sys.stdout', io.StringIO()) as out:
            _(None, mock.Mock(subproject=''), [{'foo2': 'a'}], {})
            self.assertRegex(out.getvalue(), r"""WARNING:.Project targets '>= 1.0'.*deprecated since '0.9': "testfunc" positional argument "1" value "foo2" in dict keys. don't use it.*""")

        with self.subTest('new dict string value'), mock.patch('sys.stdout', io.StringIO()) as out:
            _(None, mock.Mock(subproject=''), [{'bar': 'a'}], {})
            self.assertRegex(out.getvalue(), r"""WARNING:.Project targets '>= 1.0'.*introduced in '1.1': "testfunc" positional argument "1" value "bar".*""")

        with self.subTest('new dict string value with msg'), mock.patch('sys.stdout', io.StringIO()) as out:
            _(None, mock.Mock(subproject=''), [{'bar2': 'a'}], {})
            self.assertRegex(out.getvalue(), r"""WARNING:.Project targets '>= 1.0'.*introduced in '1.1': "testfunc" positional argument "1" value "bar2" in dict keys. use this.*""")

        @TypedArgs(
            'testfunc',
            pos_types=[
                PosArgInfo(
                    (str, int, ContainerTypeInfo(list, str), ContainerTypeInfo(dict, str), ContainerTypeInfo(list, int)),
                    since_values={str: '1.1', ContainerTypeInfo(list, str): '1.2', ContainerTypeInfo(dict, str): '1.3'},
                    deprecated_values={int: '0.8', ContainerTypeInfo(list, int): '0.9'},
                ),
            ]
        )
        def _(obj, node, args: T.Tuple[str], kwargs: dict) -> None:
            pass

        with self.subTest('new string type'), mock.patch('sys.stdout', io.StringIO()) as out:
            _(None, mock.Mock(subproject=''), ['foo'], {})
            self.assertRegex(out.getvalue(), r"""WARNING: Project targets '>= 1.0'.*introduced in '1.1': "testfunc" positional argument "1" of type "str".*""")

        with self.subTest('new array of string type'), mock.patch('sys.stdout', io.StringIO()) as out:
            _(None, mock.Mock(subproject=''), [['foo']], {})
            self.assertRegex(out.getvalue(), r"""WARNING: Project targets '>= 1.0'.*introduced in '1.2': "testfunc" positional argument "1" of type "array\[str\]".*""")

        with self.subTest('new dict of string type'), mock.patch('sys.stdout', io.StringIO()) as out:
            _(None, mock.Mock(subproject=''), [{'plop': 'foo'}], {})
            self.assertRegex(out.getvalue(), r"""WARNING: Project targets '>= 1.0'.*introduced in '1.3': "testfunc" positional argument "1" of type "dict\[str\]".*""")

        with self.subTest('deprecated int value'), mock.patch('sys.stdout', io.StringIO()) as out:
            _(None, mock.Mock(subproject=''), [1], {})
            self.assertRegex(out.getvalue(), r"""WARNING:.Project targets '>= 1.0'.*deprecated since '0.8': "testfunc" positional argument "1" of type "int".*""")

        with self.subTest('deprecated array int value'), mock.patch('sys.stdout', io.StringIO()) as out:
            _(None, mock.Mock(subproject=''), [[1]], {})
            self.assertRegex(out.getvalue(), r"""WARNING:.Project targets '>= 1.0'.*deprecated since '0.9': "testfunc" positional argument "1" of type "array\[int\]".*""")

        @TypedArgs(
            'testfunc',
            pos_types=[
                PosArgInfo(
                    (ContainerTypeInfo(list, (str, int))),
                    listify=True,
                    since_values={ContainerTypeInfo(list, str): '1.1', ContainerTypeInfo(list, int): '1.2'},
                ),
            ]
        )
        def _(obj, node, args: T.Tuple[str], kwargs: dict) -> None:
            pass

        with self.subTest('new list[str] value'), mock.patch('sys.stdout', io.StringIO()) as out:
            _(None, mock.Mock(subproject=''), [['foo', 42]], {})
            self.assertRegex(out.getvalue(), r"""WARNING: Project targets '>= 1.0'.*introduced in '1.1': "testfunc" positional argument "1" of type "array\[str\]".*""")
            self.assertRegex(out.getvalue(), r"""WARNING: Project targets '>= 1.0'.*introduced in '1.2': "testfunc" positional argument "1" of type "array\[int\]".*""")

        @TypedArgs(
            'testfunc',
            pos_types=[
                PosArgInfo((bool, str, NoneType), deprecated_values={False: '0.9'}),
            ]
        )
        def _(obj, node, args: T.Tuple[str], kwargs: dict) -> None:
            pass

        with self.subTest('non string union'), mock.patch('sys.stdout', io.StringIO()) as out:
            _(None, mock.Mock(subproject=''), [False], {})
            self.assertRegex(out.getvalue(), r"""WARNING:.Project targets '>= 1.0'.*deprecated since '0.9': "testfunc" positional argument "1" value "False".*""")

        @TypedArgs(
            'testfunc',
            pos_types=[
                PosArgInfo(
                    (str, type(None)),
                    validator=in_set_validator({'clean', 'build', 'rebuild', 'deprecated', 'since'}),
                    deprecated_values={'deprecated': '1.0'},
                    since_values={'since': '1.1'},
                ),
            ]
        )
        def _(obj, node, args: T.Tuple[str], kwargs: dict) -> None:
            pass

        with self.subTest('deprecated string union'), mock.patch('sys.stdout', io.StringIO()) as out:
            _(None, mock.Mock(subproject=''), ['deprecated'], {})
            self.assertRegex(out.getvalue(), r"""WARNING:.Project targets '>= 1.0'.*deprecated since '1.0': "testfunc" positional argument "1" value "deprecated".*""")

        with self.subTest('new string union'), mock.patch('sys.stdout', io.StringIO()) as out:
            _(None, mock.Mock(subproject=''), ['since'], {})
            self.assertRegex(out.getvalue(), r"""WARNING:.Project targets '>= 1.0'.*introduced in '1.1': "testfunc" positional argument "1" value "since".*""")

        @TypedArgs(
            'testfunc',
            pos_types=[
                PosArgInfo(
                    (ContainerTypeInfo(list, str), ContainerTypeInfo(dict, str)),
                    since_values={list: '1.9'},
                ),
            ]
        )
        def _(obj, node, args: T.Tuple[str], kwargs: dict) -> None:
            pass

        with self.subTest('new container'), mock.patch('sys.stdout', io.StringIO()) as out:
            _(None, mock.Mock(subproject=''), [['a=b']], {})
            self.assertRegex(out.getvalue(), r"""WARNING:.Project targets '>= 1.0'.*introduced in '1.9': "testfunc" positional argument "1" of type "list".*""")

    def test_typed_pos_args_default(self) -> None:
        @TypedArgs(
            'testfunc',
            opt_types=[STR_OARG.evolve(default='foo')],
        )
        def _(obj, node, args: T.Tuple[str], kwargs: dict) -> None:
            self.assertEqual(len(args), 1)
            self.assertIsInstance(args[0], str)
            self.assertEqual(args[0], 'foo')

        with self.subTest('default object before available'), \
                mock.patch('sys.stdout', io.StringIO()) as out, \
                mock.patch('mesonbuild.mesonlib.project_meson_versions', {'': version_check_to_range(['>=1.0'])}):
            _(None, mock.Mock(subproject=''), [DefaultObject()], {})
            self.assertRegex(out.getvalue(), r'WARNING: Project targets \'>= 1.0\' but uses feature introduced in \'1.13.0\': default\(\) object for optional')

        with self.subTest('default object after available'), \
                mock.patch('sys.stdout', io.StringIO()) as out, \
                mock.patch('mesonbuild.mesonlib.project_meson_versions', {'': version_check_to_range(['>=1.13'])}):
            _(None, mock.Mock(subproject=''), [DefaultObject()], {})
            self.assertNotRegex(out.getvalue(), r'WARNING: Project targets \'>= 1.0\' but uses feature introduced in \'1.13.0\': default\(\) object for optional')

    def test_typed_kwarg_basic(self) -> None:
        @TypedArgs(
            'testfunc',
            kw_types=[KwargInfo('input', str, default='')],
        )
        def _(obj, node, args: T.Tuple, kwargs: T.Dict[str, str]) -> None:
            self.assertIsInstance(kwargs['input'], str)
            self.assertEqual(kwargs['input'], 'foo')

        _(None, mock.Mock(), [], {'input': 'foo'})

    def test_typed_kwarg_missing_required(self) -> None:
        @TypedArgs(
            'testfunc',
            kw_types=[KwargInfo('input', str, required=True)],
        )
        def _(obj, node, args: T.Tuple, kwargs: T.Dict[str, str]) -> None:
            self.fail('Should not be reachable')

        with self.assertRaises(InvalidArguments) as cm:
            _(None, mock.Mock(), [], {})
        self.assertEqual(str(cm.exception), '"testfunc" is missing required keyword argument "input"')

    def test_typed_kwarg_missing_optional(self) -> None:
        @TypedArgs(
            'testfunc',
            kw_types=[KwargInfo('input', (str, type(None)))],
        )
        def _(obj, node, args: T.Tuple, kwargs: T.Dict[str, T.Optional[str]]) -> None:
            self.assertIsNone(kwargs['input'])

        _(None, mock.Mock(), [], {})

    def test_typed_kwarg_default(self) -> None:
        @TypedArgs(
            'testfunc',
            kw_types=[KwargInfo('input', str, default='default')],
        )
        def _(obj, node, args: T.Tuple, kwargs: T.Dict[str, str]) -> None:
            self.assertEqual(kwargs['input'], 'default')

        _(None, mock.Mock(), [], {})

    def test_typed_kwarg_container_valid(self) -> None:
        @TypedArgs(
            'testfunc',
            kw_types=[KwargInfo('input', ContainerTypeInfo(list, str), default=[], required=True)],
        )
        def _(obj, node, args: T.Tuple, kwargs: T.Dict[str, T.List[str]]) -> None:
            self.assertEqual(kwargs['input'], ['str'])

        _(None, mock.Mock(), [], {'input': ['str']})

    def test_typed_kwarg_container_invalid(self) -> None:
        @TypedArgs(
            'testfunc',
            kw_types=[KwargInfo('input', ContainerTypeInfo(list, str), required=True)],
        )
        def _(obj, node, args: T.Tuple, kwargs: T.Dict[str, T.List[str]]) -> None:
            self.fail('Should not be reachable')

        with self.assertRaises(InvalidArguments) as cm:
            _(None, mock.Mock(), [], {'input': {}})
        self.assertEqual(str(cm.exception), '"testfunc" keyword argument "input" was of type "dict[]" but should have been "array[str]"')

    def test_typed_kwarg_contained_invalid(self) -> None:
        @TypedArgs(
            'testfunc',
            kw_types=[KwargInfo('input', ContainerTypeInfo(dict, str), required=True)],
        )
        def _(obj, node, args: T.Tuple, kwargs: T.Dict[str, T.Dict[str, str]]) -> None:
            self.fail('Should not be reachable')

        with self.assertRaises(InvalidArguments) as cm:
            _(None, mock.Mock(), [], {'input': {'key': 1, 'bar': 2}})
        self.assertEqual(str(cm.exception), '"testfunc" keyword argument "input" was of type "dict[int]" but should have been "dict[str]"')

    def test_typed_kwarg_container_listify(self) -> None:
        @TypedArgs(
            'testfunc',
            kw_types=[KwargInfo('input', ContainerTypeInfo(list, str), default=[], listify=True)],
        )
        def _(obj, node, args: T.Tuple, kwargs: T.Dict[str, T.List[str]]) -> None:
            self.assertEqual(kwargs['input'], ['str'])

        _(None, mock.Mock(), [], {'input': 'str'})

    def test_typed_kwarg_container_default_copy(self) -> None:
        default: T.List[str] = []
        @TypedArgs(
            'testfunc',
            kw_types=[KwargInfo('input', ContainerTypeInfo(list, str), listify=True, default=default)],
        )
        def _(obj, node, args: T.Tuple, kwargs: T.Dict[str, T.List[str]]) -> None:
            self.assertIsNot(kwargs['input'], default)

        _(None, mock.Mock(), [], {})

    def test_typed_kwarg_container_pairs(self) -> None:
        @TypedArgs(
            'testfunc',
            kw_types=[KwargInfo('input', ContainerTypeInfo(list, str, pairs=True), listify=True)],
        )
        def _(obj, node, args: T.Tuple, kwargs: T.Dict[str, T.List[str]]) -> None:
            self.assertEqual(kwargs['input'], ['a', 'b'])

        _(None, mock.Mock(), [], {'input': ['a', 'b']})

        with self.assertRaises(MesonException) as cm:
            _(None, mock.Mock(), [], {'input': ['a']})
        self.assertEqual(str(cm.exception), '"testfunc" keyword argument "input" was of type "array[str]" but should have been "array[str]" that has even size')

    def test_typed_kwarg_since(self) -> None:
        @TypedArgs(
            'testfunc',
            kw_types=[
                KwargInfo('input', str, since='1.0', since_message='It\'s awesome, use it',
                          deprecated='2.0', deprecated_message='It\'s terrible, don\'t use it')
            ]
        )
        def _(obj, node, args: T.Tuple, kwargs: T.Dict[str, str]) -> None:
            self.assertIsInstance(kwargs['input'], str)
            self.assertEqual(kwargs['input'], 'foo')

        with self.subTest('use before available'), \
                mock.patch('sys.stdout', io.StringIO()) as out, \
                mock.patch('mesonbuild.mesonlib.project_meson_versions', {'': version_check_to_range(['>=0.1'])}):
            # With Meson 0.1 it should trigger the "introduced" warning but not the "deprecated" warning
            _(None, mock.Mock(subproject=''), [], {'input': 'foo'})
            self.assertRegex(out.getvalue(), r'WARNING:.*introduced.*input arg in testfunc. It\'s awesome, use it')
            self.assertNotRegex(out.getvalue(), r'WARNING:.*deprecated.*input arg in testfunc. It\'s terrible, don\'t use it')

        with self.subTest('no warnings should be triggered'), \
                mock.patch('sys.stdout', io.StringIO()) as out, \
                mock.patch('mesonbuild.mesonlib.project_meson_versions', {'': version_check_to_range(['>=1.5'])}):
            # With Meson 1.5 it shouldn't trigger any warning
            _(None, mock.Mock(subproject=''), [], {'input': 'foo'})
            self.assertNotRegex(out.getvalue(), r'WARNING:.*')

        with self.subTest('use after deprecated'), \
                mock.patch('sys.stdout', io.StringIO()) as out, \
                mock.patch('mesonbuild.mesonlib.project_meson_versions', {'': version_check_to_range(['>=2.0'])}):
            # With Meson 2.0 it should trigger the "deprecated" warning but not the "introduced" warning
            _(None, mock.Mock(subproject=''), [], {'input': 'foo'})
            self.assertRegex(out.getvalue(), r'WARNING:.*deprecated.*input arg in testfunc. It\'s terrible, don\'t use it')
            self.assertNotRegex(out.getvalue(), r'WARNING:.*introduced.*input arg in testfunc. It\'s awesome, use it')

    def test_typed_kwarg_validator(self) -> None:
        @TypedArgs(
            'testfunc',
            kw_types=[KwargInfo('input', str, default='', validator=lambda x: 'invalid!' if x != 'foo' else None)]
        )
        def _(obj, node, args: T.Tuple, kwargs: T.Dict[str, str]) -> None:
            pass

        # Should be valid
        _(None, mock.Mock(), [], dict(input='foo'))

        with self.assertRaises(MesonException) as cm:
            _(None, mock.Mock(), [], dict(input='bar'))
        self.assertEqual(str(cm.exception), "\"testfunc\" keyword argument \"input\" invalid!")

    def test_typed_kwarg_convertor(self) -> None:
        @TypedArgs(
            'testfunc',
            kw_types=[KwargInfo('native', bool, default=False, convertor=lambda n: MachineChoice.BUILD if n else MachineChoice.HOST)]
        )
        def _(obj, node, args: T.Tuple, kwargs: T.Dict[str, MachineChoice]) -> None:
            assert isinstance(kwargs['native'], MachineChoice)

        _(None, mock.Mock(), [], dict(native=True))

    @mock.patch('mesonbuild.mesonlib.project_meson_versions', {'': version_check_to_range(['>=1.0'])})
    def test_typed_kwarg_since_values(self) -> None:
        @TypedArgs(
            'testfunc',
            kw_types=[
                KwargInfo('input', ContainerTypeInfo(list, str), listify=True, default=[], deprecated_values={'foo': '0.9'}, since_values={'bar': '1.1'}),
                KwargInfo('output', ContainerTypeInfo(dict, str), default={}, deprecated_values={'foo': '0.9', 'foo2': ('0.9', 'don\'t use it')}, since_values={'bar': '1.1', 'bar2': ('1.1', 'use this')}),
                KwargInfo('install_dir', (bool, str, NoneType), deprecated_values={False: '0.9'}),
                KwargInfo(
                    'mode',
                    (str, type(None)),
                    validator=in_set_validator({'clean', 'build', 'rebuild', 'deprecated', 'since'}),
                    deprecated_values={'deprecated': '1.0'},
                    since_values={'since': '1.1'}),
                KwargInfo(
                    'dict', (ContainerTypeInfo(list, str), ContainerTypeInfo(dict, str)), default={},
                    since_values={list: '1.9'}),
                KwargInfo(
                    'new_dict', (ContainerTypeInfo(list, str), ContainerTypeInfo(dict, str)), default={},
                    since_values={dict: '1.1'}),
                KwargInfo(
                    'foo', (str, int, ContainerTypeInfo(list, str), ContainerTypeInfo(dict, str), ContainerTypeInfo(list, int)), default={},
                    since_values={str: '1.1', ContainerTypeInfo(list, str): '1.2', ContainerTypeInfo(dict, str): '1.3'},
                    deprecated_values={int: '0.8', ContainerTypeInfo(list, int): '0.9'}),
                KwargInfo(
                    'tuple', (ContainerTypeInfo(list, (str, int))), default=[], listify=True,
                    since_values={ContainerTypeInfo(list, str): '1.1', ContainerTypeInfo(list, int): '1.2'}),
                KwargInfo(
                    'types_tuple_since',
                    (bool, int, str, NoneType),
                    since_values={(bool, int): '1.5'},
                ),
                KwargInfo(
                    'types_tuple_deprecated',
                    (bool, int, str, NoneType),
                    deprecated_values={(bool, int): '0.9'},
                ),
            ],
        )
        def _(obj, node, args: T.Tuple, kwargs: T.Dict[str, str]) -> None:
            pass

        with self.subTest('deprecated array string value'), mock.patch('sys.stdout', io.StringIO()) as out:
            _(None, mock.Mock(subproject=''), [], {'input': ['foo']})
            self.assertRegex(out.getvalue(), r"""WARNING:.Project targets '>= 1.0'.*deprecated since '0.9': "testfunc" keyword argument "input" value "foo".*""")

        with self.subTest('new array string value'), mock.patch('sys.stdout', io.StringIO()) as out:
            _(None, mock.Mock(subproject=''), [], {'input': ['bar']})
            self.assertRegex(out.getvalue(), r"""WARNING:.Project targets '>= 1.0'.*introduced in '1.1': "testfunc" keyword argument "input" value "bar".*""")

        with self.subTest('deprecated dict string value'), mock.patch('sys.stdout', io.StringIO()) as out:
            _(None, mock.Mock(subproject=''), [], {'output': {'foo': 'a'}})
            self.assertRegex(out.getvalue(), r"""WARNING:.Project targets '>= 1.0'.*deprecated since '0.9': "testfunc" keyword argument "output" value "foo".*""")

        with self.subTest('deprecated dict string value with msg'), mock.patch('sys.stdout', io.StringIO()) as out:
            _(None, mock.Mock(subproject=''), [], {'output': {'foo2': 'a'}})
            self.assertRegex(out.getvalue(), r"""WARNING:.Project targets '>= 1.0'.*deprecated since '0.9': "testfunc" keyword argument "output" value "foo2" in dict keys. don't use it.*""")

        with self.subTest('new dict string value'), mock.patch('sys.stdout', io.StringIO()) as out:
            _(None, mock.Mock(subproject=''), [], {'output': {'bar': 'b'}})
            self.assertRegex(out.getvalue(), r"""WARNING:.Project targets '>= 1.0'.*introduced in '1.1': "testfunc" keyword argument "output" value "bar".*""")

        with self.subTest('new dict string value with msg'), mock.patch('sys.stdout', io.StringIO()) as out:
            _(None, mock.Mock(subproject=''), [], {'output': {'bar2': 'a'}})
            self.assertRegex(out.getvalue(), r"""WARNING:.Project targets '>= 1.0'.*introduced in '1.1': "testfunc" keyword argument "output" value "bar2" in dict keys. use this.*""")

        with self.subTest('new string type'), mock.patch('sys.stdout', io.StringIO()) as out:
            _(None, mock.Mock(subproject=''), [], {'foo': 'foo'})
            self.assertRegex(out.getvalue(), r"""WARNING: Project targets '>= 1.0'.*introduced in '1.1': "testfunc" keyword argument "foo" of type "str".*""")

        with self.subTest('new array of string type'), mock.patch('sys.stdout', io.StringIO()) as out:
            _(None, mock.Mock(subproject=''), [], {'foo': ['foo']})
            self.assertRegex(out.getvalue(), r"""WARNING: Project targets '>= 1.0'.*introduced in '1.2': "testfunc" keyword argument "foo" of type "array\[str\]".*""")

        with self.subTest('new dict of string type'), mock.patch('sys.stdout', io.StringIO()) as out:
            _(None, mock.Mock(subproject=''), [], {'foo': {'plop': 'foo'}})
            self.assertRegex(out.getvalue(), r"""WARNING: Project targets '>= 1.0'.*introduced in '1.3': "testfunc" keyword argument "foo" of type "dict\[str\]".*""")

        with self.subTest('deprecated int value'), mock.patch('sys.stdout', io.StringIO()) as out:
            _(None, mock.Mock(subproject=''), [], {'foo': 1})
            self.assertRegex(out.getvalue(), r"""WARNING:.Project targets '>= 1.0'.*deprecated since '0.8': "testfunc" keyword argument "foo" of type "int".*""")

        with self.subTest('deprecated array int value'), mock.patch('sys.stdout', io.StringIO()) as out:
            _(None, mock.Mock(subproject=''), [], {'foo': [1]})
            self.assertRegex(out.getvalue(), r"""WARNING:.Project targets '>= 1.0'.*deprecated since '0.9': "testfunc" keyword argument "foo" of type "array\[int\]".*""")

        with self.subTest('new list[str] value'), mock.patch('sys.stdout', io.StringIO()) as out:
            _(None, mock.Mock(subproject=''), [], {'tuple': ['foo', 42]})
            self.assertRegex(out.getvalue(), r"""WARNING: Project targets '>= 1.0'.*introduced in '1.1': "testfunc" keyword argument "tuple" of type "array\[str\]".*""")
            self.assertRegex(out.getvalue(), r"""WARNING: Project targets '>= 1.0'.*introduced in '1.2': "testfunc" keyword argument "tuple" of type "array\[int\]".*""")

        with self.subTest('deprecated array string value'), mock.patch('sys.stdout', io.StringIO()) as out:
            _(None, mock.Mock(subproject=''), [], {'input': 'foo'})
            self.assertRegex(out.getvalue(), r"""WARNING:.Project targets '>= 1.0'.*deprecated since '0.9': "testfunc" keyword argument "input" value "foo".*""")

        with self.subTest('new array string value'), mock.patch('sys.stdout', io.StringIO()) as out:
            _(None, mock.Mock(subproject=''), [], {'input': 'bar'})
            self.assertRegex(out.getvalue(), r"""WARNING:.Project targets '>= 1.0'.*introduced in '1.1': "testfunc" keyword argument "input" value "bar".*""")

        with self.subTest('non string union'), mock.patch('sys.stdout', io.StringIO()) as out:
            _(None, mock.Mock(subproject=''), [], {'install_dir': False})
            self.assertRegex(out.getvalue(), r"""WARNING:.Project targets '>= 1.0'.*deprecated since '0.9': "testfunc" keyword argument "install_dir" value "False".*""")

        with self.subTest('deprecated string union'), mock.patch('sys.stdout', io.StringIO()) as out:
            _(None, mock.Mock(subproject=''), [], {'mode': 'deprecated'})
            self.assertRegex(out.getvalue(), r"""WARNING:.Project targets '>= 1.0'.*deprecated since '1.0': "testfunc" keyword argument "mode" value "deprecated".*""")

        with self.subTest('new string union'), mock.patch('sys.stdout', io.StringIO()) as out:
            _(None, mock.Mock(subproject=''), [], {'mode': 'since'})
            self.assertRegex(out.getvalue(), r"""WARNING:.Project targets '>= 1.0'.*introduced in '1.1': "testfunc" keyword argument "mode" value "since".*""")

        with self.subTest('new container'), mock.patch('sys.stdout', io.StringIO()) as out:
            _(None, mock.Mock(subproject=''), [], {'dict': ['a=b']})
            self.assertRegex(out.getvalue(), r"""WARNING:.Project targets '>= 1.0'.*introduced in '1.9': "testfunc" keyword argument "dict" of type "list".*""")

        with self.subTest('new container set to default'), mock.patch('sys.stdout', io.StringIO()) as out:
            _(None, mock.Mock(subproject=''), [], {'new_dict': {}})
            self.assertRegex(out.getvalue(), r"""WARNING:.Project targets '>= 1.0'.*introduced in '1.1': "testfunc" keyword argument "new_dict" of type "dict".*""")

        with self.subTest('new container default'), mock.patch('sys.stdout', io.StringIO()) as out:
            _(None, mock.Mock(subproject=''), [], {})
            self.assertNotRegex(out.getvalue(), r"""WARNING:.Project targets '>= 1.0'.*introduced in '1.1': "testfunc" keyword argument "new_dict" of type "dict".*""")

        with self.subTest('types tuple since'), mock.patch('sys.stdout', io.StringIO()) as out:
            _(None, mock.Mock(subproject=''), [], {'types_tuple_since': False})
            self.assertRegex(out.getvalue(), r"""WARNING:.Project targets '>= 1.0'.*introduced in '1.5': "testfunc" keyword argument "types_tuple_since" of type "bool".*""")

        with self.subTest('types tuple deprecated'), mock.patch('sys.stdout', io.StringIO()) as out:
            _(None, mock.Mock(subproject=''), [], {'types_tuple_deprecated': False})
            self.assertNotRegex(out.getvalue(), r"""WARNING:.Project targets '>= 1.0'.*introduced in '0.9': "testfunc" keyword argument "types_tuple_deprecated" of type "bool".*""")

    def test_typed_kwarg_evolve(self) -> None:
        k = KwargInfo('foo', str, required=True, default='foo')
        v = k.evolve(default='bar')
        self.assertEqual(k.name, 'foo')
        self.assertEqual(k.name, v.name)
        self.assertEqual(k.types, str)
        self.assertEqual(k.types, v.types)
        self.assertEqual(k.required, True)
        self.assertEqual(k.required, v.required)
        self.assertEqual(k.default, 'foo')
        self.assertEqual(v.default, 'bar')

    def test_typed_kwarg_default_type(self) -> None:
        @TypedArgs(
            'testfunc',
            kw_types=[
                KwargInfo('no_default', (str, ContainerTypeInfo(list, str), NoneType)),
                KwargInfo('str_default', (str, ContainerTypeInfo(list, str)), default=''),
                KwargInfo('list_default', (str, ContainerTypeInfo(list, str)), default=['']),
            ]
        )
        def _(obj, node, args: T.Tuple, kwargs: T.Dict[str, str]) -> None:
            self.assertEqual(kwargs['no_default'], None)
            self.assertEqual(kwargs['str_default'], '')
            self.assertEqual(kwargs['list_default'], [''])
        _(None, mock.Mock(), [], {})

    def test_typed_kwarg_invalid_default_type(self) -> None:
        @TypedArgs(
            'testfunc',
            kw_types=[KwargInfo('invalid_default', (str, ContainerTypeInfo(list, str), NoneType), default=42)],
        )
        def _(obj, node, args: T.Tuple, kwargs: T.Dict[str, str]) -> None:
            pass
        self.assertRaises(AssertionError, _, None, mock.Mock(), [], {})

    def test_typed_kwarg_container_in_tuple(self) -> None:
        @TypedArgs(
            'testfunc',
            pos_types=[PosArgInfo(object)],
            kw_types=[KwargInfo('input', (str, ContainerTypeInfo(list, str)))],
        )
        def _(obj, node, args: T.Tuple, kwargs: T.Dict[str, str]) -> None:
            self.assertEqual(kwargs['input'], args[0])
        _(None, mock.Mock(), [''], {'input': ''})
        _(None, mock.Mock(), [['']], {'input': ['']})
        self.assertRaises(InvalidArguments, _, None, mock.Mock(), [], {'input': 42})

    def test_install_mode_kwarg(self) -> None:
        @TypedArgs('testfunc', kw_types=[INSTALL_MODE_KW])
        def _(obj, node, args: T.Tuple, kwargs: T.Dict[str, FileMode]) -> FileMode:
            return kwargs['install_mode']

        # False means "use the default" and must not be passed on as uid/gid 0.
        mode = _(None, mock.Mock(), [], {'install_mode': ['rw-rw-r--', False, 'mygroup']})
        self.assertEqual(mode.perms_s, 'rw-rw-r--')
        self.assertIsNone(mode.owner)
        self.assertEqual(mode.group, 'mygroup')

        mode = _(None, mock.Mock(), [], {'install_mode': [False, 'myuser', False]})
        self.assertIsNone(mode.perms_s)
        self.assertEqual(mode.owner, 'myuser')
        self.assertIsNone(mode.group)

        mode = _(None, mock.Mock(), [], {'install_mode': ['rw-rw-r--', 0, 0]})
        self.assertEqual(mode.owner, 0)
        self.assertEqual(mode.group, 0)

        # 1 == True, but it is a valid uid/gid.
        mode = _(None, mock.Mock(), [], {'install_mode': ['rw-rw-r--', 1, 1]})
        self.assertEqual(mode.owner, 1)
        self.assertEqual(mode.group, 1)

        with self.assertRaises(InvalidArguments):
            _(None, mock.Mock(), [], {'install_mode': ['rw-rw-r--', True]})

    def test_compute_clang_cl_tool_name(self) -> None:
        from mesonbuild.compilers.detect import compute_clang_cl_tool_name

        cases = [
            ('clang-cl', 'llvm-lib', 'llvm-lib'),
            ('clang-cl.exe', 'llvm-lib', 'llvm-lib.exe'),
            ('x86_64-pc-windows-msvc-clang-cl', 'llvm-lib',
             'x86_64-pc-windows-msvc-llvm-lib'),
            ('x86_64-pc-windows-msvc-clang-cl.exe', 'lld-link',
             'x86_64-pc-windows-msvc-lld-link.exe'),
            (os.path.join('tools', 'clang-cl'), 'lld-link',
             os.path.join('tools', 'lld-link')),
            (os.path.join('tools', 'target-clang-cl.exe'), 'llvm-lib',
             os.path.join('tools', 'target-llvm-lib.exe')),
            ('CLANG-CL.EXE', 'lld-link', 'lld-link.EXE'),
            ('cl', 'llvm-lib', None),
            ('clang', 'lld-link', None),
            ('notclang-cl', 'lld-link', None),
            ('clang-clxexe', 'lld-link', None),
            ('target-clang-cl-extra', 'llvm-lib', None),
        ]
        for driver, tool, expected in cases:
            with self.subTest(driver=driver, tool=tool):
                self.assertEqual(compute_clang_cl_tool_name([driver], tool), expected)

    def test_detect_cpu_family(self) -> None:
        """Test the various cpu families that we detect and normalize.

        This is particularly useful as both documentation, and to keep testing
        platforms that are less common.
        """

        @contextlib.contextmanager
        def mock_trial(value: str) -> T.Iterable[None]:
            """Mock all of the ways we could get the trial at once."""
            mocked = mock.Mock(return_value=value)

            with mock.patch('mesonbuild.envconfig.detect_windows_arch', mocked), \
                    mock.patch('mesonbuild.envconfig.platform.processor', mocked), \
                    mock.patch('mesonbuild.envconfig.platform.machine', mocked):
                yield

        cases = [
            ('x86', 'x86'),
            ('i386', 'x86'),
            ('bepc', 'x86'),  # Haiku
            ('earm', 'arm'),  # NetBSD
            ('arm', 'arm'),
            ('ppc64', 'ppc64'),
            ('powerpc64', 'ppc64'),
            ('powerpc', 'ppc'),
            ('ppc', 'ppc'),
            ('macppc', 'ppc'),
            ('power macintosh', 'ppc'),
            ('mips64el', 'mips'),
            ('mips64', 'mips'),
            ('mips', 'mips'),
            ('mipsel', 'mips'),
            ('ip30', 'mips'),
            ('ip35', 'mips'),
            ('parisc64', 'parisc'),
            ('sun4u', 'sparc64'),
            ('sun4v', 'sparc64'),
            ('amd64', 'x86_64'),
            ('x64', 'x86_64'),
            ('i86pc', 'x86_64'),  # Solaris
            ('aarch64', 'aarch64'),
            ('aarch64_be', 'aarch64'),
        ]

        cc = ClangCCompiler([], [], 'fake', MachineChoice.HOST, get_fake_env())

        with mock.patch('mesonbuild.envconfig.any_compiler_has_define', mock.Mock(return_value=False)):
            for test, expected in cases:
                with self.subTest(test, has_define=False), mock_trial(test):
                    actual = mesonbuild.envconfig.detect_cpu_family({'c': cc})
                    self.assertEqual(actual, expected)

        with mock.patch('mesonbuild.envconfig.any_compiler_has_define', mock.Mock(return_value=True)):
            for test, expected in [('x86_64', 'x86'), ('aarch64', 'arm'), ('ppc', 'ppc64'), ('mips64', 'mips64')]:
                with self.subTest(test, has_define=True), mock_trial(test):
                    actual = mesonbuild.envconfig.detect_cpu_family({'c': cc})
                    self.assertEqual(actual, expected)

        # machine_info_can_run calls detect_cpu_family with no compilers at all
        with mock.patch(
            'mesonbuild.envconfig.any_compiler_has_define',
            mock.Mock(side_effect=AssertionError('Should not be called')),
        ):
            for test, expected in [('mips64', 'mips64')]:
                with self.subTest(test, has_compiler=False), mock_trial(test):
                    actual = mesonbuild.envconfig.detect_cpu_family({})
                    self.assertEqual(actual, expected)

    def test_detect_cpu(self) -> None:

        @contextlib.contextmanager
        def mock_trial(value: str) -> T.Iterable[None]:
            """Mock all of the ways we could get the trial at once."""
            mocked = mock.Mock(return_value=value)

            with mock.patch('mesonbuild.envconfig.detect_windows_arch', mocked), \
                    mock.patch('mesonbuild.envconfig.platform.processor', mocked), \
                    mock.patch('mesonbuild.envconfig.platform.machine', mocked):
                yield

        cases = [
            ('amd64', 'x86_64'),
            ('x64', 'x86_64'),
            ('i86pc', 'x86_64'),
            ('earm', 'arm'),
            ('mips64el', 'mips'),
            ('mips64', 'mips'),
            ('mips', 'mips'),
            ('mipsel', 'mips'),
            ('aarch64', 'aarch64'),
            ('aarch64_be', 'aarch64'),
        ]

        cc = ClangCCompiler([], [], 'fake', MachineChoice.HOST, get_fake_env())

        with mock.patch('mesonbuild.envconfig.any_compiler_has_define', mock.Mock(return_value=False)):
            for test, expected in cases:
                with self.subTest(test, has_define=False), mock_trial(test):
                    actual = mesonbuild.envconfig.detect_cpu({'c': cc})
                    self.assertEqual(actual, expected)

        with mock.patch('mesonbuild.envconfig.any_compiler_has_define', mock.Mock(return_value=True)):
            for test, expected in [('x86_64', 'i686'), ('aarch64', 'arm'), ('ppc', 'ppc64'), ('mips64', 'mips64')]:
                with self.subTest(test, has_define=True), mock_trial(test):
                    actual = mesonbuild.envconfig.detect_cpu({'c': cc})
                    self.assertEqual(actual, expected)

        with mock.patch(
            'mesonbuild.envconfig.any_compiler_has_define',
            mock.Mock(side_effect=AssertionError('Should not be called')),
        ):
            for test, expected in [('mips64', 'mips64')]:
                with self.subTest(test, has_compiler=False), mock_trial(test):
                    actual = mesonbuild.envconfig.detect_cpu({})
                    self.assertEqual(actual, expected)

    @mock.patch('mesonbuild.interpreter.Interpreter.load_root_meson_file', mock.Mock(return_value=None))
    @mock.patch('mesonbuild.interpreter.Interpreter.sanity_check_ast', mock.Mock(return_value=None))
    @mock.patch('mesonbuild.interpreter.Interpreter.parse_project', mock.Mock(return_value=None))
    def test_interpreter_unpicklable(self) -> None:
        build = mock.Mock()
        build.environment = mock.Mock()
        build.environment.get_source_dir = mock.Mock(return_value='')
        with mock.patch('mesonbuild.interpreter.Interpreter._redetect_machines', mock.Mock()), \
                self.assertRaises(mesonbuild.mesonlib.MesonBugException):
            i = mesonbuild.interpreter.Interpreter(build)
            pickle.dumps(i)

    def test_major_versions_differ(self) -> None:
        # Return True when going to next major release, when going to dev cycle,
        # when going to rc cycle or when going out of rc cycle.
        self.assertTrue(coredata.major_versions_differ('0.59.0', '0.60.0'))
        self.assertTrue(coredata.major_versions_differ('0.59.0', '0.59.99'))
        self.assertTrue(coredata.major_versions_differ('0.59.0', '0.60.0.rc1'))
        self.assertTrue(coredata.major_versions_differ('0.59.99', '0.60.0.rc1'))
        self.assertTrue(coredata.major_versions_differ('0.60.0.rc1', '0.60.0'))
        # Return False when going to next point release or when staying in dev/rc cycle.
        self.assertFalse(coredata.major_versions_differ('0.60.0', '0.60.0'))
        self.assertFalse(coredata.major_versions_differ('0.60.0', '0.60.1'))
        self.assertFalse(coredata.major_versions_differ('0.59.99', '0.59.99'))
        self.assertFalse(coredata.major_versions_differ('0.60.0.rc1', '0.60.0.rc2'))

    def test_option_key_from_string(self) -> None:
        cases = [
            ('c_args', OptionKey('c_args')),
            ('build.cpp_args', OptionKey('cpp_args', machine=MachineChoice.BUILD)),
            ('prefix', OptionKey('prefix')),
            ('made_up', OptionKey('made_up')),

            # TODO: the from_String method should be splitting the prefix off of
            # these, as we have the type already, but it doesn't. For now have a
            # test so that we don't change the behavior un-intentionally
            ('b_lto', OptionKey('b_lto')),
            ('backend_startup_project', OptionKey('backend_startup_project')),
        ]

        for raw, expected in cases:
            with self.subTest(raw):
                self.assertEqual(OptionKey.from_string(raw), expected)

    def test_env2mfile_deb(self) -> None:
        MachineInfo = mesonbuild.scripts.env2mfile.MachineInfo
        to_machine_info = mesonbuild.scripts.env2mfile.dpkg_architecture_to_machine_info

        # For testing purposes, behave as though all cross-programs
        # exist in /usr/bin
        def locate_path(program: str) -> T.List[str]:
            if os.path.isabs(program):
                return [program]
            return ['/usr/bin/' + program]

        def expected_compilers(
            gnu_tuple: str,
            gcc_suffix: str = '',
        ) -> T.Dict[str, T.List[str]]:
            return {
                'c': [f'/usr/bin/{gnu_tuple}-gcc{gcc_suffix}'],
                'cpp': [f'/usr/bin/{gnu_tuple}-g++{gcc_suffix}'],
                'objc': [f'/usr/bin/{gnu_tuple}-gobjc{gcc_suffix}'],
                'objcpp': [f'/usr/bin/{gnu_tuple}-gobjc++{gcc_suffix}'],
                'vala': [f'/usr/bin/{gnu_tuple}-valac'],
            }

        def expected_binaries(gnu_tuple: str) -> T.Dict[str, T.List[str]]:
            return {
                'ar': [f'/usr/bin/{gnu_tuple}-ar'],
                'strip': [f'/usr/bin/{gnu_tuple}-strip'],
                'objcopy': [f'/usr/bin/{gnu_tuple}-objcopy'],
                'ld': [f'/usr/bin/{gnu_tuple}-ld'],
                'cmake': ['/usr/bin/cmake'],
                'pkg-config': [f'/usr/bin/{gnu_tuple}-pkg-config'],
                'cups-config': ['/usr/bin/cups-config'],
                'exe_wrapper': [f'/usr/bin/{gnu_tuple}-cross-exe-wrapper'],
                'g-ir-annotation-tool': [f'/usr/bin/{gnu_tuple}-g-ir-annotation-tool'],
                'g-ir-compiler': [f'/usr/bin/{gnu_tuple}-g-ir-compiler'],
                'g-ir-doc-tool': [f'/usr/bin/{gnu_tuple}-g-ir-doc-tool'],
                'g-ir-generate': [f'/usr/bin/{gnu_tuple}-g-ir-generate'],
                'g-ir-inspect': [f'/usr/bin/{gnu_tuple}-g-ir-inspect'],
                'g-ir-scanner': [f'/usr/bin/{gnu_tuple}-g-ir-scanner'],
                'vapigen': [f'/usr/bin/{gnu_tuple}-vapigen'],
            }

        for title, dpkg_arch, gccsuffix, env, expected in [
            (
                # s390x is an example of the common case where the
                # Meson CPU name, the GNU CPU name, the dpkg architecture
                # name and uname -m all agree.
                # (alpha, m68k, ppc64, riscv64, sh4, sparc64 are similar)
                's390x-linux-gnu',
                # Output of `dpkg-architecture -a...`, filtered to
                # only the DEB_HOST_ parts because that's all we use
                textwrap.dedent(
                    '''
                    DEB_HOST_ARCH=s390x
                    DEB_HOST_ARCH_ABI=base
                    DEB_HOST_ARCH_BITS=64
                    DEB_HOST_ARCH_CPU=s390x
                    DEB_HOST_ARCH_ENDIAN=big
                    DEB_HOST_ARCH_LIBC=gnu
                    DEB_HOST_ARCH_OS=linux
                    DEB_HOST_GNU_CPU=s390x
                    DEB_HOST_GNU_SYSTEM=linux-gnu
                    DEB_HOST_GNU_TYPE=s390x-linux-gnu
                    DEB_HOST_MULTIARCH=s390x-linux-gnu
                    '''
                ),
                '',
                {'PATH': '/usr/bin'},
                MachineInfo(
                    compilers=expected_compilers('s390x-linux-gnu'),
                    binaries=expected_binaries('s390x-linux-gnu'),
                    properties={},
                    compile_args={},
                    link_args={},
                    cmake={
                        'CMAKE_C_COMPILER': ['/usr/bin/s390x-linux-gnu-gcc'],
                        'CMAKE_CXX_COMPILER': ['/usr/bin/s390x-linux-gnu-g++'],
                        'CMAKE_SYSTEM_NAME': 'Linux',
                        'CMAKE_SYSTEM_PROCESSOR': 's390x',
                    },
                    system='linux',
                    subsystem='linux',
                    kernel='linux',
                    cpu='s390x',
                    cpu_family='s390x',
                    endian='big',
                ),
            ),
            # Debian amd64 vs. GNU, Meson, etc. x86_64.
            # arm64/aarch64, hppa/parisc, i386/i686/x86, loong64/loongarch64,
            # powerpc/ppc are similar.
            (
                'x86_64-linux-gnu',
                textwrap.dedent(
                    '''
                    DEB_HOST_ARCH=amd64
                    DEB_HOST_ARCH_ABI=base
                    DEB_HOST_ARCH_BITS=64
                    DEB_HOST_ARCH_CPU=amd64
                    DEB_HOST_ARCH_ENDIAN=little
                    DEB_HOST_ARCH_LIBC=gnu
                    DEB_HOST_ARCH_OS=linux
                    DEB_HOST_GNU_CPU=x86_64
                    DEB_HOST_GNU_SYSTEM=linux-gnu
                    DEB_HOST_GNU_TYPE=x86_64-linux-gnu
                    DEB_HOST_MULTIARCH=x86_64-linux-gnu
                    '''
                ),
                '',
                {'PATH': '/usr/bin'},
                MachineInfo(
                    compilers=expected_compilers('x86_64-linux-gnu'),
                    binaries=expected_binaries('x86_64-linux-gnu'),
                    properties={},
                    compile_args={},
                    link_args={},
                    cmake={
                        'CMAKE_C_COMPILER': ['/usr/bin/x86_64-linux-gnu-gcc'],
                        'CMAKE_CXX_COMPILER': ['/usr/bin/x86_64-linux-gnu-g++'],
                        'CMAKE_SYSTEM_NAME': 'Linux',
                        'CMAKE_SYSTEM_PROCESSOR': 'x86_64',
                    },
                    system='linux',
                    subsystem='linux',
                    kernel='linux',
                    cpu='x86_64',
                    cpu_family='x86_64',
                    endian='little',
                ),
            ),
            (
                'arm-linux-gnueabihf with non-default gcc and environment',
                textwrap.dedent(
                    '''
                    DEB_HOST_ARCH=armhf
                    DEB_HOST_ARCH_ABI=eabihf
                    DEB_HOST_ARCH_BITS=32
                    DEB_HOST_ARCH_CPU=arm
                    DEB_HOST_ARCH_ENDIAN=little
                    DEB_HOST_ARCH_LIBC=gnu
                    DEB_HOST_ARCH_OS=linux
                    DEB_HOST_GNU_CPU=arm
                    DEB_HOST_GNU_SYSTEM=linux-gnueabihf
                    DEB_HOST_GNU_TYPE=arm-linux-gnueabihf
                    DEB_HOST_MULTIARCH=arm-linux-gnueabihf
                    '''
                ),
                '-12',
                {
                    'PATH': '/usr/bin',
                    'CPPFLAGS': '-DNDEBUG',
                    'CFLAGS': '-std=c99',
                    'CXXFLAGS': '-std=c++11',
                    'OBJCFLAGS': '-fobjc-exceptions',
                    'OBJCXXFLAGS': '-fobjc-nilcheck',
                    'LDFLAGS': '-Wl,-O1',
                },
                MachineInfo(
                    compilers=expected_compilers('arm-linux-gnueabihf', '-12'),
                    binaries=expected_binaries('arm-linux-gnueabihf'),
                    properties={},
                    compile_args={
                        'c': ['-DNDEBUG', '-std=c99'],
                        'cpp': ['-DNDEBUG', '-std=c++11'],
                        'objc': ['-DNDEBUG', '-fobjc-exceptions'],
                        'objcpp': ['-DNDEBUG', '-fobjc-nilcheck'],
                    },
                    link_args={
                        'c': ['-std=c99', '-Wl,-O1'],
                        'cpp': ['-std=c++11', '-Wl,-O1'],
                        'objc': ['-fobjc-exceptions', '-Wl,-O1'],
                        'objcpp': ['-fobjc-nilcheck', '-Wl,-O1'],
                    },
                    cmake={
                        'CMAKE_C_COMPILER': ['/usr/bin/arm-linux-gnueabihf-gcc-12'],
                        'CMAKE_CXX_COMPILER': ['/usr/bin/arm-linux-gnueabihf-g++-12'],
                        'CMAKE_SYSTEM_NAME': 'Linux',
                        'CMAKE_SYSTEM_PROCESSOR': 'armv7l',
                    },
                    system='linux',
                    subsystem='linux',
                    kernel='linux',
                    # In a native build this would often be armv8l
                    # (the version of the running CPU) but the architecture
                    # baseline in Debian is officially ARMv7
                    cpu='arm7hlf',
                    cpu_family='arm',
                    endian='little',
                ),
            ),
            (
                'special cases for i386 (i686, x86) and Hurd',
                textwrap.dedent(
                    '''
                    DEB_HOST_ARCH=hurd-i386
                    DEB_HOST_ARCH_ABI=base
                    DEB_HOST_ARCH_BITS=32
                    DEB_HOST_ARCH_CPU=i386
                    DEB_HOST_ARCH_ENDIAN=little
                    DEB_HOST_ARCH_LIBC=gnu
                    DEB_HOST_ARCH_OS=hurd
                    DEB_HOST_GNU_CPU=i686
                    DEB_HOST_GNU_SYSTEM=gnu
                    DEB_HOST_GNU_TYPE=i686-gnu
                    DEB_HOST_MULTIARCH=i386-gnu
                    '''
                ),
                '',
                {'PATH': '/usr/bin'},
                MachineInfo(
                    compilers=expected_compilers('i686-gnu'),
                    binaries=expected_binaries('i686-gnu'),
                    properties={},
                    compile_args={},
                    link_args={},
                    cmake={
                        'CMAKE_C_COMPILER': ['/usr/bin/i686-gnu-gcc'],
                        'CMAKE_CXX_COMPILER': ['/usr/bin/i686-gnu-g++'],
                        'CMAKE_SYSTEM_NAME': 'GNU',
                        'CMAKE_SYSTEM_PROCESSOR': 'i686',
                    },
                    system='gnu',
                    subsystem='gnu',
                    kernel='gnu',
                    cpu='i686',
                    cpu_family='x86',
                    endian='little',
                ),
            ),
            (
                'special cases for amd64 (x86_64) and kFreeBSD',
                textwrap.dedent(
                    '''
                    DEB_HOST_ARCH=kfreebsd-amd64
                    DEB_HOST_ARCH_ABI=base
                    DEB_HOST_ARCH_BITS=64
                    DEB_HOST_ARCH_CPU=x86_amd64
                    DEB_HOST_ARCH_ENDIAN=little
                    DEB_HOST_ARCH_LIBC=gnu
                    DEB_HOST_ARCH_OS=kfreebsd
                    DEB_HOST_GNU_CPU=x86_64
                    DEB_HOST_GNU_SYSTEM=kfreebsd-gnu
                    DEB_HOST_GNU_TYPE=x86_64-kfreebsd-gnu
                    DEB_HOST_MULTIARCH=x86_64-kfreebsd-gnu
                    '''
                ),
                '',
                {'PATH': '/usr/bin'},
                MachineInfo(
                    compilers=expected_compilers('x86_64-kfreebsd-gnu'),
                    binaries=expected_binaries('x86_64-kfreebsd-gnu'),
                    properties={},
                    compile_args={},
                    link_args={},
                    cmake={
                        'CMAKE_C_COMPILER': ['/usr/bin/x86_64-kfreebsd-gnu-gcc'],
                        'CMAKE_CXX_COMPILER': ['/usr/bin/x86_64-kfreebsd-gnu-g++'],
                        'CMAKE_SYSTEM_NAME': 'kFreeBSD',
                        'CMAKE_SYSTEM_PROCESSOR': 'x86_64',
                    },
                    system='kfreebsd',
                    subsystem='kfreebsd',
                    kernel='freebsd',
                    cpu='x86_64',
                    cpu_family='x86_64',
                    endian='little',
                ),
            ),
            (
                'special case for mips64el',
                textwrap.dedent(
                    '''
                    DEB_HOST_ARCH=mips64el
                    DEB_HOST_ARCH_ABI=abi64
                    DEB_HOST_ARCH_BITS=64
                    DEB_HOST_ARCH_CPU=mips64el
                    DEB_HOST_ARCH_ENDIAN=little
                    DEB_HOST_ARCH_LIBC=gnu
                    DEB_HOST_ARCH_OS=linux
                    DEB_HOST_GNU_CPU=mips64el
                    DEB_HOST_GNU_SYSTEM=linux-gnuabi64
                    DEB_HOST_GNU_TYPE=mips64el-linux-gnuabi64
                    DEB_HOST_MULTIARCH=mips64el-linux-gnuabi64
                    '''
                ),
                '',
                {'PATH': '/usr/bin'},
                MachineInfo(
                    compilers=expected_compilers('mips64el-linux-gnuabi64'),
                    binaries=expected_binaries('mips64el-linux-gnuabi64'),
                    properties={},
                    compile_args={},
                    link_args={},
                    cmake={
                        'CMAKE_C_COMPILER': ['/usr/bin/mips64el-linux-gnuabi64-gcc'],
                        'CMAKE_CXX_COMPILER': ['/usr/bin/mips64el-linux-gnuabi64-g++'],
                        'CMAKE_SYSTEM_NAME': 'Linux',
                        'CMAKE_SYSTEM_PROCESSOR': 'mips64',
                    },
                    system='linux',
                    subsystem='linux',
                    kernel='linux',
                    cpu='mips64',
                    cpu_family='mips64',
                    endian='little',
                ),
            ),
            (
                'special case for ppc64el',
                textwrap.dedent(
                    '''
                    DEB_HOST_ARCH=ppc64el
                    DEB_HOST_ARCH_ABI=base
                    DEB_HOST_ARCH_BITS=64
                    DEB_HOST_ARCH_CPU=ppc64el
                    DEB_HOST_ARCH_ENDIAN=little
                    DEB_HOST_ARCH_LIBC=gnu
                    DEB_HOST_ARCH_OS=linux
                    DEB_HOST_GNU_CPU=powerpc64le
                    DEB_HOST_GNU_SYSTEM=linux-gnu
                    DEB_HOST_GNU_TYPE=powerpc64le-linux-gnu
                    DEB_HOST_MULTIARCH=powerpc64le-linux-gnu
                    '''
                ),
                '',
                {'PATH': '/usr/bin'},
                MachineInfo(
                    compilers=expected_compilers('powerpc64le-linux-gnu'),
                    binaries=expected_binaries('powerpc64le-linux-gnu'),
                    properties={},
                    compile_args={},
                    link_args={},
                    cmake={
                        'CMAKE_C_COMPILER': ['/usr/bin/powerpc64le-linux-gnu-gcc'],
                        'CMAKE_CXX_COMPILER': ['/usr/bin/powerpc64le-linux-gnu-g++'],
                        'CMAKE_SYSTEM_NAME': 'Linux',
                        'CMAKE_SYSTEM_PROCESSOR': 'ppc64le',
                    },
                    system='linux',
                    subsystem='linux',
                    kernel='linux',
                    # TODO: Currently ppc64, but native builds have ppc64le
                    # https://github.com/mesonbuild/meson/issues/13741
                    cpu='TODO',
                    cpu_family='ppc64',
                    endian='little',
                ),
            ),
        ]:
            with self.subTest(title), \
                    unittest.mock.patch.dict('os.environ', env, clear=True), \
                    unittest.mock.patch('mesonbuild.scripts.env2mfile.locate_path') as mock_locate_path:
                mock_locate_path.side_effect = locate_path
                options = argparse.Namespace()
                options.gccsuffix = gccsuffix
                actual = to_machine_info(dpkg_arch, options)

                if expected.system == 'TODO':
                    print(f'TODO: {title}: system() -> {actual.system}')
                else:
                    self.assertEqual(actual.system, expected.system)

                if expected.subsystem == 'TODO':
                    print(f'TODO: {title}: subsystem() -> {actual.subsystem}')
                else:
                    self.assertEqual(actual.subsystem, expected.subsystem)

                if expected.kernel == 'TODO':
                    print(f'TODO: {title}: kernel() -> {actual.kernel}')
                else:
                    self.assertEqual(actual.kernel, expected.kernel)

                if expected.cpu == 'TODO':
                    print(f'TODO: {title}: cpu() -> {actual.cpu}')
                else:
                    self.assertEqual(actual.cpu, expected.cpu)

                self.assertEqual(actual.cpu_family, expected.cpu_family)
                self.assertEqual(actual.endian, expected.endian)

                self.assertEqual(actual.compilers, expected.compilers)
                self.assertEqual(actual.binaries, expected.binaries)
                self.assertEqual(actual.properties, expected.properties)
                self.assertEqual(actual.compile_args, expected.compile_args)
                self.assertEqual(actual.link_args, expected.link_args)
                self.assertEqual(actual.cmake, expected.cmake)

    def test_cuda_module_nvcc_arch_flags(self):
        def flags(cuda_version, arch_list, detected=None):
            # swallow the mlog warnings emitted for filtered-out archs
            with contextlib.redirect_stdout(io.StringIO()):
                return mesonbuild.modules.cuda.CudaModule._nvcc_arch_flags(cuda_version, arch_list, detected or [])

        # (cuda_version, arch_list, detected, expected gencode flags, expected readable names)
        cases = [
            # baseline; also asserted in "test cases/cuda/3 cudamodule/meson.build"
            ('11.1', '8.6', None, ['-gencode', 'arch=compute_86,code=sm_86'], ['sm_86']),
            # toolkit too old for the arch -> filtered out with a warning
            ('11.0', '8.6', None, [], []),
            # family names only expand to members inside the support window
            ('11.0', 'Ampere', None, ['-gencode', 'arch=compute_80,code=sm_80'], ['sm_80']),
            # 'X.Y(Z.W)+PTX' embeds the PTX of the virtual arch, not the real one
            ('11.1', '8.6(8.0)+PTX', None, ['-gencode', 'arch=compute_80,code=sm_86', '-gencode', 'arch=compute_80,code=compute_80'], ['sm_86', 'compute_80']),
            # a detected GPU newer than the toolkit saturates to the max common arch + PTX
            ('10.2', 'Auto', ['8.0'], ['-gencode', 'arch=compute_75,code=sm_75', '-gencode', 'arch=compute_75,code=compute_75'], ['sm_75', 'compute_75']),
            # sm_21 has no compute_21: both the family and the numeric spelling must fall back to compute_20
            ('8.0', 'Fermi', None, ['-gencode', 'arch=compute_20,code=sm_20', '-gencode', 'arch=compute_20,code=sm_21'], ['sm_20', 'sm_21']),
            ('8.0', '2.1', None, ['-gencode', 'arch=compute_20,code=sm_21'], ['sm_21']),
            # PTX fallbacks go at the end, not interleaved by virtual arch
            ('12.9', '5.0+PTX;8.6', None, ['-gencode', 'arch=compute_50,code=sm_50', '-gencode', 'arch=compute_86,code=sm_86', '-gencode', 'arch=compute_50,code=compute_50'], ['sm_50', 'sm_86', 'compute_50']),
            # numeric (not lexicographic) ordering: 10.x < 12.x
            ('12.9', 'Blackwell', None, ['-gencode', 'arch=compute_100,code=sm_100', '-gencode', 'arch=compute_103,code=sm_103', '-gencode', 'arch=compute_120,code=sm_120', '-gencode', 'arch=compute_121,code=sm_121'], ['sm_100', 'sm_103', 'sm_120', 'sm_121']),
            ('12.9', 'Thor;Hopper(A)', None, ['-gencode', 'arch=compute_90a,code=sm_90a', '-gencode', 'arch=compute_101,code=sm_101'], ['sm_90a', 'sm_101']),
            # different code under different CUDA versions
            ('12.9', 'Thor', None, ['-gencode', 'arch=compute_101,code=sm_101'], ['sm_101']),
            ('13.0', 'Thor', None, ['-gencode', 'arch=compute_110,code=sm_110'], ['sm_110']),
            # family-specific virtual arch pairs forward within its family
            ('12.9', '10.3(10.0f)', None, ['-gencode', 'arch=compute_100f,code=sm_103'], ['sm_103']),
            # architecture-specific archs self-pair
            ('12.0', '9.0a', None, ['-gencode', 'arch=compute_90a,code=sm_90a'], ['sm_90a']),
            # an 'a' code arch may be built from its own plain virtual arch
            ('12.9', '10.0a(10.0)', None, ['-gencode', 'arch=compute_100,code=sm_100a'], ['sm_100a']),
        ]
        for cuda_version, arch_list, detected, expected_flags, expected_readable in cases:
            with self.subTest(cuda_version=cuda_version, arch_list=arch_list, detected=detected):
                actual_flags, actual_readable = flags(cuda_version, arch_list, detected)
                self.assertEqual(actual_flags, expected_flags)
                self.assertEqual(actual_readable, expected_readable)

    def test_cuda_module_nvcc_arch_flags_invalid(self):
        def flags(cuda_version, arch_list):
            with contextlib.redirect_stdout(io.StringIO()):
                return mesonbuild.modules.cuda.CudaModule._nvcc_arch_flags(cuda_version, arch_list, [])

        # (cuda_version, arch_list, expected error message pattern)
        cases = [
            # 'a' archs have no forward compatibility, so embedding their PTX is meaningless
            ('12.0', '9.0a+PTX', 'mutually exclusive'),
            ('12.0', 'Hopper(A)+PTX', 'mutually exclusive'),
            # an 'a' virtual arch can only emit code for exactly itself
            ('12.9', '10.0(10.0a)', 'architecture-specific'),
            # there is no compute_21; the error points at the correct virtual arch
            ('8.0', '2.1(2.1)', r'use 2\.0 instead'),
            # 'f' virtual archs only pair within their own family generation:
            # not Thor (carved out of the 10.x family), not other majors, not backwards
            ('12.9', '10.1(10.0f)', 'family-specific'),
            ('12.9', '12.0(10.0f)', 'family-specific'),
            ('12.9', '10.0(10.3f)', 'family-specific'),
            # an 'f' code arch requires a same-generation virtual arch
            ('12.9', '10.0f(9.0)', 'same-generation'),
            # nvcc: "The same GPU code (`sm_121`) generated for non family-specific
            # and family-specific GPU arch"
            ('12.9', '12.1f;12.1', r'same GPU code sm_121'),
            # ... also when the plain arch comes from a named set expansion
            ('12.9', 'Blackwell;12.1f', r'same GPU code sm_121'),
            # unknown archs
            ('12.9', '99.9', 'Unknown CUDA'),
            ('12.9', '8.6(99.9)', 'Unknown CUDA Virtual'),
            ('12.9', 'NotAnArch', 'Unknown CUDA Architecture Name'),
        ]
        for cuda_version, arch_list, message in cases:
            with self.subTest(cuda_version=cuda_version, arch_list=arch_list):
                with self.assertRaisesRegex(InvalidArguments, message):
                    flags(cuda_version, arch_list)

    def test_depfixer_skips_install_name_tool_on_non_darwin(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            fname = os.path.join(tmpdir, 'libfoo.so')
            with open(fname, 'wb') as f:
                f.write(b'not an elf file')
            with mock.patch('mesonbuild.scripts.depfixer.INSTALL_NAME_TOOL', True), \
                 mock.patch('mesonbuild.scripts.depfixer.fix_darwin') as mock_fix_darwin:
                mesonbuild.scripts.depfixer.fix_rpath(
                    fname, set(), '', '', {}, system='linux', verbose=False)
                mock_fix_darwin.assert_not_called()

    def test_is_lib_filename(self) -> None:
        from mesonbuild.utils.universal import is_lib_filename

        self.assertTrue(is_lib_filename('libfoo.so'))
        self.assertTrue(is_lib_filename('libfoo.so.1.2.3'))
        self.assertTrue(is_lib_filename('libfoo.dylib'))
        self.assertTrue(is_lib_filename('libfoo.a'))
        self.assertTrue(is_lib_filename('foo.dll'))
        self.assertTrue(is_lib_filename('foo.lib'))

        self.assertFalse(is_lib_filename('libfoo.so.txt'))
        self.assertFalse(is_lib_filename('foo.c'))
        self.assertFalse(is_lib_filename('foo.exe'))
