cm = import('cmake')

meson_task_private_args = []
meson_task_private_shared_args = [
    '-DMESON_TASK_EXPORTS'
]

export_task_list = meson_task_public_args
export_task_list_shared = meson_task_public_args + meson_task_public_shared_args

inc_dirs_task = [
    inc_dirs,
    inc_dirs_task,
]

sources = files(
    'Task.cc',
)

install_headers(
    'Task.hh',
    subdir : 'cmake_export/task'
)

dependent_lib = both_libraries(
    'task',
    sources,
    include_directories : inc_dirs_task,
    link_with: lib,
    cpp_static_args : meson_task_public_args + meson_task_private_args,
    cpp_shared_args : meson_task_public_args + meson_task_private_args + meson_task_public_shared_args + meson_task_private_shared_args,
    install : true
)

target_task_info = {
    'static': {
        'interface_include_dirs': ['include/cmake_export/task'],
        'interface_compile_defs': export_task_list,
        'interface_compile_opts': [],
        'interface_link_opts': [],
        'interface_link_libraries': [],
        'interface_internal_dependencies': ['MesonTest::sample']
    },
    'shared': {
        'interface_include_dirs': ['include/cmake_export/task'],
        'interface_compile_defs': export_task_list_shared,
        'interface_compile_opts': [],
        'interface_link_opts': [],
        'interface_link_libraries': [],
        'interface_internal_dependencies': ['MesonTest::sample']
    }
}

cm.export_target(
    target: dependent_lib.get_shared_lib(),
    namespace: 'MesonTest',
    target_info: target_task_info['shared']
)

cm.export_target(
    target: dependent_lib.get_static_lib(),
    namespace: 'MesonTest',
    target_suffix: '_static',
    target_info: target_task_info['static']
)
