# Copyright 2012-2021 The Meson development team

# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at

#     http://www.apache.org/licenses/LICENSE-2.0

# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

from __future__ import annotations

import os
import textwrap
import typing as T

from ..mesonlib import MachineChoice, MesonException
from ..options import OptionKey
from .compilers import CompileCheckMode, Compiler

if T.TYPE_CHECKING:
    from .._typing import ImmutableListProtocol
    from ..environment import Environment
    from ..linkers.linkers import DynamicLinker


_OPTIMIZATION_ARGS: T.Mapping[str, ImmutableListProtocol[str]] = {
    '0': [],
    'g': ['-O', 'Debug'],
    '1': ['-O', 'ReleaseSafe'],
    '2': ['-O', 'ReleaseSafe'],
    '3': ['-O', 'ReleaseFast'],
    's': ['-O', 'ReleaseSmall'],
}


class ZigCompiler(Compiler):
    language = 'zig'
    id = 'zig'

    # TODO: lto
    # TODO: threads? That seems more like code sanitizers than actual threading
    # TODO: rpath
    # TODO: emit header? -- seems to be broken as of zig 0.15.2
    # TODO: structured_sources?
    # TODO: soname
    # TODO: darwin versions
    # TODO: tests?
    # TODO: good solution for the need to link with libc
    # TODO: demonstrate linking with rust

    def __init__(self, exelist: T.List[str], version: str, for_machine: MachineChoice,
                 env: Environment, linker: DynamicLinker):
        super().__init__([], exelist, version, for_machine, env, linker)
        self.base_options = {OptionKey(o) for o in ['b_staticpic', 'b_colorout', 'b_pie', 'b_lundef']}

    def get_compile_only_args(self) -> T.List[str]:
        return ['build-obj']

    def depfile_for_object(self, objfile: str) -> T.Optional[str]:
        # not implemented currently: https://github.com/ziglang/zig/issues/16850
        return None

    def compute_parameters_with_absolute_paths(self, parameter_list: T.List[str], build_dir: str) -> T.List[str]:
        for idx, i in enumerate(parameter_list):
            if i[:2] == '-I' or i[:2] == '-L':
                parameter_list[idx] = i[:2] + os.path.normpath(os.path.join(build_dir, i[2:]))

        return parameter_list

    def get_buildtype_args(self, buildtype: str) -> T.List[str]:
        return []

    def get_optimization_args(self, optimization_level: str) -> T.List[str]:
        return _OPTIMIZATION_ARGS[optimization_level].copy()

    def get_output_args(self, outputname: str) -> T.List[str]:
        return [f'-femit-bin={outputname}']

    def get_pic_args(self) -> T.List[str]:
        return ['-fPIC']

    def get_win_subsystem_args(self, value: str) -> T.List[str]:
        # TODO: move this to the backend, validate
        return ['--subsystem', value]

    def get_colorout_args(self, colortype: str) -> T.List[str]:
        if colortype == 'auto':
            return ['--color', 'auto']
        elif colortype == 'always':
            return ['--color', 'on']
        elif colortype == 'never':
            return ['--color', 'off']
        else:
            raise MesonException(f'Invalid color type for zig {colortype}')

    def get_include_args(self, path: str, is_system: bool) -> T.List[str]:
        if not path:
            path = '.'
        if is_system:
            return ['-isystem' + path]
        return ['-I' + path]

    def needs_static_linker(self) -> bool:
        return True

    def _sanity_check_source_code(self) -> str:
        return textwrap.dedent(
            '''pub fn main() !void {
            }
            ''')

    def _sanity_check_compile_args(self, sourcename: str, binname: str
                                   ) -> tuple[list[str], list[str]]:
        mode = CompileCheckMode.LINK
        cargs = self.exelist_no_ccache \
            + ['build-exe', sourcename] \
            + self.get_compiler_args_for_mode(CompileCheckMode.LINK) \
            + self.get_compiler_check_args(CompileCheckMode.COMPILE) \
            + self.get_output_args_for_mode(binname, mode) \
            + self.get_external_compile_args()
        largs = self.get_linker_always_args() + self.get_external_link_args()
        return cargs, largs

    def get_pie_args(self) -> T.List[str]:
        return ['-fPIE']
