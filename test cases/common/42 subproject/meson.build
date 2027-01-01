project('subproj user', 'c',
  version : '2.3.4',
  license : 'mylicense',
  # also grab the meson license to test monorepo support
  license_files: ['mylicense.txt', '../../../COPYING'],
)

assert(meson.project_name() == 'subproj user', 'Incorrect project name')

sub = subproject('sublib', version : '1.0.0')
assert(sub.found())

if meson.project_version() != '2.3.4'
  error('Incorrect master project version string:' + meson.project_version())
endif

if meson.is_subproject()
  error('Claimed to be a subproject even though we are the master project.')
endif

inc = sub.get_variable('i')
lib = sub.get_variable('l')

e = executable('user', 'user.c', include_directories : inc, link_with : lib, install : true)
test('subdirtest', e)

meson.install_dependency_manifest('share/sublib/sublib.depmf')

unknown_var = sub.get_variable('does-not-exist', [])
if unknown_var != []
  error ('unexpected fallback value for subproject.get_variable()')
endif

meson.override_find_program('local_prog', files('user.c'))
local_prog = find_program('local_prog')
assert(sub.get_variable('does-not-exist', local_prog).version() == '2.3.4')

unusedsub = subproject('subunused', required: get_option('disabled_feature'))
assert(not unusedsub.found())
