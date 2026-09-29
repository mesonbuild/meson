# SPDX-License-Identifier: Apache-2.0
# Copyright © 2022-2024 Intel Corporation

"""Interpreter for converting Cargo Toml definitions to Meson AST

There are some notable limits here. We don't even try to convert something with
a build.rs: there's so few limits on what Cargo allows a build.rs (basically
none), and no good way for us to convert them. In that case, an actual meson
port will be required.
"""

from __future__ import annotations
import dataclasses
import functools
import itertools
import os
import pathlib
import collections
import urllib.parse
import typing as T
from pathlib import PurePath

from . import builder, version
from .cfg import eval_cfg
from .toml import load_toml
from .manifest import (
    Manifest, CargoLock, CargoLockPackage, Workspace, fixup_meson_varname,
    DependencyKind,
)
from ..mesonlib import (
    as_posix, is_parent_path, late_property, lazy_property, MesonException,
    MachineChoice, PerMachine, unique_list, SubProject,
)
from .. import coredata, mlog
from ..options import OptionKey
from ..wrap.wrap import PackageDefinition, WrapType

if T.TYPE_CHECKING:
    from . import raw
    from .. import mparser
    from typing_extensions import Literal

    from .manifest import Dependency, Profile
    from ..environment import Environment
    from ..compilers.rust import RustCompiler
    from ..options import ElementaryOptionValues

    RUST_ABI = Literal['rust', 'c', 'proc-macro']

def _dependency_name(package_name: str, api: str, suffix: str = '-rs') -> str:
    basename = package_name[:-len(suffix)] if suffix and package_name.endswith(suffix) else package_name
    return f'{basename}-{api}{suffix}'


def _extra_args_varname() -> str:
    return 'extra_args'


def _extra_deps_varname() -> str:
    return 'extra_deps'


@dataclasses.dataclass
class PackageConfiguration:
    """Configuration for a package during dependency resolution."""
    for_machine: MachineChoice
    # Dependency tables of the package, with the [target.*] sections that apply
    # to this machine merged in.
    dependencies: T.Dict[DependencyKind, T.Dict[str, Dependency]] = \
        dataclasses.field(default_factory=dict)
    dependency_kinds: T.List[DependencyKind] = dataclasses.field(default_factory=list)
    features: T.Set[str] = dataclasses.field(default_factory=set)
    required_deps: T.Dict[DependencyKind, T.Set[str]] = \
        dataclasses.field(default_factory=lambda: collections.defaultdict(set))
    optional_deps_features: T.Dict[str, T.Set[str]] = dataclasses.field(default_factory=lambda: collections.defaultdict(set))
    # Cache of resolved dependency packages
    dep_packages: T.Dict[PackageKey, PackageState] = dataclasses.field(default_factory=dict)

    def get_features_args(self) -> T.List[str]:
        """Get feature configuration arguments."""
        args: T.List[str] = []
        for feature in sorted(self.features):
            args.extend(['--cfg', f'feature="{feature}"'])
        return args

    def iter_dependencies(self, kinds: T.Iterable[DependencyKind] = DependencyKind) -> \
            T.Iterator[T.Tuple[DependencyKind, str, Dependency]]:
        for kind in kinds:
            if kind not in self.dependencies:
                continue
            for name, dep in self.dependencies[kind].items():
                yield kind, name, dep

    def iter_required_dependencies(self, kinds: T.Iterable[DependencyKind] = DependencyKind) -> \
            T.Iterator[T.Tuple[DependencyKind, str, Dependency]]:
        for kind in kinds:
            if kind not in self.required_deps:
                continue
            for name in sorted(self.required_deps[kind]):
                yield kind, name, self.dependencies[kind][name]

    def get_dependency_map(self, kinds: T.Sequence[DependencyKind] = (DependencyKind.NORMAL,)) -> T.Dict[str, str]:
        """Get the rust dependency mapping for the given kinds of dependency."""
        dependency_map: T.Dict[str, str] = {}
        # A crate name can only mean one thing within a single target, even if
        # it is listed in more than one dependency table.
        crate_packages: T.Dict[str, str] = {}
        for _, name, dep in self.iter_required_dependencies(kinds):
            dep_key = PackageKey(dep.package, dep.api)
            dep_pkg = self.dep_packages[dep_key]
            dep_lib_name = dep_pkg.library_name(self.for_machine)
            dep_crate_name = name if name != dep.package else dep_pkg.manifest.lib.name
            previous = crate_packages.setdefault(dep_crate_name, dep_lib_name)
            if previous != dep_lib_name:
                raise MesonException(f'crate "{dep_crate_name}" resolves to both '
                                     f'"{previous}" and "{dep_lib_name}"')
            previous_crate = dependency_map.setdefault(dep_lib_name, dep_crate_name)
            if previous_crate != dep_crate_name:
                raise MesonException(f'"{dep_lib_name}" is renamed to both '
                                     f'"{previous_crate}" and "{dep_crate_name}"')
        return dependency_map


