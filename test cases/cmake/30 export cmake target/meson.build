project('CmakeExportTest', 'cpp')

cm = import('cmake')

cm.write_basic_package_version_file(
    name: meson.project_name(),
    version: meson.project_version()
)

conf = configuration_data()
conf.set('MESONTEST_TARGETS_EXPORT_NAME', meson.project_name() + 'Targets')

cm.configure_package_config_file(
    name: meson.project_name(),
    input: 'cmake/config.cmake.in',
    configuration: conf
)

inc_dirs = include_directories(
    'lib',
)

inc_dirs_task = include_directories(
    'dependent_lib',
)

meson_lib_public_args = []

meson_task_public_args = []


meson_lib_public_shared_args = [
    '-DMESON_SAMPLE_SHARED',
]
meson_task_public_shared_args = [
    '-DMESON_TASK_SHARED',
]

meson_mod_public_args = []


if host_machine.system() == 'windows'
    meson_lib_public_args += [
        '-DMESON_SAMPLE_WINDOWS',
    ]
    meson_task_public_args += [
        '-DMESON_TASK_WINDOWS',
    ]
    meson_mod_public_args += [
        '-DMESON_MOD_WINDOWS',
    ]
else
    meson_lib_public_args += [
        '-DMESON_LIB_UNIX',
    ]
    meson_task_public_args += [
        '-DMESON_TASK_UNIX',
    ]
    meson_mod_public_args += [
        '-DMESON_MOD_UNIX',
    ]
endif

subdir('lib')
subdir('dependent_lib')
subdir('module')
subdir('app')
