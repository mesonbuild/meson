subdir_blueprint_files = files(
    'subdir-toplevel.blp',
    'nested/subdir-nested.blp',
)
subdir_blueprints = gnome.compile_blueprints(
  sources: subdir_blueprint_files,
  preserve_path_from: meson.current_source_dir()
)

assert(subdir_blueprints.to_list().length() == 2)
assert(fs.relative_to(subdir_blueprints[0].full_path(), meson.current_build_dir()) == 'subdir-toplevel.ui')
assert(fs.relative_to(subdir_blueprints[1].full_path(), meson.current_build_dir()) == 'nested/subdir-nested.ui')
