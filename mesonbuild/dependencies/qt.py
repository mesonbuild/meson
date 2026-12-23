# SPDX-License-Identifier: Apache-2.0
# Copyright 2013-2017 The Meson development team
# Copyright © 2021-2025 Intel Corporation

from __future__ import annotations

"""Dependency finders for the Qt framework."""

import abc
import re
import os
import shutil
import typing as T

from .base import DependencyException, DependencyMethods
from .configtool import ConfigToolDependency
from .detect import packages
from .framework import ExtraFrameworkDependency
from .pkgconfig import PkgConfigDependency
from .factory import DependencyFactory
from .. import mlog
from .. import mesonlib
from ..options import OptionKey

if T.TYPE_CHECKING:
    from ..compilers.compilers import Compiler
    from ..envconfig import MachineInfo
    from ..environment import Environment
    from ..dependencies import MissingCompiler
    from .base import DependencyObjectKWs


def _qt_get_private_includes(mod_inc_dir: str, module: str, mod_version: str) -> T.List[str]:
    # usually Qt5 puts private headers in /QT_INSTALL_HEADERS/module/VERSION/module/private
    # except for at least QtWebkit and Enginio where the module version doesn't match Qt version
    # as an example with Qt 5.10.1 on linux you would get:
    # /usr/include/qt5/QtCore/5.10.1/QtCore/private/
    # /usr/include/qt5/QtWidgets/5.10.1/QtWidgets/private/
    # /usr/include/qt5/QtWebKit/5.212.0/QtWebKit/private/

    # on Qt4 when available private folder is directly in module folder
    # like /usr/include/QtCore/private/
    if int(mod_version.split('.')[0]) < 5:
        return []

    private_dir = os.path.join(mod_inc_dir, mod_version)
    return [private_dir, mesonlib.as_posix(private_dir, f'Qt{module}')]


def get_qmake_host_bins(qvars: T.Dict[str, str]) -> str:
    # Prefer QT_HOST_BINS (qt5, correct for cross and native compiling)
    # but fall back to QT_INSTALL_BINS (qt4)
    if 'QT_HOST_BINS' in qvars:
        return qvars['QT_HOST_BINS']
    return qvars['QT_INSTALL_BINS']


def get_qmake_host_libexecs(qvars: T.Dict[str, str]) -> T.Optional[str]:
    if 'QT_HOST_LIBEXECS' in qvars:
        return qvars['QT_HOST_LIBEXECS']
    return qvars.get('QT_INSTALL_LIBEXECS')


def _parse_qt_query(lines: T.Iterable[str]) -> T.Dict[str, str]:
    """Parse the ``KEY:value`` output of ``qmake -query`` or ``qtpaths --query``."""
    qvars: T.Dict[str, str] = {}
    for line in lines:
        line = line.strip()
        if not line or ':' not in line:
            continue
        k, v = line.split(':', 1)
        qvars[k] = v
    return qvars


def _parse_qt_module_pri(path: str, module: str) -> T.Tuple[T.Optional[str], T.List[str]]:
    """Read a mkspecs/modules/qt_lib_<module>.pri file.

    Returns the value of ``QT.<module>.module`` (e.g. ``Qt6Quick``) and the
    modules listed in ``QT.<module>.depends`` and ``QT.<module>.run_depends``.

    note that CMake and QMake slightly disagree on this, qmake uses both
    ``depends`` and ``run_depends`` while cmake uses the equivalent of
    ``depends``. We follow CMake policy here
    """
    module_name: T.Optional[str] = None
    deps: T.List[str] = []
    with open(path, encoding='utf-8') as f:
        for line in f:
            key, sep, value = line.partition('=')
            if not sep:
                continue
            key = key.strip()
            if key == f'QT.{module}.module':
                module_name = value.strip() or None
            elif key == f'QT.{module}.depends':
                deps.extend(value.split())
    return module_name, deps


