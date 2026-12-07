project('odin-collections', 'odin')

python = find_program('python3', 'python', required: true)
generated_package = custom_target(
  'generated-collection-package',
  output: 'generatedmath.odin',
  build_subdir: 'generated_collection/generatedmath',
  command: [
    python,
    '-c',
    'from pathlib import Path; import sys; Path(sys.argv[1]).write_text("package generatedmath" + chr(10) + "answer :: 2" + chr(10))',
    '@OUTPUT@',
  ],
)

generated_collection_dir = join_paths(meson.current_build_dir(), 'generated_collection')
collections_dep = declare_dependency(
  sources: generated_package,
  odin_collections: {
    'generated': generated_collection_dir,
    'subsource': 'packages/shared',
  },
)
