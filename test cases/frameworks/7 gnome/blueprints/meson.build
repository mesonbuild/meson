blueprint_compiler = dependency('blueprint-compiler', required : false)
if not blueprint_compiler.found()
  error('MESON_SKIP_TEST: blueprint-compiler not installed')
endif

gtk4_dep = dependency('gtk4', required : false)
if not gtk4_dep.found()
  error('MESON_SKIP_TEST: gtk4 not installed')
endif

gnome = import('gnome')
fs = import('fs')

blueprint_files = files(
    'example-toplevel.blp',
    'nested/example-nested.blp',
)
blueprints = gnome.compile_blueprints(sources: blueprint_files)

assert(blueprints.to_list().length() == 2)
assert(fs.relative_to(blueprints[0].full_path(), meson.current_build_dir()) == 'example-toplevel.ui')
assert(fs.relative_to(blueprints[1].full_path(), meson.current_build_dir()) == 'example-nested.ui')

subdir('subdir')
