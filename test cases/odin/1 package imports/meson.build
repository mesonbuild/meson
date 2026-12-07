project('odin-package-imports', 'odin')

collections = subproject('collections')
app = executable(
  'odin-package-imports',
  'main.odin',
  dependencies: collections.get_variable('collections_dep'),
  odin_collections: {
    'local': 'packages/local',
    'generated': collections.get_variable('generated_collection_dir'),
  },
)
test('odin-package-imports', app)