@dataclasses.dataclass
class PackageState:
    manifest: Manifest
    ws_subdir: str
    ws_member: str
    downloaded: bool = False
    # True if built as a dependency, False if the package is a member of a
    # workspace that provided the Cargo.lock file used by Meson.
    is_dependency: bool = False
    # Per-machine configuration state
    cfg: PerMachine[T.Optional[PackageConfiguration]] = dataclasses.field(
        default_factory=lambda: PerMachine(None, None)
    )
    # Subproject name as known to the wrap resolver (may differ from the
    # meson dep name for git sources, where the wrap is named after the
    # git directory rather than the crate name + api version).
    subproject_name: T.Optional[str] = None

    @lazy_property
    def path(self) -> str:
        return as_posix(self.ws_subdir, self.ws_member)

    def library_name(self, machine: MachineChoice = MachineChoice.HOST, lib_type: RUST_ABI = 'rust') -> str:
        # Add the API version to the library name to avoid conflicts when multiple
        # versions of the same crate are used. The Ninja backend removed everything
        # after the + to form the crate name.
        name = fixup_meson_varname(self.manifest.package.name)
        suffix = '+build' if machine == MachineChoice.BUILD else ''
        if lib_type == 'c':
            return name
        return f'{name}+{self.manifest.package.api.replace(".", "_")}{suffix}'

    def has_both_machines(self) -> bool:
        return bool(self.cfg.host and self.cfg.build)

    def get_env_dict(self, environment: Environment, subdir: str, build_subdir: str) -> T.Dict[str, str]:
        """Get environment variables for this package."""
        # Common variables for build.rs and crates
        # https://doc.rust-lang.org/cargo/reference/environment-variables.html
        # OUT_DIR is the directory where build.rs generate files. In our case,
        # it's the directory where meson/meson.build places generated files.
        out_dir = os.path.join(environment.build_dir, build_subdir, 'meson')
        os.makedirs(out_dir, exist_ok=True)
        version_arr = self.manifest.package.version.split('.')
        version_arr += [''] * (4 - len(version_arr))

        return {
            'OUT_DIR': out_dir,
            'CARGO_MANIFEST_DIR': os.path.join(environment.source_dir, subdir),
            'CARGO_MANIFEST_PATH': os.path.join(environment.source_dir, subdir, 'Cargo.toml'),
            'CARGO_PKG_VERSION': self.manifest.package.version,
            'CARGO_PKG_VERSION_MAJOR': version_arr[0],
            'CARGO_PKG_VERSION_MINOR': version_arr[1],
            'CARGO_PKG_VERSION_PATCH': version_arr[2],
            'CARGO_PKG_VERSION_PRE': version_arr[3],
            'CARGO_PKG_AUTHORS': ','.join(self.manifest.package.authors),
            'CARGO_PKG_NAME': self.manifest.package.name,
            # FIXME: description can contain newlines which breaks ninja.
            #'CARGO_PKG_DESCRIPTION': self.manifest.package.description or '',
            'CARGO_PKG_HOMEPAGE': self.manifest.package.homepage or '',
            'CARGO_PKG_REPOSITORY': self.manifest.package.repository or '',
            'CARGO_PKG_LICENSE': self.manifest.package.license or '',
            'CARGO_PKG_LICENSE_FILE': self.manifest.package.license_file or '',
            'CARGO_PKG_RUST_VERSION': self.manifest.package.rust_version or '',
            'CARGO_PKG_README': self.manifest.package.readme or '',
            'CARGO_CRATE_NAME': fixup_meson_varname(self.manifest.package.name),
        }

    def get_lint_args(self, rustc: RustCompiler) -> T.List[str]:
        """Get lint arguments for this package."""
        args: T.List[str] = []
        has_check_cfg = rustc.has_check_cfg

        for lint in self.manifest.lints:
            args.extend(lint.to_arguments(has_check_cfg))

        if has_check_cfg:
            args.extend(['--check-cfg', 'cfg(docsrs)',
                         '--check-cfg', 'cfg(test)'])
            for feature in self.manifest.features:
                if feature != 'default':
                    args.append('--check-cfg')
                    args.append(f'cfg(feature,values("{feature}"))')
            for name in self.manifest.system_dependencies:
                args.append('--check-cfg')
                args.append(f'cfg(system_deps_have_{fixup_meson_varname(name)})')

        return args

    def get_rustc_args(self, environment: Environment, subdir: str, machine: MachineChoice) -> T.List[str]:
        """Get rustc arguments for this package."""
        rustc = T.cast('RustCompiler', environment.coredata.compilers[machine]['rust'])
        cfg = self.cfg[machine]

        args: T.List[str] = []
        args.extend(self.get_lint_args(rustc))
        args.extend(cfg.get_features_args())
        return args

    def supported_abis(self) -> T.Set[RUST_ABI]:
        """Return which ABIs are exposed by the package's crate_types."""
        crate_types = self.manifest.lib.crate_type
        abis: T.Set[RUST_ABI] = set()
        if any(ct in {'lib', 'rlib', 'dylib'} for ct in crate_types):
            abis.add('rust')
        if any(ct in {'staticlib', 'cdylib'} for ct in crate_types):
            abis.add('c')
        if 'proc-macro' in crate_types:
            abis.add('proc-macro')
        return abis

    def get_subproject_name(self) -> SubProject:
        if self.subproject_name is not None:
            return SubProject(self.subproject_name)
        dep = _dependency_name(self.manifest.package.name, self.manifest.package.api)
        return SubProject(dep)

    def abi_resolve_default(self, rust_abi: T.Optional[RUST_ABI]) -> RUST_ABI:
        supported_abis = self.supported_abis()
        if rust_abi is None:
            if len(supported_abis) > 1:
                raise MesonException(f'Package {self.manifest.package.name} support more than one ABI')
            return next(iter(supported_abis))
        else:
            if rust_abi not in supported_abis:
                raise MesonException(f'Package {self.manifest.package.name} does not support ABI {rust_abi}')
            return rust_abi

    def abi_has_shared(self, rust_abi: RUST_ABI) -> bool:
        if rust_abi == 'proc-macro':
            return True
        return ('cdylib' if rust_abi == 'c' else 'dylib') in self.manifest.lib.crate_type

    def abi_has_static(self, rust_abi: RUST_ABI) -> bool:
        if rust_abi == 'proc-macro':
            return False
        crate_type = self.manifest.lib.crate_type
        if rust_abi == 'c':
            return 'staticlib' in crate_type
        return 'lib' in crate_type or 'rlib' in crate_type

    def get_dependency_name(self, rust_abi: T.Optional[RUST_ABI]) -> str:
        """Get the dependency name for a package with the given ABI."""
        rust_abi = self.abi_resolve_default(rust_abi)
        package_name = self.manifest.package.name
        api = self.manifest.package.api

        if rust_abi in {'rust', 'proc-macro'}:
            return _dependency_name(package_name, api)
        elif rust_abi == 'c':
            return _dependency_name(package_name, api, '')
        else:
            raise MesonException(f'Unknown rust_abi: {rust_abi}')

    def get_rust_dependency_name(self) -> str:
        """Get the dependency name for a package with the rust or proc-macro ABI."""
        supported_abis = self.supported_abis()
        package_name = self.manifest.package.name
        if 'rust' in supported_abis or 'proc-macro' in supported_abis:
            return _dependency_name(package_name, self.manifest.package.api)
        raise MesonException(f'Package {package_name} does not support rust or proc-macro ABI')