def _get_modules_lib_suffix(version: str, info: 'MachineInfo', is_debug: bool) -> str:
    """Get the module suffix based on platform and debug type."""
    suffix = ''
    if info.is_windows():
        if is_debug:
            suffix += 'd'
        if version.startswith('4'):
            suffix += '4'
    if info.is_darwin():
        if is_debug:
            suffix += '_debug'
    if mesonlib.version_compare(version, '>= 5.14.0'):
        if info.is_android():
            if info.cpu_family == 'x86':
                suffix += '_x86'
            elif info.cpu_family == 'x86_64':
                suffix += '_x86_64'
            elif info.cpu_family == 'arm':
                suffix += '_armeabi-v7a'
            elif info.cpu_family == 'aarch64':
                suffix += '_arm64-v8a'
            else:
                mlog.warning(f'Android target arch "{info.cpu_family}"" for Qt5 is unknown, '
                             'module detection may not work')
    return suffix


class QtExtraFrameworkDependency(ExtraFrameworkDependency):
    def __init__(self, name: str, env: 'Environment', kwargs: DependencyObjectKWs, qvars: T.Dict[str, str]):
        super().__init__(name, env, kwargs)
        self.mod_name = name[2:]
        self.qt_extra_include_directory = qvars['QT_INSTALL_HEADERS']

    def get_compile_args(self, with_private_headers: bool = False, qt_version: str = "0") -> T.List[str]:
        if self.found():
            mod_inc_dir = os.path.join(self.framework_path, 'Headers')
            args = ['-I' + mod_inc_dir]
            if with_private_headers:
                args += ['-I' + dirname for dirname in _qt_get_private_includes(mod_inc_dir, self.mod_name, qt_version)]
            if self.qt_extra_include_directory:
                args += ['-I' + self.qt_extra_include_directory]
            return args
        return []


