# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import os
import re
import typing as T

from ...mesonlib import Popen_safe, lazy_property

if T.TYPE_CHECKING:
    from ..compilers import Compiler

    CompilerMixinBase = Compiler
else:
    CompilerMixinBase = object


class HIPCompiler(CompilerMixinBase):

    language = 'hip'

    @classmethod
    def get_display_language(cls) -> str:
        return 'HIP'

    @lazy_property
    def rocm_root(self) -> T.Optional[str]:
        # The logic here is,
        #    1. Check ROCM_PATH/HIP_PATH first, as documented(?)
        #       https://rocm.docs.amd.com/projects/HIPCC/en/latest/migration.html
        #    2. Find amdclang++'s HIP installation location (doesn't work for nvidia)
        #    3. Just guess based on amdclang++'s path
        #    4. Do nothing, amdclang++ figures it out (?)
        for var in ('ROCM_PATH', 'HIP_PATH'):
            value = os.environ.get(var)
            if value and os.path.isdir(value):
                return value
        try:
            _, _, err = Popen_safe(self.exelist_no_ccache + ['-v', '-print-targets'])
        except OSError:
            return None
        match = re.search(r'Found HIP installation:\s*([^\s,]+)', err)
        if match:
            return match.group(1)
        exe = os.path.abspath(os.path.expanduser(self.exelist_no_ccache[0]))
        root = os.path.dirname(os.path.dirname(exe))
        if os.path.basename(root) == 'llvm' and os.path.basename(os.path.dirname(root)) == 'lib':
            root = os.path.dirname(os.path.dirname(root))
        if os.path.isdir(os.path.join(root, 'include')):
            return root
        return None

    def get_hip_include_dirs(self) -> T.List[str]:
        root = self.rocm_root
        if root is not None and os.path.isdir(os.path.join(root, 'include')):
            return [os.path.join(root, 'include')]
        return []

    def get_hip_link_dirs(self) -> T.List[str]:
        root = self.rocm_root
        if root is None:
            return []
        return [d for d in (os.path.join(root, 'lib'), os.path.join(root, 'lib64')) if os.path.isdir(d)]

    def _sanity_check_source_code(self) -> str:
        return r'''
        #include <hip/hip_runtime.h>
        #include <stdio.h>

        __global__ void kernel (void) {}

        int main(void){
            hipError_t err;
            int count, i;
            err = hipGetDeviceCount(&count);
            if(err != hipSuccess){
                fprintf(stderr, "%d\n", (int)err);
                return 1;
            }
            for(i=0;i<count;i++){
                hipDeviceProp_t prop;
                if(hipGetDeviceProperties(&prop, i) == hipSuccess){
                    fprintf(stdout, "%d.%d\n", prop.major, prop.minor);
                }
            }
            fflush(stderr);
            fflush(stdout);
            return 0;
        }
        '''
