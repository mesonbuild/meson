## `cpp_std=c++23` and `cpp_std=vc++23` support for MSVC

`cpp_std=c++23` and `cpp_std=vc++23` are now supported with MSVC.
They require MSVC Build Tools 14.52 or newer (`cl` 19.52).
`c++23` passes `/std:c++23 /permissive-`, and `vc++23` passes only `/std:c++23`.