@dataclasses.dataclass(frozen=True)
class PackageKey:
    package_name: str
    api: str


@dataclasses.dataclass
class WorkspaceState:
    workspace: Workspace
    source_dir: str
    subdir: str
    subproject: SubProject
    downloaded: bool = False
    is_dependency: bool = False
    # member path -> PackageState, for all members of this workspace
    packages: T.Dict[str, PackageState] = dataclasses.field(default_factory=dict)
    # package name to member path, for all members of this workspace
    packages_to_member: T.Dict[str, str] = dataclasses.field(default_factory=dict)
    # member paths that are required to be built
    required_members: T.List[str] = dataclasses.field(default_factory=list)
    # dictionary of members that are the root of feature/dependency resolution,
    # as pairs of member path and the machines it has to be built for
    entry_points: T.Dict[str, T.Set[MachineChoice]] = dataclasses.field(default_factory=dict)


class Interpreter:
    _features: T.Optional[T.List[str]] = None
    root_workspace: late_property[WorkspaceState] = late_property()

    def __init__(self, env: Environment, subdir: str, subprojects_dir: str) -> None:
        self.environment = env
        self.subprojects_dir = subprojects_dir
        # Map Cargo.toml's subdir to loaded manifest.
        self.manifests: T.Dict[str, T.Union[Manifest, Workspace]] = {}
        # Map of cargo package (name + api) to its state
        self.packages: T.Dict[PackageKey, PackageState] = {}
        # Map subdir to workspace
        self.workspaces: T.Dict[str, WorkspaceState] = {}
        # [profile] tables from the top-level Cargo.toml
        self.profiles: T.Dict[str, Profile] = {}
        # Files that should trigger a reconfigure if modified
        self.build_def_files: T.List[str] = []
        # Cargo packages
        filename = os.path.join(self.environment.get_source_dir(), subdir, 'Cargo.lock')
        self.cargolock = self.environment.wrap_resolver.get_cargo_lock(subdir)
        if self.cargolock:
            self.build_def_files.append(filename)
        # The workspace that owns Cargo.lock is built directly, all others are dependencies.
        self.cargolock_subdir = as_posix(subdir) if self.cargolock else None

    @property
    def is_cross(self) -> bool:
        return self.environment.is_cross_build()

    @property
    def features(self) -> T.List[str]:
        """Get the features list. Once read, it cannot be modified."""
        if self._features is None:
            self._features = ['default']
        return self._features

    @features.setter
    def features(self, value: T.List[str]) -> None:
        """Set the features list. Can only be set before first read."""
        value_unique = sorted(unique_list(value))
        if self._features is not None and value_unique != self._features:
            raise MesonException("Cannot modify features after they have been selected or used")
        self._features = value_unique

    def get_build_def_files(self) -> T.List[str]:
        return self.build_def_files

    def load_workspace(self, subdir: str, subproject: SubProject,
                       extra_members: T.Optional[T.List[str]]) -> WorkspaceState:
        """Load the root Cargo.toml package and prepare it with features and dependencies."""
        is_root = not self.workspaces
        manifest = self._load_manifest(subdir)
        ws = self._get_workspace(manifest, subdir, subproject, extra_members, False)
        if is_root:
            self.root_workspace = ws
            self.profiles = ws.workspace.profile
            self._prepare_entry_point(ws)
        return ws

    def _prepare_entry_point(self, ws: WorkspaceState) -> None:
        for m, machines in ws.entry_points.items():
            pkg = self._require_workspace_member(ws, m)
            for parent in machines:
                for machine in pkg.manifest.machines_from(parent, bin=True, is_cross=self.is_cross):
                    self._prepare_package(pkg, machine)
                    for feature in self.features:
                        self._enable_feature(pkg, feature, machine)

    def load_package(self, ws: WorkspaceState, package_name: T.Optional[str]) -> PackageState:
        if package_name is None:
            if not ws.workspace.root_package:
                raise MesonException('no root package in workspace')
            path = '.'
        else:
            try:
                path = ws.packages_to_member[package_name]
            except KeyError:
                raise MesonException(f'workspace member "{package_name}" not found')

        if is_parent_path(self.subprojects_dir, path):
            raise MesonException('argument to package() cannot be a subproject')
        return ws.packages[path]

    def _selected_profile(self, override: T.Optional[ElementaryOptionValues] = None) -> T.Optional[str]:
        """Resolve the rust_cargo_profile selection to a Cargo profile name.
           override takes precedence over the rust_cargo_profile option, and
           comes from a target's own override_options."""
        optstore = self.environment.coredata.optstore
        if override is not None:
            selection = override
        else:
            try:
                selection = optstore.get_value_for('rust_cargo_profile')
            except KeyError:
                return None

        assert isinstance(selection, str)
        if selection == 'none':
            return None
        if selection != 'from_buildtype':
            return selection

        buildtype = optstore.get_value_for('buildtype')
        if buildtype in {'plain', 'custom'}:
            return None
        return 'dev' if buildtype == 'debug' else 'release'

    def get_override_options(self, pkg: PackageState, for_machine: MachineChoice,
                             profile: str | None = None) -> T.Dict[str, ElementaryOptionValues]:
        """Return override_options implied by the Cargo manifest: the package
           edition (rust_std) and the options implied by a [profile], using
           ``profile`` if not None or otherwise rust_cargo_profile selects."""
        opts: T.Dict[str, ElementaryOptionValues] = {
            'rust_std': pkg.manifest.package.edition,
        }
        profile_name = self._selected_profile(profile)
        if profile_name is not None and self.profiles is not None:
            if (profile_obj := self.profiles.get(profile_name)) is not None:
                opts.update(profile_obj.to_meson_options(for_machine))

        return opts

    def interpret(self, subdir: str, subproject: SubProject,
                  project_root: T.Optional[str] = None) -> mparser.CodeBlockNode:
        filename = os.path.join(self.environment.source_dir, subdir, 'Cargo.toml')
        build = builder.Builder(filename)
        if project_root:
            # this is a subdir()
            manifest = self._load_manifest(subdir)
            assert isinstance(manifest, Manifest)
            # canonicalize it
            project_root = as_posix(project_root)
            return self.interpret_package(manifest, build, subdir, project_root)
        else:
            ws = self.load_workspace(subdir, subproject, None)
            return self.interpret_workspace(ws, build, subdir)

    def interpret_package(self, manifest: Manifest, build: builder.Builder, subdir: str, project_root: str) -> mparser.CodeBlockNode:
        # Build an AST for this package
        ws = self.workspaces[project_root]
        member = ws.packages_to_member[manifest.package.name]
        pkg = ws.packages[member]
        ast = self._create_package(pkg, build, subdir)
        return build.block(ast)

    def _create_package(self, pkg: PackageState, build: builder.Builder, subdir: str) -> T.List[mparser.BaseNode]:
        # proc_macro automatically adds native: true; passing "native: true"
        # to cargo_ws.package() is only needed to query the features and
        # pass them to meson/meson.build.
        native = pkg.manifest.lib.crate_type == ['proc-macro']
        ast: T.List[mparser.BaseNode] = [
            build.assign(build.method('package', build.identifier('cargo_ws'),
                                      [build.string(pkg.manifest.package.name)],
                                      {'native': build.bool(native)}),
                         'pkg_obj'),
            build.assign(build.method('features', build.identifier('pkg_obj')), 'features'),
            build.function('message', [
                build.string('Enabled features:'),
                build.identifier('features'),
            ]),
        ]
        ast += self._create_meson_subdir(build)

        if pkg.manifest.lib:
            crate_type = pkg.manifest.lib.crate_type
            if 'dylib' in crate_type and 'cdylib' in crate_type:
                raise MesonException('Cannot build both dylib and cdylib due to file name conflict')
            for abi in pkg.supported_abis():
                ast.extend(self._create_lib(pkg, build, subdir, abi))

        return ast

    def interpret_workspace(self, ws: WorkspaceState, build: builder.Builder, subdir: str) -> mparser.CodeBlockNode:
        subprojects_dir = os.path.join(subdir, 'subprojects')
        self.environment.wrap_resolver.load_and_merge(subprojects_dir, ws.subproject)
        ast: T.List[mparser.BaseNode] = []

        # Call subdir() for each required member of the workspace. The order is
        # important, if a member depends on another member, that member must be
        # processed first.
        processed_members: T.Dict[str, PackageState] = {}

        def _process_member(member: str) -> None:
            if member in processed_members:
                return
            pkg = ws.packages[member]
            # Process dependencies for all configured machines
            found = False
            for machine in MachineChoice:
                cfg = pkg.cfg[machine]
                if not cfg:
                    continue
                for _, _, dep in cfg.iter_required_dependencies():
                    if dep.path:
                        dep_member = as_posix(pkg.ws_member, dep.path)
                        if dep_member in ws.packages:
                            _process_member(dep_member)
                found = True
            if not found:
                raise MesonException(f'Package {pkg.manifest.package.name!r} is not enabled for this build '
                                     'configuration. Maybe you forgot to enable a Cargo feature, or to check '
                                     'a Meson option?')
            if member == '.':
                ast.extend(self._create_package(pkg, build, subdir))
            elif is_parent_path(self.subprojects_dir, member):
                depname = _dependency_name(pkg.manifest.package.name, pkg.manifest.package.api)
                ast.append(build.function('subproject', [build.string(depname)]))
            else:
                ast.append(build.function('subdir', [build.string(member)]))
            processed_members[member] = pkg

        for member in ws.required_members:
            _process_member(member)
        ast = self._create_project(ws.subproject, processed_members.get('.'), build) + ast
        return build.block(ast)

    def _load_workspace_member(self, ws: WorkspaceState, m: str) -> None:
        m = as_posix(m)
        if m in ws.packages:
            return
        # Load member's manifest
        m_subdir = as_posix(ws.subdir, m)
        manifest_ = self._load_manifest(m_subdir, ws.workspace, m)
        if not isinstance(manifest_, Manifest):
            # Cargo calls this "multiple workspace roots found in the same workspace".
            # Meson supports excluding them but only if they are subprojects.
            msg = (f'"{m_subdir}" is itself a workspace, therefore it cannot be a member '
                   f'of the workspace at "{ws.subdir}"')
            if is_parent_path(self.subprojects_dir, m):
                msg += f'; add "{m}" to the "exclude" list to build it as a separate subproject'
            raise MesonException(msg)
        self._add_workspace_member(manifest_, ws, m)

    def _add_workspace_member(self, manifest_: Manifest, ws: WorkspaceState, m: str) -> None:
        key = PackageKey(manifest_.package.name, manifest_.package.api)
        ws.packages_to_member[manifest_.package.name] = m
        if key in self.packages:
            ws.packages[m] = self.packages[key]
            self._require_workspace_member(ws, m)
        else:
            ws.packages[m] = PackageState(manifest_, ws_subdir=ws.subdir, ws_member=m,
                                          downloaded=ws.downloaded, is_dependency=ws.is_dependency)

    def _get_workspace(self, manifest: T.Union[Workspace, Manifest], subdir: str, subproject: SubProject,
                       extra_members: T.Optional[T.List[str]], downloaded: bool) -> WorkspaceState:
        # Canonicalize before accessing self.workspaces
        subdir = as_posix(subdir)
        ws = self.workspaces.get(subdir)
        if ws:
            return ws
        workspace = manifest if isinstance(manifest, Workspace) else \
            Workspace(root_package=manifest, members=['.'], default_members=['.'],
                      patches=manifest.patches,
                      manifest_path=os.path.join(self.environment.source_dir, subdir))
        ws = WorkspaceState(workspace, self.environment.source_dir, subdir, subproject,
                            downloaded=downloaded, is_dependency=subdir != self.cargolock_subdir)
        if workspace.root_package:
            self._add_workspace_member(workspace.root_package, ws, '.')

        for m in workspace.members:
            self._load_workspace_member(ws, m)

        ws.entry_points = {m: {MachineChoice.HOST} for m in workspace.default_members}
        if extra_members is not None:
            wanted = [as_posix(m) for m in extra_members]
            self._load_extra_members(ws, wanted)

        self.workspaces[subdir] = ws
        return ws

    def _load_extra_members(self, ws: WorkspaceState, wanted: T.List[str]) -> None:
        """Look for *wanted* among the path dependencies of the workspace members.

           Every path dependency inside the workspace directory is potentially a
           member, even one that no [target] condition ever enables; such a
           dependency can therefore be requested explicitly even though it is
           absent from [workspace] members (in Cargo, with `-p`; in Meson, with
           `extra_members`).

           Force loading of all of the path dependencies that are in *wanted*.

           Raises a MesonException for an entry of *wanted* that is neither a
           declared member nor a path dependency, or that the workspace excludes.
           """
        valid: T.Set[str] = set(ws.packages)
        # Accepting a member makes its own path dependencies candidates in turn,
        # so this is a worklist rather than a single pass.  Every member has
        # been loaded already, so ws.packages holds the starting points.  Each
        # entry carries the machine that the member itself is built for, because
        # what is below a [build-dependencies] edge stays on the build machine.
        queue = [(m, MachineChoice.HOST) for m in ws.packages]
        loaded = set(queue)
        while queue:
            member, member_machine = queue.pop(0)
            pkg = ws.packages[member]
            for kind, dep in pkg.manifest.path_dependencies():
                assert dep.path is not None
                dep_member = as_posix(member, dep.path)
                if ws.workspace.is_excluded(dep_member):
                    continue
                valid.add(dep_member)
                if dep_member not in wanted:
                    continue
                machine = MachineChoice.BUILD if kind is DependencyKind.BUILD and self.is_cross else member_machine
                ws.entry_points.setdefault(dep_member, set()).add(machine)
                if (dep_member, machine) not in loaded:
                    loaded.add((dep_member, machine))
                    self._load_workspace_member(ws, dep_member)
                    queue.append((dep_member, machine))

        for m in wanted:
            if m in ws.workspace.members:
                # A declared member that is not a default member.
                ws.entry_points.setdefault(m, set()).add(MachineChoice.HOST)
            if m not in valid:
                l = ', '.join(sorted(list(valid)))
                raise MesonException(f'{m} is not a workspace member for '
                                     f'{ws.subdir}/Cargo.toml (valid members are {l})')

    def _record_package(self, pkg: PackageState) -> None:
        key = PackageKey(pkg.manifest.package.name, pkg.manifest.package.api)
        if key not in self.packages:
            self.packages[key] = pkg

    def _require_workspace_member(self, ws: WorkspaceState, member: str) -> PackageState:
        member = as_posix(member)
        pkg = ws.packages[member]
        if member not in ws.required_members:
            self._record_package(pkg)
            ws.required_members.append(member)
        return pkg

    def _fetch_package(self, package_name: str, api: str) -> PackageState:
        key = PackageKey(package_name, api)
        pkg = self.packages.get(key)
        if pkg:
            return pkg
        return self._fetch_package_from_provider(package_name, api)

    def _resolve_package(self, package_name: str, accepts_version: T.Callable[[str], bool]) -> \
            T.Optional[CargoLockPackage]:
        """From all available versions from Cargo.lock, pick the most recent
           satisfying the constraints and return it."""
        if not self.cargolock:
            return None

        for cargo_pkg in self.cargolock.named(package_name):
            if accepts_version(cargo_pkg.version):
                return cargo_pkg
        return None

    def resolve_package(self, package_name: str, api: str) -> T.Optional[PackageState]:
        cargo_pkg = self._resolve_package(package_name, version.cargo_parse(api))
        if not cargo_pkg:
            return None
        api = version.api(cargo_pkg.version)
        return self._fetch_package(package_name, api)

    def _fetch_package_from_provider(self, package_name: str, api: str) -> PackageState:
        meson_depname = _dependency_name(package_name, api)
        subp_name, _ = self.environment.wrap_resolver.find_dep_provider(meson_depname)
        if subp_name is None:
            if self.cargolock is None:
                raise MesonException(f'Dependency {meson_depname!r} not found in any wrap files.')
            # If Cargo.lock has a different version, this could be a resolution
            # bug, but maybe also a version mismatch?  I am not sure yet...
            similar_deps = [pkg.subproject
                            for pkg in self.cargolock.named(package_name)]
            if similar_deps:
                similar_msg = f'Cargo.lock provides: {", ".join(similar_deps)}.'
            else:
                similar_msg = 'Cargo.lock does not contain this crate name.'
            raise MesonException(f'Dependency {meson_depname!r} not found in any wrap files or Cargo.lock; {similar_msg} This could be a Meson bug, please report it.')

        return self._fetch_package_from_subproject(package_name, subp_name)

    def _fetch_package_from_subproject(self, package_name: str, subp_name: str) -> PackageState:
        subdir, _ = self.environment.wrap_resolver.resolve(subp_name)
        subprojects_dir = os.path.join(subdir, 'subprojects')
        self.environment.wrap_resolver.load_and_merge(subprojects_dir, SubProject(subp_name))
        manifest = self._load_manifest(subdir)
        downloaded = \
            subp_name in self.environment.wrap_resolver.wraps and \
            self.environment.wrap_resolver.wraps[subp_name].type is not None

        ws = self._get_workspace(manifest, subdir, SubProject(subp_name), None, downloaded=downloaded)
        if package_name not in ws.packages_to_member:
            raise MesonException(f'{subdir}/Cargo.toml does not provide package "{package_name}"')
        member = ws.packages_to_member[package_name]
        pkg = self._require_workspace_member(ws, member)
        pkg.subproject_name = subp_name
        return pkg

    def _prepare_package(self, pkg: PackageState, machine: MachineChoice) -> None:
        key = PackageKey(pkg.manifest.package.name, pkg.manifest.package.api)
        assert key in self.packages
        if pkg.cfg[machine] is not None:
            return  # Already prepared for this machine

        cfg = PackageConfiguration(for_machine=machine)
        pkg.cfg[machine] = cfg

        # Keep the dependencies whose [target.*] condition holds for this machine.
        # A later entry wins, so an unconditional declaration is the fallback for
        # the name and a matching [target.*] one overrides it.
        rustc = T.cast('RustCompiler', self.environment.coredata.compilers[machine]['rust'])
        target_cfgs = self._get_cfgs(machine, pkg.get_subproject_name())

        def enabled(dep: Dependency) -> bool:
            return dep.target is None or dep.target == rustc.get_target_triple() or \
                eval_cfg(dep.target, target_cfgs)

        cfg.dependencies = {kind: {name: dep
                                   for name, deps in pkg.manifest.deps_for(kind).items()
                                   for dep in deps if enabled(dep)}
                            for kind in DependencyKind}

        # If you specify the optional dependency with the dep: prefix anywhere in the [features]
        # table, that disables the implicit feature.
        explicit = set(feature[4:]
                       for feature in itertools.chain.from_iterable(pkg.manifest.features.values())
                       if feature.startswith('dep:'))
        # Cargo forbids [dev-dependencies] to be optional, so skip them
        for table in (pkg.manifest.dependencies, pkg.manifest.build_dependencies):
            for name, deps in table.items():
                if any(dep.optional for dep in deps) and name not in explicit:
                    pkg.manifest.features.setdefault(name, [])
                    pkg.manifest.features[name].append(f'dep:{name}')
                    explicit.add(name)

        # Fetch required dependencies recursively for this machine
        cfg.dependency_kinds = list(self._dependency_kinds(pkg))
        for kind, depname, dep in cfg.iter_dependencies(cfg.dependency_kinds):
            if not dep.optional:
                self._add_dependency(pkg, depname, machine, kind)

    def _load_path_package(self, pkg: PackageState, dep: Dependency) -> PackageState:
        """Load a path dependency as a member of the consumer's workspace."""
        assert dep.path is not None
        ws = self.workspaces[pkg.ws_subdir]
        dep_member = as_posix(pkg.ws_member, dep.path)
        if dep.patched:
            # Patch paths are relative to the root workspace.
            ws = self.root_workspace
            dep_member = as_posix(pkg.ws_subdir, dep_member, relative_to=ws.subdir)

        dep_subdir = as_posix(ws.subdir, dep_member)
        if is_parent_path(self.subprojects_dir, ws.subdir) and \
                not is_parent_path(ws.subdir, dep_subdir):
            raise MesonException(f'path dependency "{dep.package}" points outside the current subproject')
        if is_parent_path(self.subprojects_dir, dep_member):
            if len(pathlib.PurePath(dep_member).parts) != 2:
                raise MesonException(f'found "{self.subprojects_dir}" in path but it is not a valid subproject path')

        if ws.workspace.is_excluded(dep_member):
            # An excluded package is not a member of the workspace, so it is
            # built as a separate project.  This is only supported for
            # subprojects, so that each project has a single Cargo.lock.
            if not is_parent_path(self.subprojects_dir, dep_member):
                raise MesonException(f'package "{dep.package}" excluded from the workspace '
                                     f'must be under "{self.subprojects_dir}"')
            return self._fetch_package_from_subproject(dep.package, os.path.basename(dep_member))
        else:
            self._load_workspace_member(ws, dep_member)
            return self._require_workspace_member(ws, dep_member)

    def _dep_package(self, pkg: PackageState, dep: Dependency, cfg: PackageConfiguration) -> PackageState:
        if dep.path:
            dep_pkg = self._load_path_package(pkg, dep)
        elif dep.git:
            _, _, directory = _parse_git_url(dep.git, dep.branch)
            dep_pkg = self._fetch_package_from_subproject(dep.package, directory)
        else:
            cargo_pkg = self._resolve_package(dep.package, dep.accepts_version)
            if cargo_pkg:
                dep.update_version(f'={cargo_pkg.version}')
            dep_pkg = self._fetch_package(dep.package, dep.api)

        if not dep.version:
            dep.update_version(f'={dep_pkg.manifest.package.version}')

        dep_key = PackageKey(dep.package, dep.api)
        cfg.dep_packages.setdefault(dep_key, dep_pkg)
        assert cfg.dep_packages[dep_key] == dep_pkg
        return dep_pkg

    def _load_manifest(self, subdir: str, workspace: T.Optional[Workspace] = None,
                       member_path: str = '') -> T.Union[Manifest, Workspace]:
        # Canonicalize before accessing self.manifests
        subdir = as_posix(subdir)
        manifest_ = self.manifests.get(subdir)
        if manifest_:
            return manifest_
        path = os.path.join(self.environment.source_dir, subdir)
        filename = os.path.join(path, 'Cargo.toml')
        try:
            raw_manifest = T.cast('raw.Manifest', load_toml(filename))
        except OSError as e:
            raise MesonException(f'could not load {subdir}/Cargo.toml: {e}') from e

        self.build_def_files.append(filename)
        # [patch] always comes from the top-level Cargo.toml
        patches = self.root_workspace.workspace.patches if self.workspaces else None
        if 'workspace' in raw_manifest:
            try:
                manifest_ = Workspace.from_raw(raw_manifest, path, patches)
            except Exception as e:
                raise MesonException(f'could not load {subdir}/Cargo.toml: {e}') from e

        elif 'package' in raw_manifest:
            if workspace is not None:
                patches = workspace.patches
            try:
                manifest_ = Manifest.from_raw(raw_manifest, path, workspace, member_path, patches)
            except Exception as e:
                raise MesonException(f'could not load {subdir}/Cargo.toml: {e}') from e

        else:
            raise MesonException(f'{subdir}/Cargo.toml does not have [package] or [workspace] section')

        self.manifests[subdir] = manifest_
        return manifest_

    def _dependency_kinds(self, pkg: PackageState) -> T.Iterable[DependencyKind]:
        """The dependency tables that take part in resolution for this package."""
        yield DependencyKind.NORMAL
        # Cargo only resolves dev-dependencies for the packages whose tests are
        # built, which are the entry points of the workspace that it is invoked
        # on, and not the packages that are merely pulled in as dependencies of
        # one.  Here, the entry points of every workspace resolve them if the
        # rust.dev_dependencies option is enabled for the subproject that they
        # are built in.  The default, "workspace", enables it for the members
        # of workspaces that a Meson project builds directly, including
        # members that are built as subprojects, but not for crates that are
        # built as dependencies; for the toplevel project this matches Cargo.
        ws = self.workspaces[pkg.ws_subdir]
        if pkg.ws_member in ws.entry_points:
            optstore = self.environment.coredata.optstore
            subproject = self._member_subproject(ws, pkg)
            value = optstore.compute_value_for(OptionKey('rust.dev_dependencies', subproject=subproject))
            if value == 'true' or \
                    (value == 'workspace' and not pkg.is_dependency):
                yield DependencyKind.DEV

    def _member_subproject(self, ws: WorkspaceState, pkg: PackageState) -> SubProject:
        """The Meson subproject that a workspace member is built in."""
        # Members below the subprojects directory are built with subproject(),
        # the others with subdir(); see interpret_workspace().
        if is_parent_path(self.subprojects_dir, pkg.ws_member):
            return pkg.get_subproject_name()
        return ws.subproject

    def _required_dep_kinds(self, pkg: PackageState, depname: str, machine: MachineChoice) -> \
            T.List[DependencyKind]:
        """The kinds of edge that were found for the edge from
           pkg.cfg[machine] to depname."""
        cfg = pkg.cfg[machine]
        return [kind for kind in cfg.dependency_kinds
                if depname in cfg.required_deps[kind]]

    def _add_dependency(self, pkg: PackageState, depname: str, machine: MachineChoice,
                        kind: DependencyKind) -> None:
        cfg = pkg.cfg[machine]
        if depname in cfg.required_deps[kind]:
            return
        dep = cfg.dependencies[kind].get(depname)
        if not dep:
            # It could be build/dev/target dependency. Just ignore it.
            return
        cfg.required_deps[kind].add(depname)
        dep_pkg = self._dep_package(pkg, dep, cfg)
        # Use machines_from() to determine which machines the dependency needs
        for dep_machine in dep_pkg.manifest.machines_from(machine, self.is_cross):
            self._prepare_package(dep_pkg, dep_machine)
            if dep.default_features:
                self._enable_feature(dep_pkg, 'default', dep_machine)
            for f in dep.features:
                self._enable_feature(dep_pkg, f, dep_machine)
            for f in cfg.optional_deps_features[depname]:
                self._enable_feature(dep_pkg, f, dep_machine)

    def _enable_feature(self, pkg: PackageState, feature: str, machine: MachineChoice) -> None:
        cfg = pkg.cfg[machine]
        if feature in cfg.features:
            return
        cfg.features.add(feature)
        # Recurse on extra features and dependencies this feature pulls.
        # https://doc.rust-lang.org/cargo/reference/features.html#the-features-section
        for f in pkg.manifest.features.get(feature, []):
            if '/' in f:
                depname, dep_f = f.split('/', 1)
                if depname[-1] == '?':
                    depname = depname[:-1]
                else:
                    # Only an optional dependency has to be added here, and since
                    # [dev-dependencies] cannot be optional it must be [dependencies]
                    self._add_dependency(pkg, depname, machine, DependencyKind.NORMAL)
                # Apply "dep/feature" to any kind of dependency.
                dep_kinds = self._required_dep_kinds(pkg, depname, machine)
                for dep_kind in dep_kinds:
                    dep = cfg.dependencies[dep_kind][depname]
                    dep_pkg = self._dep_package(pkg, dep, cfg)
                    # Use machines_from() to determine which machines the dependency needs
                    for dep_machine in dep_pkg.manifest.machines_from(machine, self.is_cross):
                        self._enable_feature(dep_pkg, dep_f, dep_machine)
                if not dep_kinds:
                    # This feature will be enabled only if that dependency
                    # is later added.
                    cfg.optional_deps_features[depname].add(dep_f)
            elif f.startswith('dep:'):
                self._add_dependency(pkg, f[4:], machine, DependencyKind.NORMAL)
            else:
                self._enable_feature(pkg, f, machine)

    @functools.lru_cache(maxsize=None)
    def _get_cfgs(self, machine: MachineChoice, subproject: SubProject) -> T.Dict[str, str]:
        rustc = T.cast('RustCompiler', self.environment.coredata.compilers[machine]['rust'])
        cfgs = rustc.get_cfgs().copy()
        rustflags = T.cast('T.List[str]', self.environment.coredata.optstore.get_value_for(
            OptionKey('rust_args', subproject=subproject, machine=machine)))
        rustflags_i = iter(rustflags)
        for i in rustflags_i:
            if i == '--cfg':
                cfgs.append(next(rustflags_i))
        return dict(self._split_cfg(i) for i in cfgs)

    @staticmethod
    def _split_cfg(cfg: str) -> T.Tuple[str, str]:
        pair = cfg.split('=', maxsplit=1)
        value = pair[1] if len(pair) > 1 else ''
        if value and value[0] == '"':
            value = value[1:-1]
        return pair[0], value

    def _create_project(self, name: str, pkg: T.Optional[PackageState], build: builder.Builder) -> T.List[mparser.BaseNode]:
        """Create the project() function call

        :param pkg: The package to generate from
        :param build: The AST builder
        :return: a list nodes
        """
        args: T.List[mparser.BaseNode] = [
            build.string(name),
            build.string('rust'),
        ]
        kwargs: T.Dict[str, mparser.BaseNode] = {
            # Always assume that the generated meson is using the latest features
            # This will warn when when we generate deprecated code, which is helpful
            # for the upkeep of the module
            'meson_version': build.string(f'>= {coredata.stable_version}'),
        }
        if pkg:
            default_options: T.Dict[str, mparser.BaseNode] = {}
            if pkg.downloaded:
                default_options['warning_level'] = build.string('0')

            kwargs.update({
                'version': build.string(pkg.manifest.package.version),
                'default_options': build.dict({build.string(k): v for k, v in default_options.items()}),
            })
            if pkg.manifest.package.license:
                kwargs['license'] = build.string(pkg.manifest.package.license)
            elif pkg.manifest.package.license_file:
                kwargs['license_files'] = build.string(pkg.manifest.package.license_file)

        # project(...)
        # rust = import('rust')
        # cargo_ws = rust.workspace()
        return [
            build.function('project', args, kwargs),
            build.assign(build.function('import', [build.string('rust')]),
                         'rust'),
            build.assign(build.method('workspace', build.identifier('rust'), []),
                         'cargo_ws')
        ]

    def _create_meson_subdir(self, build: builder.Builder) -> T.List[mparser.BaseNode]:
        # Allow Cargo subprojects to add extra Rust args in meson/meson.build file.
        # This is used to replace build.rs logic.

        # extra_args = []
        # extra_deps = []
        # fs = import('fs')
        # if fs.is_dir('meson')
        #  subdir('meson')
        # endif
        return [
            build.assign(build.array([]), _extra_args_varname()),
            build.assign(build.array([]), _extra_deps_varname()),
            build.assign(build.function('import', [build.string('fs')]), 'fs'),
            build.if_(build.method('is_dir', build.identifier('fs'), [build.string('meson')]),
                      build.block([build.function('subdir', [build.string('meson')])]))
        ]

    def _create_lib(self, pkg: PackageState, build: builder.Builder, subdir: str,
                    lib_type: RUST_ABI) -> T.List[mparser.BaseNode]:
        machine = MachineChoice.BUILD if lib_type == 'proc-macro' else MachineChoice.HOST
        posargs: T.List[mparser.BaseNode] = [
            build.string(pkg.library_name(machine, lib_type)),
        ]

        kwargs: T.Dict[str, mparser.BaseNode] = {
            'dependencies': build.identifier(_extra_deps_varname()),
            'rust_args': build.identifier(_extra_args_varname()),
        }

        if lib_type == 'proc-macro':
            lib = build.method('proc_macro', build.identifier('pkg_obj'), posargs, kwargs)
        else:
            kwargs['rust_abi'] = build.string(lib_type)
            lib = build.method('library', build.identifier('pkg_obj'), posargs, kwargs)

        # lib = xxx_library()
        # dep = declare_dependency()
        # meson.override_dependency()
        return [
            build.assign(lib, 'lib'),
            build.assign(
                build.function(
                    'declare_dependency',
                    kw={
                        'link_with': build.identifier('lib'),
                        'variables': build.dict({
                            build.string('features'): build.method('join', build.string(','),
                                                                   [build.identifier('features')]),
                        }),
                        'version': build.method('version', build.identifier('pkg_obj')),
                    },
                ),
                'dep'
            ),
            build.method(
                'override_dependency',
                build.identifier('pkg_obj'),
                [build.identifier('dep')],
                {'rust_abi': build.string(lib_type)}
            ),
        ]


