project('doctest link_whole', 'c', 'rust', meson_version: '>=1.8.0')

rust = import('rust')

rustdoc = find_program('rustdoc', required: false)
if not rustdoc.found()
  error('MESON_SKIP_TEST: rustdoc not found')
endif

clib = static_library('clib', 'clib.c')
rlib = static_library('doctest_link_whole', 'lib.rs', link_whole: clib)

# The doctest must not link clib a second time.
rust.doctest('doctest with link_whole', rlib)