class _QtBase(metaclass=mesonlib.SimpleABC):

    """Mixin class for shared components between PkgConfig and Qmake."""

    link_args: T.List[str]
    clib_compiler: T.Union['MissingCompiler', 'Compiler']
    env: 'Environment'
    bindir: T.Optional[str] = None
    libexecdir: T.Optional[str] = None
    version: str

    # Computed on demand
    _qt_query: T.Optional[T.Dict[str, str]] = None
    _qt_query_done: bool = False
    _qml_foreign_metatypes: T.Optional[T.List[str]] = None

    def __init__(self, name: str, kwargs: DependencyObjectKWs):
        self.name = name
        self.qtname = name.capitalize()
        self.qtver = name[-1]
        if self.qtver == "4":
            self.qtpkgname = 'Qt'
        else:
            self.qtpkgname = self.qtname

        self.private_headers = kwargs.get('private_headers', False)

        self.requested_modules = kwargs.get('modules', [])
        if not self.requested_modules:
            raise DependencyException('No ' + self.qtname + '  modules specified.')

        self.qtmain = kwargs.get('main', False)
        if not isinstance(self.qtmain, bool):
            raise DependencyException('"main" argument must be a boolean')

    def _link_with_qt_winmain(self, is_debug: bool, libdir: T.Union[str, T.List[str]]) -> bool:
        libdir = mesonlib.listify(libdir)  # TODO: shouldn't be necessary
        base_name = self.get_qt_winmain_base_name(is_debug)
        qt_winmain = self.clib_compiler.find_library(base_name, libdir)
        if qt_winmain:
            self.link_args.append(qt_winmain[0])
            return True
        return False

    def get_qt_winmain_base_name(self, is_debug: bool) -> str:
        return 'qtmaind' if is_debug else 'qtmain'

    def get_exe_args(self, compiler: 'Compiler') -> T.List[str]:
        # Originally this was -fPIE but nowadays the default
        # for upstream and distros seems to be -reduce-relocations
        # which requires -fPIC. This may cause a performance
        # penalty when using self-built Qt or on platforms
        # where -fPIC is not required. If this is an issue
        # for you, patches are welcome.
        return compiler.get_pic_args()

    def log_details(self) -> str:
        return f'modules: {", ".join(sorted(self.requested_modules))}'

    def _get_common_defines(self) -> T.List[str]:
        is_debug = self.env.coredata.optstore.get_value_for('debug')
        return ['-DQT_DEBUG' if is_debug else '-DQT_NO_DEBUG']

    def _links_with_debug_qt(self) -> bool:
        # Use the buildtype by default, but look at the b_vscrt option if the
        # compiler supports it.
        is_debug = self.env.coredata.optstore.get_value_for('buildtype') == 'debug'
        if OptionKey('b_vscrt') in self.env.coredata.optstore:
            if self.env.coredata.optstore.get_value_for('b_vscrt') in {'mdd', 'mtd'}:
                is_debug = True
        return is_debug

    @abc.abstractmethod
    def _query_qt_paths(self) -> T.Optional[T.Dict[str, str]]:
        """Query the Qt installation paths (QT_INSTALL_ARCHDATA, ...).

        Implemented by the subclasses, returns None if not available.
        """

    def get_qt_query(self) -> T.Optional[T.Dict[str, str]]:
        """Return the ``qmake -query`` / ``qtpaths --query`` variables.

        This is computed on first use only, as it may require running a
        program, and cached afterwards.
        """
        if not self._qt_query_done:
            self._qt_query = self._query_qt_paths()
            self._qt_query_done = True
        return self._qt_query

    def get_qml_foreign_metatypes(self) -> T.List[str]:
        """Return the metatypes.json files of the requested Qt modules and of
        all the Qt modules they depend on.

        These files are passed to qmltyperegistrar with --foreign-types, so
        that it can resolve types provided by Qt (QQuickItem, QSize, ...).
        """
        if self._qml_foreign_metatypes is None:
            self._qml_foreign_metatypes = self._find_qml_foreign_metatypes()
        return self._qml_foreign_metatypes

    def _find_qml_foreign_metatypes(self) -> T.List[str]:
        qvars = self.get_qt_query()
        if qvars is None:
            mlog.warning(f'Could not query the {self.qtname} installation paths (qtpaths not found), '
                         'QML type registration will not have access to the types provided by Qt.',
                         once=True)
            return []

        def existing_dirs(keys: T.List[str], subdir: str) -> T.List[str]:
            dirs: T.List[str] = []
            for key in keys:
                if qvars.get(key):
                    d = os.path.join(qvars[key], subdir)
                    if d not in dirs and os.path.isdir(d):
                        dirs.append(d)
            return dirs

        # target modules first, then the host ones
        pri_dirs = existing_dirs(['QT_INSTALL_ARCHDATA', 'QT_HOST_DATA'], os.path.join('mkspecs', 'modules'))
        # QT_INSTALL_LIBS is used by Qt < 6.5
        metatypes_dirs = existing_dirs(['QT_INSTALL_ARCHDATA', 'QT_INSTALL_LIBS'], 'metatypes')

        # Walk the module dependencies like qmake's qmltypes.prf does.
        module_names: T.List[str] = []
        seen: T.Set[str] = set()
        todo = [m.lower() for m in self.requested_modules]
        while todo:
            mod = todo.pop(0)
            if mod.endswith('_private'):
                mod = mod[:-len('_private')]
            if mod in seen:
                continue
            seen.add(mod)
            pri = next((p for p in (os.path.join(d, f'qt_lib_{mod}.pri') for d in pri_dirs)
                        if os.path.isfile(p)), None)
            if pri is None:
                mlog.debug(f'Could not find qt_lib_{mod}.pri, assuming no dependencies')
                module_names.append(f'{self.qtpkgname}{mod}'.lower())
                continue
            module_name, deps = _parse_qt_module_pri(pri, mod)
            module_name = (module_name or f'{self.qtpkgname}{mod}').lower()
            # when build as a framework (macOS), the module is named after
            # the framework (QtCore) while the metatype always uses the cmake target name
            # (qt6core_metatypes.json).
            if module_name.startswith('qt') and not module_name.startswith(self.qtpkgname.lower()):
                module_name = self.qtpkgname.lower() + module_name[len('qt'):]
            module_names.append(module_name)
            todo.extend(deps)

        # Qt >= 6.10 installs qt6<module>_metatypes.json, older Qt 6 inserts
        # the CMake build type: qt6<module>_<build_type>_metatypes.json.
        # Prefer the build type matching ours as qmake does.
        # theoritically, the android ABI may be part of the name, though this seems to
        # be only the case with older Qt versions (< 6), qml_modules are only supported
        # in meson for Qt >= 6.2
        build_types = ['minsizerel', 'release', 'relwithdebinfo', 'debug']
        if self._links_with_debug_qt():
            build_types.reverse()
        suffixes = ['_metatypes.json'] + [f'_{bt}_metatypes.json' for bt in build_types]

        found: T.List[str] = []
        missing: T.List[str] = []
        for name in module_names:
            path = next((p for p in (os.path.join(d, f'{name}{suffix}')
                                     for d in metatypes_dirs for suffix in suffixes)
                         if os.path.isfile(p)), None)
            if path is None:
                missing.append(name)
            else:
                found.append(path)

        if not found:
            mlog.warning(f'Could not find any {self.qtname} metatypes file (searched in: {", ".join(metatypes_dirs) or "none"}), '
                         'QML type registration will not have access to the types provided by Qt.',
                         once=True)
        elif missing:
            mlog.debug(f'No metatypes file found for Qt modules: {", ".join(missing)}')
        return found

