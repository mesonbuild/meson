gen_schema = configure_file(
  input: '../genschema.xml.in',
  output: 'com.github.meson.generated.gschema.xml',
  configuration: {
    'SCHEMA_ID': 'com.github.meson.generated',
    'GREETING': 'Generated',
  },
)

gen_compiled = gnome.compile_schemas(source_dir: gen_schema)

test(
  'generated schema test',
  schemaexe,
  args: [meson.current_build_dir(), 'com.github.meson.generated', 'Generated'],
  depends: gen_compiled,
)
