## clang-cl and icx can link through the compiler driver

When `<lang>_ld` is set to the compiler itself, for example
`cpp_ld = 'icx'`, clang-cl or icx run the link step instead of Meson
invoking the linker directly. This is needed for SYCL offload
(`-fsycl`) with icx and for AddressSanitizer with clang-cl. See
[Linking through clang-cl or icx](howtox.md#linking-through-clang-cl-or-icx).