class QtPkgConfigDependency(_QtBase, PkgConfigDependency):

    """Specialization of the PkgConfigDependency for Qt."""

    def __init__(self, name: str, env: 'Environment', kwargs: DependencyObjectKWs):
        _QtBase.__init__(self, name, kwargs)

        # Always use QtCore as the "main" dependency, since it has the extra
        # pkg-config variables that a user would expect to get. If "Core" is
        # not a requested module, delete the compile and link arguments to
        # avoid linking with something they didn't ask for
        PkgConfigDependency.__init__(self, self.qtpkgname + 'Core', env, kwargs)
        if 'Core' not in self.requested_modules:
            self.compile_args = []
            self.link_args = []

        for m in self.requested_modules:
            mod = PkgConfigDependency(self.qtpkgname + m, self.env, kwargs)
            if not mod.found():
                self.is_found = False
                return
            if self.private_headers:
                # fd.o pkg-config does not apply PKG_CONFIG_SYSROOT_DIR to variables.
                qt_inc_dir = mod.get_variable(pkgconfig='includedir')
                qt_inc_dir = self.env.get_sys_root_path(self.for_machine, qt_inc_dir)
                mod_private_dir = os.path.join(qt_inc_dir, 'Qt' + m)
                if not os.path.isdir(os.path.join(mod_private_dir, mod.version)):
                    if self.env.machines[self.for_machine].is_darwin():
                        # On macOS Qt is conventionally shipped as a framework
                        # (e.g. Homebrew's qt@6). pkg-config 'includedir' is
                        # just the prefix include dir and contains no Qt
                        # headers; both public and private headers live under
                        # <libdir>/Qt<Module>.framework/Headers.
                        libdir = mod.get_variable(pkgconfig='libdir', default_value='')
                        libdir = self.env.get_sys_root_path(self.for_machine, libdir)
                        framework_inc = os.path.join(libdir, f'Qt{m}.framework', 'Headers')
                        if libdir and os.path.isdir(framework_inc):
                            mod_private_dir = framework_inc
                    if not os.path.isdir(mod_private_dir):
                        # At least some versions of homebrew don't seem to set this
                        # up correctly. /usr/local/opt/qt/include/Qt + m_name is a
                        # symlink to /usr/local/opt/qt/include, but the pkg-config
                        # file points to /usr/local/Cellar/qt/x.y.z/Headers/, and
                        # the Qt + m_name there is not a symlink, it's a file
                        mod_private_dir = qt_inc_dir
                mod_private_inc = _qt_get_private_includes(mod_private_dir, m, mod.version)
                for directory in mod_private_inc:
                    mod.compile_args.append('-I' + directory)
            self._add_sub_dependency([lambda: mod])

        if self.env.machines[self.for_machine].is_windows() and self.qtmain:
            # Check if we link with debug binaries
            debug_lib_name = self.qtpkgname + 'Core' + _get_modules_lib_suffix(self.version, self.env.machines[self.for_machine], True)
            is_debug = False
            for arg in self.get_link_args():
                if arg == f'-l{debug_lib_name}' or arg.endswith(f'{debug_lib_name}.lib') or arg.endswith(f'{debug_lib_name}.a'):
                    is_debug = True
                    break
            libdir = self.get_variable(pkgconfig='libdir')
            if not self._link_with_qt_winmain(is_debug, libdir):
                self.is_found = False
                return

        self.bindir = self.get_pkgconfig_host_bins(self)
        if not self.bindir:
            # If exec_prefix is not defined, the pkg-config file is broken
            prefix = self.get_variable(pkgconfig='exec_prefix')
            if prefix:
                self.bindir = os.path.join(prefix, 'bin')

        self.libexecdir = self.get_pkgconfig_host_libexecs(self)

        self.compile_args += self._get_common_defines()

    @staticmethod
    @abc.abstractmethod
    def get_pkgconfig_host_bins(core: PkgConfigDependency) -> T.Optional[str]:
        pass

    @staticmethod
    @abc.abstractmethod
    def get_pkgconfig_host_libexecs(core: PkgConfigDependency) -> T.Optional[str]:
        pass

    @abc.abstractmethod
    def get_private_includes(self, mod_inc_dir: str, module: str) -> T.List[str]:
        pass

    def _query_qt_paths(self) -> T.Optional[T.Dict[str, str]]:
        # qt .pc files don't provide all informations regarding its installation layout
        # we try here to extract missing informations from qtpath output

        names = [f'qtpaths{self.qtver}', f'qtpaths-qt{self.qtver}', 'qtpaths']
        candidates: T.List[str] = []
        for d in (self.bindir, self.libexecdir):
            if d:
                candidates.extend(os.path.join(d, n) for n in names)
        candidates.extend(names)

        tried: T.Set[str] = set()
        for candidate in candidates:
            exe = shutil.which(candidate)
            if exe is None or exe in tried:
                continue
            tried.add(exe)
            try:
                p, out, _ = mesonlib.Popen_safe([exe, '--query'])
            except OSError as e:
                mlog.debug(f'Could not run {exe}: {e}')
                continue
            if p.returncode != 0:
                continue
            qvars = _parse_qt_query(out.splitlines())

            # ensure that we are not using an unrelated installation
            qt_version = qvars.get('QT_VERSION')
            if qt_version != self.version:
                mlog.debug(f'Ignoring {exe}: it reports Qt {qt_version}, expected {self.version}')
                continue
            mlog.debug(f'Using {exe} to query the Qt installation paths')
            return qvars
        return None

    def log_info(self) -> str:
        return 'pkg-config'


