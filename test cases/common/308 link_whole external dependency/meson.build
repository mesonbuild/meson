project('link_whole external dependency', 'c')

zlib = dependency('zlib', required : false)
if not zlib.found()
  error('MESON_SKIP_TEST: zlib not found')
endif

# libhelper uses an external dependency.  The executables must link to zlib
# even if libhelper is included in another static library.
helper = static_library('helper', 'helper.c', dependencies : zlib)

outer_whole = static_library('outer_whole', 'outer.c', link_whole : helper)
exe = executable('prog-link-whole', 'main.c', link_with : outer_whole)
test('link_whole', exe)

# An installed static library promotes link_with of an internal library to link_whole.
outer_install = static_library('outer_install', 'outer.c', link_with : helper, install : true)
exe = executable('prog-installed', 'main.c', link_with : outer_install)
test('installed', exe)
