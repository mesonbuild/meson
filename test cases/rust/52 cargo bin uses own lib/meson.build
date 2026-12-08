project('cargo bin uses own lib', 'rust',
    meson_version: '>= 1.13'
)

cargo = import('rust').workspace()
pkg = cargo.package()
lib = pkg.library()
pkg.override_dependency(declare_dependency(link_with: lib))

# The binary uses the library of the same package without listing it explicitly.
e = pkg.executable()
test('bin uses own lib', e)
