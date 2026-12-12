# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import typing as T

from .cpp import ClangCPPCompiler
from .cuda import CudaCompiler
from .mixins.hip import HIPCompiler

if T.TYPE_CHECKING:
    from .compilers import Compiler
    from ..environment import Environment
    from ..linkers.linkers import DynamicLinker
    from ..mesonlib import MachineChoice


class HIPAMDCompiler(HIPCompiler, ClangCPPCompiler):

    id = 'amdclang'

    def get_linker_always_args(self) -> T.List[str]:
        # From the ROcm docs: this links to HIP libraries
        # TODO: but is this properly detected from ROCM_PATH?
        return super().get_linker_always_args() + ['--hip-link']


class HIPNvidiaCompiler(HIPCompiler, CudaCompiler):

    def __init__(self, ccache: T.List[str], exelist: T.List[str], version: str, for_machine: MachineChoice,
                 host_compiler: Compiler, env: Environment,
                 linker: T.Optional['DynamicLinker'] = None,
                 full_version: T.Optional[str] = None):
        CudaCompiler.__init__(self, ccache, exelist, version, for_machine, host_compiler, env,
                              linker=linker, full_version=full_version)

    def get_always_args(self) -> T.List[str]:
        # TODO: nvcc does not recognize the .hip extension, what do we do here?
        args = ['-x', 'cu']
        for d in self.get_hip_include_dirs():
            args += self.get_include_args(d, True)
        return args
