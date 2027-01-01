project('link args override options', 'c', 'cpp')

c_filtered = []
foreach a : get_option('c_link_args')
  if a != '-Lmeson-canary-libdir'
    c_filtered += a
  endif
endforeach

cpp_filtered = []
foreach a : get_option('cpp_link_args')
  if a != '-Lmeson-canary-libdir'
    cpp_filtered += a
  endif
endforeach

shared_library('c_over', 'c_over.c', override_options : {'c_link_args' : c_filtered})
shared_library('c_keep', 'c_keep.c')
shared_library('cpp_over', 'cpp_over.cpp', override_options : {'cpp_link_args' : cpp_filtered})
shared_library('cpp_keep', 'cpp_keep.cpp')