class QmakeQtDependency(_QtBase, ConfigToolDependency):

    """Find Qt using Qmake as a config-tool."""

    version: str
    version_arg = '-v'
    _qmake_qvars: T.Optional[T.Dict[str, str]] = None

    def __init__(self, name: str, env: 'Environment', kwargs: DependencyObjectKWs):
        _QtBase.__init__(self, name, kwargs)
        self.tool_name = f'qmake{self.qtver}'
        self.tools = [f'qmake{self.qtver}', f'qmake-{self.name}', 'qmake']

        # Add additional constraints that the Qt version is met, but preserve
        # any version requirements the user has set as well. For example, if Qt5
        # is requested, add "">= 5, < 6", but if the user has ">= 5.6", don't
        # lose that.
        kwargs = kwargs.copy()
        _vers = kwargs.get('version', [])
        _vers.extend([f'>= {self.qtver}', f'< {int(self.qtver) + 1}'])
        kwargs['version'] = _vers

        ConfigToolDependency.__init__(self, name, env, kwargs)
        if not self.found():
            return

        self.compile_args += self._get_common_defines()

        # Query library path, header path, and binary path
        stdo = self.get_config_value(['-query'], 'args')
        qvars = _parse_qt_query(stdo)
        self._qmake_qvars = qvars
        # Qt on macOS uses a framework, but Qt for iOS/tvOS does not
        xspec = qvars.get('QMAKE_XSPEC', '')
        if self.env.machines.host.is_darwin() and not any(s in xspec for s in ['ios', 'tvos']):
            mlog.debug("Building for macOS, looking for framework")
            if self._framework_detect(qvars, self.requested_modules, kwargs):
                return
            # Sometimes Qt is built not as a framework (for instance, when using conan pkg manager)
            # skip and fall back to normal procedure then
            mlog.debug("Building for macOS, couldn't find framework, falling back to library search")
        incdir = qvars['QT_INSTALL_HEADERS']
        self.compile_args.append('-I' + incdir)
        libdir = qvars['QT_INSTALL_LIBS']
        # Used by qt.compilers_detect()
        self.bindir = get_qmake_host_bins(qvars)
        self.libexecdir = get_qmake_host_libexecs(qvars)

        is_debug = self._links_with_debug_qt()
        modules_lib_suffix = _get_modules_lib_suffix(self.version, self.env.machines[self.for_machine], is_debug)

        for module in self.requested_modules:
            mincdir = mesonlib.as_posix(incdir, f'Qt{module}')
            self.compile_args.append('-I' + mincdir)

            if module == 'QuickTest':
                define_base = 'QMLTEST'
            elif module == 'Test':
                define_base = 'TESTLIB'
            else:
                define_base = module.upper()
            self.compile_args.append(f'-DQT_{define_base}_LIB')

            if self.private_headers:
                priv_inc = self.get_private_includes(mincdir, module)
                for directory in priv_inc:
                    self.compile_args.append('-I' + directory)
            libfiles = self.clib_compiler.find_library(
                self.qtpkgname + module + modules_lib_suffix,
                mesonlib.listify(libdir)) # TODO: shouldn't be necessary
            if libfiles:
                libfile = libfiles[0]
            else:
                mlog.log("Could not find:", module,
                         self.qtpkgname + module + modules_lib_suffix,
                         'in', libdir)
                self.is_found = False
                break
            self.link_args.append(libfile)

        if self.env.machines[self.for_machine].is_windows() and self.qtmain:
            if not self._link_with_qt_winmain(is_debug, libdir):
                self.is_found = False

    def _sanitize_version(self, version: str) -> str:
        m = re.search(rf'({self.qtver}(\.\d+)+)', version)
        if m:
            return m.group(0).rstrip('.')
        return version

    def get_variable_args(self, variable_name: str) -> T.List[str]:
        return ['-query', f'{variable_name}']

    def _query_qt_paths(self) -> T.Optional[T.Dict[str, str]]:
        return self._qmake_qvars

    @abc.abstractmethod
    def get_private_includes(self, mod_inc_dir: str, module: str) -> T.List[str]:
        pass

    def _framework_detect(self, qvars: T.Dict[str, str], modules: T.List[str], kwargs: DependencyObjectKWs) -> bool:
        libdir = qvars['QT_INSTALL_LIBS']

        # ExtraFrameworkDependency doesn't support any methods
        fw_kwargs = kwargs.copy()
        fw_kwargs.pop('method')
        fw_kwargs['paths'] = [libdir]
        fw_kwargs['language'] = self.language

        for m in modules:
            fname = 'Qt' + m
            mlog.debug('Looking for qt framework ' + fname)
            fwdep = QtExtraFrameworkDependency(fname, self.env, fw_kwargs, qvars)
            if fwdep.found():
                self.compile_args.append('-F' + libdir)
                self.compile_args += fwdep.get_compile_args(with_private_headers=self.private_headers,
                                                            qt_version=self.version)
                self.link_args += fwdep.get_link_args()
            else:
                return False
        # Used by self.compilers_detect()
        self.bindir = get_qmake_host_bins(qvars)
        self.libexecdir = get_qmake_host_libexecs(qvars)
        return True

    def log_info(self) -> str:
        return 'qmake'


