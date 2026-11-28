cm = import('cmake')

meson_mod_private_args = [
    '-DMESON_MOD_EXPORTS'
]

inc_dirs = include_directories(
    '.',
)

install_headers(
    'Module.hh',
    subdir : 'cmake_export/module'
)

lib_mod = shared_module(
    'mesonmod',
    files(
        'Module.cc',
    ),
    include_directories : inc_dirs,
    cpp_args : meson_mod_public_args + meson_mod_private_args,
    install : true
)

target_mod_info = {
    'interface_include_dirs': ['include/cmake_export/module'],
    'interface_compile_defs': meson_mod_public_args,
    'interface_compile_opts': [],
    'interface_link_opts': [],
    'interface_link_libraries': [],
    'interface_internal_dependencies': []
}

cm.export_target(
    target: lib_mod,
    namespace: 'MesonTest',
    target_info: target_mod_info
)
