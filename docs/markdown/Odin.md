---
title: Odin
short-description: Working with Odin in Meson
...

# Using Odin with Meson

Meson supports the Odin language with the Ninja backend. Each Odin executable,
static library, or shared library target represents one Odin package directory.
The `.odin` sources listed for a target must belong to that same directory;
Odin resolves imports from the entry package using its normal package rules.

```meson
project('example', 'odin')

app = executable('example', 'main.odin')
test('example', app)
```

Imported package sources are discovered by Odin and recorded in its exported
Make dependency file. Meson gives those files to Ninja as dependencies, and
also tracks their containing directories so adding a source file to an imported
package triggers a rebuild.

Use `odin_collections` to make additional Odin package collections available to
a target:

```meson
app = executable(
  'example',
  'main.odin',
  odin_collections: {
    'local': 'packages/local',
  },
)
```

The collection name maps to a directory, and imports use Odin's usual
`collection:package` syntax. Relative paths are resolved from the directory
where `odin_collections` is declared; absolute paths, including build-directory
paths, are also accepted. The directory may be generated during the build, but
its generated files must be explicit target dependencies (for example through
`declare_dependency(sources: generated_files, odin_collections: ...)`).

`declare_dependency()` also accepts `odin_collections`. Those mappings propagate
through nested dependencies and subprojects to Odin targets. Identical
name-and-path mappings are deduplicated; conflicting paths for one name are
configuration errors. Names are case-sensitive Odin identifiers, and Odin's
reserved collection names (`_`, `core`, `vendor`, and `system`) cannot be
redefined. Collection mappings are target-scoped and do not change project-wide
compiler options.

Odin targets are compiled as whole packages rather than as independent source
files. `structured_sources` and sources from multiple package directories are
not supported. Cross builds are limited to target triples supported by the
installed Odin compiler. Meson reports a build error if Odin does not produce
the requested target artifact.

Meson passes target link arguments to Odin's compiler driver. As with other Odin
builds, the availability of native linkers and libraries depends on the
installed Odin toolchain.
