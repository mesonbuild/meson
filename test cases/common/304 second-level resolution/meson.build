project('b0rken', 'c', version: '1.0', default_options: ['default_library=both'])
foo = both_libraries('foo', 'foo.c')

build_target('bt_both', 'b.c', target_type: 'both_libraries', link_whole: foo)
build_target('bt_lib', 'b.c', target_type: 'library', link_whole: foo)
build_target('bt_static', 'b.c', target_type: 'static_library', link_whole: foo)
build_target('bt_shared', 'b.c', target_type: 'shared_library', link_whole: foo)
build_target('bt_exe', 'exe.c', target_type: 'executable', link_whole: foo)

both_libraries('both', 'b.c', link_whole: foo)
library('lib', 'b.c', link_whole: foo)
static_library('static', 'b.c', link_whole: foo)
shared_library('shared', 'b.c', link_whole: foo)
executable('exe', 'exe.c', link_whole: foo)

# Generic object APIs must preserve second-level holders.
assert(get_variable('missing', foo).get_shared_lib().full_path() != '')

both_array = [foo]
both_dict = {'foo': foo}
assert(both_array.get(0).get_shared_lib().full_path() != '')
assert(both_array.get(1, foo).get_shared_lib().full_path() != '')
assert(both_dict.get('foo').get_shared_lib().full_path() != '')
assert(both_dict.get('missing', foo).get_shared_lib().full_path() != '')
assert(both_array.contains(foo))
