from __future__ import annotations

import typing as T
from collections.abc import Mapping, Sequence

from ..mesonlib import EnvironmentException, join_args
from ..options import OptionKey
from .compilers import CompileCheckMode, Compiler

if T.TYPE_CHECKING:
    from ..build import BuildTarget
    from ..dependencies import Dependency
    from ..environment import Environment
    from ..mesonlib import MachineChoice


class OdinCompiler(Compiler):
    language = 'odin'
    id = 'odin'
    USED_FOR_SEPARATE_LINKING_STEP = False

    def __init__(self, exelist: T.List[str], version: str, for_machine: MachineChoice,
                 env: Environment, full_version: str):
        super().__init__([], exelist, version, for_machine, env, full_version=full_version)
        self.base_options.update({OptionKey(name) for name in ['b_lto', 'b_ndebug', 'b_sanitize']})

    def _sanity_check_source_code(self) -> str:
        return 'package main\nmain :: proc() {}\n'

    def get_output_args(self, outputname: str) -> T.List[str]:
        return [f'-out:{outputname}']

    def get_linker_output_args(self, outputname: str) -> T.List[str]:
        return self.get_output_args(outputname)

    def get_linker_args(self, args: T.List[str]) -> T.List[str]:
        if not args:
            return []
        return [f'-extra-linker-flags:{join_args(args)}']

    def get_linker_lib_prefix(self) -> str:
        return ''

    def get_linker_search_args(self, dirname: str) -> T.List[str]:
        return self.get_linker_args([f'-L{dirname}'])

    def compute_parameters_with_absolute_paths(self, parameter_list: T.List[str],
                                               build_dir: str) -> T.List[str]:
        return parameter_list

    def can_linker_accept_rsp(self) -> bool:
        return False

    def get_compiler_args_for_mode(self, mode: CompileCheckMode) -> T.List[str]:
        if mode is CompileCheckMode.PREPROCESS:
            raise EnvironmentException('Odin does not support preprocessing')
        build_mode = 'obj' if mode is CompileCheckMode.COMPILE else 'exe'
        return ['-file', f'-build-mode:{build_mode}']

    def get_always_args(self) -> T.List[str]:
        if not self.is_cross:
            return []

        systems = {
            'windows': 'windows',
            'linux': 'linux',
            'darwin': 'darwin',
            'freebsd': 'freebsd',
            'openbsd': 'openbsd',
            'netbsd': 'netbsd',
            'wasi': 'wasi',
            'none': 'freestanding',
        }
        architectures = {
            'x86_64': 'amd64',
            'x86': 'i386',
            'arm': 'arm32',
            'aarch64': 'arm64',
            'wasm32': 'wasm32',
            'wasm64': 'wasm64p32',
            'riscv64': 'riscv64',
        }
        try:
            system = systems[self.info.system]
            architecture = architectures[self.info.cpu_family]
        except KeyError as e:
            raise EnvironmentException(
                f'Odin does not support cross target {self.info.system!r}/{self.info.cpu_family!r}.') from e
        target = f'{system}_{architecture}'
        if target == 'freestanding_amd64':
            target += '_sysv'
        supported_targets = {
            'darwin_amd64', 'darwin_arm64',
            'linux_i386', 'linux_amd64', 'linux_arm64', 'linux_arm32', 'linux_riscv64',
            'windows_i386', 'windows_amd64',
            'freebsd_i386', 'freebsd_amd64', 'freebsd_arm64',
            'netbsd_amd64', 'netbsd_arm64', 'openbsd_amd64',
            'freestanding_wasm32', 'wasi_wasm32', 'js_wasm32', 'orca_wasm32',
            'freestanding_wasm64p32', 'js_wasm64p32', 'wasi_wasm64p32',
            'freestanding_amd64_sysv', 'freestanding_amd64_win64', 'freestanding_amd64_mingw',
            'freestanding_arm64', 'freestanding_arm32', 'freestanding_riscv64',
        }
        if target not in supported_targets:
            raise EnvironmentException(f'Odin does not support cross target {target!r}.')
        return [f'-target:{target}']

    def get_dependency_gen_args(self, outtarget: str, outfile: str) -> T.List[str]:
        return ['-export-dependencies:make', f'-export-dependencies-file:{outfile}']

    @staticmethod
    def get_collection_args(collections: Mapping[str, str], args: Sequence[str]) -> T.List[str]:
        collisions = set()
        for arg in args:
            if arg.startswith('-collection:'):
                name = arg[len('-collection:'):].split('=', 1)[0]
                if name in collections:
                    collisions.add(name)
        if collisions:
            names = ', '.join(repr(name) for name in sorted(collisions))
            raise EnvironmentException(
                f'Odin collection mappings conflict with raw -collection arguments for {names}.')
        return [f'-collection:{name}={collections[name]}' for name in sorted(collections)]

    def get_depfile_suffix(self) -> str:
        return 'd'

    def get_optimization_args(self, optimization_level: str) -> T.List[str]:
        optimization_args = {
            'plain': [],
            '0': ['-o:none'],
            'g': ['-o:none'],
            '1': ['-o:minimal'],
            '2': ['-o:speed'],
            '3': ['-o:aggressive'],
            's': ['-o:size'],
        }
        try:
            return optimization_args[optimization_level]
        except KeyError:
            raise EnvironmentException(f'Invalid Odin optimization level: {optimization_level}')

    def get_debug_args(self, is_debug: bool) -> T.List[str]:
        return ['-debug'] if is_debug else []

    def get_warn_args(self, level: str) -> T.List[str]:
        if level == '0':
            return []
        if level == '1':
            return ['-vet']
        if level == '2':
            return ['-vet', '-vet-style', '-vet-semicolon']
        if level == '3':
            return ['-vet', '-strict-style', '-vet-unused-procedures']
        if level == 'everything':
            return [
                '-vet', '-vet-cast', '-vet-shadowing', '-vet-unused', '-vet-using-param',
                '-vet-tabs', '-vet-unused-procedures', '-strict-style',
            ]
        raise EnvironmentException(f'Invalid Odin warning level: {level}')

    def get_werror_args(self) -> T.List[str]:
        return ['-warnings-as-errors']

    def get_assert_args(self, disable: bool) -> T.List[str]:
        return ['-disable-assert'] if disable else []

    def get_pic_args(self) -> T.List[str]:
        return ['-reloc-mode:pic']

    def get_pie_args(self) -> T.List[str]:
        return ['-reloc-mode:pic']

    def get_std_exe_link_args(self) -> T.List[str]:
        return []

    def get_std_shared_lib_link_args(self) -> T.List[str]:
        return []

    def get_std_shared_module_link_args(self, target: BuildTarget) -> T.List[str]:
        return []

    def get_soname_args(self, prefix: str, shlib_name: str, suffix: str, soversion: str,
                        darwin_versions: T.Tuple[str, str]) -> T.List[str]:
        return []

    def get_linker_fatal_warnings(self) -> T.List[str]:
        return []

    def headerpad_args(self) -> T.List[str]:
        return []

    def get_allow_undefined_link_args(self) -> T.List[str]:
        return []

    def no_undefined_link_args(self) -> T.List[str]:
        return []

    def sanitizer_link_args(self, target: T.Optional[BuildTarget], value: T.List[str]) -> T.List[str]:
        return []

    def get_lto_link_args(self, *, target: T.Optional[BuildTarget] = None, threads: int = 0,
                          mode: str = 'default', thinlto_cache_dir: T.Optional[str] = None) -> T.List[str]:
        return []

    def get_lto_obj_cache_path(self, path: str) -> T.List[str]:
        return []

    def get_coverage_args(self) -> T.List[str]:
        raise EnvironmentException('Odin does not support coverage instrumentation')

    def get_dependency_compile_args(self, dep: Dependency) -> T.List[str]:
        return []

    def get_lto_compile_args(self, *, target: T.Optional[BuildTarget] = None,
                             threads: int = 0, mode: str = 'default') -> T.List[str]:
        if mode not in {'default', 'thin'}:
            raise EnvironmentException(f'Odin does not support LTO mode {mode!r}')
        return ['-lto:thin']

    def sanitizer_compile_args(self, target: T.Optional[BuildTarget], value: T.List[str]) -> T.List[str]:
        supported = {'address', 'memory', 'thread'}
        unsupported = set(value) - supported
        if unsupported:
            raise EnvironmentException(
                f'Odin does not support the requested sanitizers: {", ".join(sorted(unsupported))}')
        if len(value) > 1:
            raise EnvironmentException('Odin accepts only one sanitizer per compilation')
        return [f'-sanitize:{sanitizer}' for sanitizer in value]

    def needs_static_linker(self) -> bool:
        return False

    def get_std_link_args(self, env: Environment, is_thin: bool) -> T.List[str]:
        return []

    def get_compile_only_args(self) -> T.List[str]:
        return []