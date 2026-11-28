cm = import('cmake')

app_sources = files(
    'entry.cc',
)

inc_dirs_both = [
    inc_dirs,
    inc_dirs_task,
]

app = executable(
    'mesonapp',
    app_sources,

    include_directories : inc_dirs_both,
    cpp_args : meson_lib_public_args + meson_task_public_args,
    link_with : [dependent_lib],
    install : true,
    install_dir : get_option('bindir')
)

cm.export_target(
    target: app,
    namespace: 'MesonLib',
    target_info: {
        'interface_internal_dependencies': ['MesonTest::task']
    }
)
