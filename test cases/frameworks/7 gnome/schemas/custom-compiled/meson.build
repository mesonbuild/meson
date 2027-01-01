custom_compiled = gnome.compile_schemas(source_dir: custom_schema)

test(
  'custom target schema test',
  schemaexe,
  args: [meson.current_build_dir(), 'com.github.meson.custom', 'Custom'],
  depends: custom_compiled,
)