class Qt6WinMainMixin:

    def get_qt_winmain_base_name(self, is_debug: bool) -> str:
        return 'Qt6EntryPointd' if is_debug else 'Qt6EntryPoint'


class Qt4ConfigToolDependency(QmakeQtDependency):

    def get_private_includes(self, mod_inc_dir: str, module: str) -> T.List[str]:
        return []


class Qt5ConfigToolDependency(QmakeQtDependency):

    def get_private_includes(self, mod_inc_dir: str, module: str) -> T.List[str]:
        return _qt_get_private_includes(mod_inc_dir, module, self.version)


class Qt6ConfigToolDependency(Qt6WinMainMixin, QmakeQtDependency):

    def get_private_includes(self, mod_inc_dir: str, module: str) -> T.List[str]:
        return _qt_get_private_includes(mod_inc_dir, module, self.version)


class Qt4PkgConfigDependency(QtPkgConfigDependency):

    @staticmethod
    def get_pkgconfig_host_bins(core: PkgConfigDependency) -> T.Optional[str]:
        # Only return one bins dir, because the tools are generally all in one
        # directory for Qt4, in Qt5, they must all be in one directory. Return
        # the first one found among the bin variables, in case one tool is not
        # configured to be built.
        applications = ['moc', 'uic', 'rcc', 'lupdate', 'lrelease']
        for application in applications:
            try:
                return os.path.dirname(core.get_variable(pkgconfig=f'{application}_location'))
            except mesonlib.MesonException:
                pass
        return None

    def get_private_includes(self, mod_inc_dir: str, module: str) -> T.List[str]:
        return []

    @staticmethod
    def get_pkgconfig_host_libexecs(core: PkgConfigDependency) -> str:
        return None


