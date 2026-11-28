cm = import('cmake')

meson_lib_private_args = []
meson_lib_private_shared_args = [
    '-DMESON_SAMPLE_EXPORTS'
]

install_headers(
    'Sample.hh',
    subdir : 'cmake_export/sample'
)

export_list = meson_lib_public_args
export_list_shared = meson_lib_public_args + meson_lib_public_shared_args

sources = files(
    'Sample.cc',
)

lib = both_libraries(
    'sample',
    sources,
    include_directories : inc_dirs,
    cpp_static_args : meson_lib_public_args + meson_lib_private_args,
    cpp_shared_args : meson_lib_public_args + meson_lib_private_args + meson_lib_public_shared_args + meson_lib_private_shared_args,
    install : true
)

target_info = {
    'static': {
        'interface_include_dirs': ['include/cmake_export/sample'],
        'interface_compile_defs': export_list,
        'interface_compile_opts': [],
        'interface_link_opts': [],
        'interface_link_libraries': [],
        'interface_internal_dependencies': []
    },
    'shared': {
        'interface_include_dirs': ['include/cmake_export/sample'],
        'interface_compile_defs': export_list_shared,
        'interface_compile_opts': [],
        'interface_link_opts': [],
        'interface_link_libraries': [],
        'interface_internal_dependencies': []
    }
}

cm.export_target(
    target: lib.get_shared_lib(),
    namespace: 'MesonTest',
    target_info: target_info['shared']
)

cm.export_target(
    target: lib.get_static_lib(),
    namespace: 'MesonTest',
    target_suffix: '_static',
    target_info: target_info['static']
)