def _parse_git_url(url: str, branch: T.Optional[str] = None) -> T.Tuple[str, str, str]:
    if url.startswith('git+'):
        url = url[4:]
    parts = urllib.parse.urlparse(url)
    query = urllib.parse.parse_qs(parts.query)
    query_branch = query['branch'][0] if 'branch' in query else ''
    branch = branch or query_branch
    revision = parts.fragment or branch
    directory = PurePath(parts.path).name
    if directory.endswith('.git'):
        directory = directory[:-4]
    if branch:
        branch_encoded = branch.replace('/', '-')
        directory += f'-{branch_encoded}'
    url = urllib.parse.urlunparse(parts._replace(params='', query='', fragment=''))
    return url, revision, directory


def load_cargo_lock(filename: str, subproject_dir: str) -> CargoLock:
    """ Convert Cargo.lock into a list of wraps """

    # Map directory -> PackageDefinition, to avoid duplicates. Multiple packages
    # can have the same source URL, in that case we have a single wrap that
    # provides multiple dependency names.
    toml = load_toml(filename)
    raw_cargolock = T.cast('raw.CargoLock', toml)
    cargolock = CargoLock.from_raw(raw_cargolock)
    packagefiles_dir = os.path.join(subproject_dir, 'packagefiles')
    wraps: T.Dict[str, PackageDefinition] = {}
    for package in cargolock.package:
        meson_depname = _dependency_name(package.name, version.api(package.version))
        if package.source is None:
            # This is project's package, or one of its workspace members.
            continue
        elif package.source == 'registry+https://github.com/rust-lang/crates.io-index':
            checksum = package.checksum
            if checksum is None:
                checksum = cargolock.metadata[f'checksum {package.name} {package.version} ({package.source})']
            url = f'https://static.crates.io/crates/{package.name}/{package.version}/download'
            directory = f'{package.name}-{package.version}'
            name = SubProject(meson_depname)
            wrap_type = WrapType.FILE
            cfg = {
                'directory': directory,
                'source_url': url,
                'source_filename': f'{directory}.tar.gz',
                'source_hash': checksum,
                'method': 'cargo',
            }
        elif package.source.startswith('git+'):
            url, revision, directory = _parse_git_url(package.source)
            name = SubProject(directory)
            wrap_type = WrapType.GIT
            cfg = {
                'url': url,
                'revision': revision,
                'method': 'cargo',
            }
        else:
            mlog.warning(f'Unsupported source URL in {filename}: {package.source}')
            continue
        if os.path.isdir(os.path.join(packagefiles_dir, name)):
            cfg['patch_directory'] = name
        if directory not in wraps:
            wraps[directory] = PackageDefinition.from_values(name, subproject_dir, wrap_type, cfg)
        wraps[directory].add_provided_dep(meson_depname)
    cargolock.wraps = {w.name: w for w in wraps.values()}
    return cargolock