class Qt5PkgConfigDependency(QtPkgConfigDependency):

    @staticmethod
    def get_pkgconfig_host_bins(core: PkgConfigDependency) -> str:
        return core.get_variable(pkgconfig='host_bins')

    @staticmethod
    def get_pkgconfig_host_libexecs(core: PkgConfigDependency) -> str:
        return None

    def get_private_includes(self, mod_inc_dir: str, module: str) -> T.List[str]:
        return _qt_get_private_includes(mod_inc_dir, module, self.version)


class Qt6PkgConfigDependency(Qt6WinMainMixin, QtPkgConfigDependency):

    def __init__(self, name: str, env: 'Environment', kwargs: DependencyObjectKWs):
        super().__init__(name, env, kwargs)
        if not self.libexecdir:
            mlog.debug(f'detected Qt6 {self.version} pkg-config dependency does not '
                       'have proper tools support, ignoring')
            self.is_found = False

    @staticmethod
    def get_pkgconfig_host_bins(core: PkgConfigDependency) -> str:
        return core.get_variable(pkgconfig='bindir')

    @staticmethod
    def get_pkgconfig_host_libexecs(core: PkgConfigDependency) -> str:
        # Qt6 pkg-config for Qt defines libexecdir from 6.3+
        return core.get_variable(pkgconfig='libexecdir')

    def get_private_includes(self, mod_inc_dir: str, module: str) -> T.List[str]:
        return _qt_get_private_includes(mod_inc_dir, module, self.version)


packages['qt4'] = qt4_factory = DependencyFactory(
    'qt4',
    [DependencyMethods.PKGCONFIG, DependencyMethods.CONFIG_TOOL],
    pkgconfig=Qt4PkgConfigDependency,
    configtool=Qt4ConfigToolDependency,
)

packages['qt5'] = qt5_factory = DependencyFactory(
    'qt5',
    [DependencyMethods.PKGCONFIG, DependencyMethods.CONFIG_TOOL],
    pkgconfig=Qt5PkgConfigDependency,
    configtool=Qt5ConfigToolDependency,
)

packages['qt6'] = qt6_factory = DependencyFactory(
    'qt6',
    [DependencyMethods.PKGCONFIG, DependencyMethods.CONFIG_TOOL],
    pkgconfig=Qt6PkgConfigDependency,
    configtool=Qt6ConfigToolDependency,
)
