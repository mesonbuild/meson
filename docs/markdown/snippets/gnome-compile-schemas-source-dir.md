## `gnome.compile_schemas()` has a `source_dir` keyword argument

By default `gnome.compile_schemas()` only compiles the schemas found in the
current source directory. The new `source_dir` keyword argument selects another
input directory, which makes it possible to compile schemas generated at build
time with `configure_file()` or `custom_target()`:

```meson
schema = configure_file(
  input: 'org.example.app.gschema.xml.in',
  output: 'org.example.app.gschema.xml',
  configuration: conf,
)
gnome.compile_schemas(source_dir: schema)
```

It accepts a string, a file, a custom target or a custom target index. Every
`*.gschema.xml` file in that directory is compiled.
