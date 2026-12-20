---
title: Release 1.13.0
short-description: Release notes for 1.13.0
...

# New features

Meson 1.13.0 was released on 20 December 2026
## New `b_freestanding` base option

The new `b_freestanding` base option tells supported compilers that targets do
not assume a hosted standard library. GCC-compatible C-family compilers receive
`-ffreestanding`, while clang-cl receives `/clang:-ffreestanding`.

For Rust targets, the option declares that the crate uses `#![no_std]`. Meson
uses this information when determining the native libraries required by Rust
static libraries. Meson does not add the crate attribute itself.

## Added support for buildcache

Meson now recognizes [BuildCache](https://gitlab.com/bits-n-bites/buildcache)
as a compiler wrapper, so setting e.g. `CC="buildcache cc"` works like it
already does for Ccache and sccache. BuildCache is also auto-detected
alongside Ccache and sccache, and is used as a fallback after both of those
when no compiler is specified explicitly.

## Support for `workspace.exclude` in Cargo manifests

Directories that are listed in the `workspace.exclude` field of `Cargo.toml`
are not treated as workspace members anymore.  Such packages can still be
used through a `path` dependency, as long as they are placed directly in the
`subprojects` directory.  This allows using nested workspaces if needed.

## CMake command wrappers accept arguments with backslashes

CMake subprojects can now configure `add_custom_command()`,
`add_custom_target()`, and `set_property()` calls whose arguments contain
backslashes. Meson's preload wrappers previously expanded those arguments a
second time, which could reject valid values such as regular expression
backreferences during configuration.

## The `cython_args` option is passed to the Cython compiler

The `cython_args` built-in option, set with `-Dcython_args=...` or in a machine
file, was ignored when translating `.pyx` files to C.  It is now added to the
Cython command line, together with the `cython_args` keyword argument of the
target.

## A dictionary key named `kwargs` is no longer expanded

A dictionary literal such as `{'kwargs': {'env': {'CFLAGS': '-DFOO'}}}` used to
be evaluated as if `kwargs` were the special keyword argument of function
calls, and the value of the dictionary was replaced with the contents of the
nested dictionary.  The `kwargs` key is now a normal key in dictionary
literals, and is only special in the arguments of a function or method call.
This also makes it possible to write `func(kwargs: d['kwargs'])`.

## BuildTarget now has an `embed_directories` keyword argument

This provides an include_directories like path for the c23 and c++26 `#embed`
preprocessor directive.

## New search order for `find_program()`

`find_program()` searches for programs in machine files and in the system;
starting with Meson 1.13.0, the search process is applied separately for
each name passed to the function:

- If the first name is defined in a machine file, Meson uses that entry.

- Otherwise, Meson searches for the first name in the project's source tree,
  the directories listed in `dirs:`, and `PATH`.

- If the program is not found or does not satisfy the requested version,
  Meson tries the next name.

Previous versions of Meson looked for all names in the machine files first.
Meson never searched for the program in the system if the machine file
pointed to one of the programs, using the program in the machine file
even if it did not satisfy the version requirement in `meson.build`.
Likewise, if no name was in a machine file, the search stopped at the first
name found in the system, even if a later name would have satisfied the
version requirement.

## Target introspection reports all direct target dependencies

The `depends` entry in `intro-targets.json` now reports direct target
dependencies from target inputs, generated sources, extracted objects,
internal linking, and explicit `depends` arguments. Previously it only
reported the `dependencies` attribute used by alias and run targets, so most
build target and custom target dependencies were omitted.

## Added support for IBM i

Meson now recognizes IBM i (also known as OS/400) when it is running
in the PASE environment.  `host_machine.system()` returns `'aix'`
because the user space is the same as AIX, but  `host_machine.kernel()`
returns `'os400'` to tell the two systems apart.

## `import std` with MSVC uses the arguments of the targets

With the `cpp_importstd` option and the MSVC compiler, meson now builds the
module with the arguments of the targets that matter to the compiler when it
imports the module: the C runtime, the character set, the C++ standard, the
exception and floating point options, the macros read by the standard library,
and so on. This prevents reporting a C505 warning, which would become an error
if using `werror`. Arguments that do not matter, such as warnings, optimization
and include directories, are ignored. A module is built for each different set
of arguments, and shared by the targets that have the same one, so the files in
the build directory are named `std.<id>.ifc`.

The module is no longer built through a compiler cache, which cannot restore it.

## meson introspect now provides info about meson_version in project()

The `meson_version` field is specified in [[project]] and is conceptually part
of --projectinfo, so it is now exposed as an additional json key.

It is sometimes necessary for redistributors to ask a much more specific
question: "what is the minimum version requirement assuming meson's backwards
compatibility policy". Although `meson_version` supports constraints other than
`>=`, it is not typically expected to be necessary. With `meson introspect --minimum-meson-version`
it is now possible to retrieve the version number if and only if it represents a
`>=` constraint. This can then be directly filled in or compared against the
dependency requirements of third-party packaging ecosystems, such as linux
distribution recipes. Examples include Gentoo ebuild warning lints, or the RPM
`%generate_buildrequires`.

## Per-subproject options are included in buildoptions introspection

`meson introspect --buildoptions` and `meson-info/intro-buildoptions.json`
now contain rows for per-subproject options in configured build
directories: non-yielding builtin options get one row per subproject
(e.g. `sub:warning_level`), and options with a per-subproject value set
(e.g. via `-Dsub:c_args=...`) are reported with the value in effect for
that subproject.

## Added support for kache

Meson now recognizes [kache](https://github.com/kunobi-ninja/kache) as
a compiler wrapper, so setting e.g. `CC="kache cc"` works like it
already does for Ccache and sccache. Unlike those, kache is not
auto-detected, because it must be invoked with a compiler subcommand
(`kache cc`, `kache c++`, ...) rather than in front of an arbitrary
compiler.

## `meson format` suppression directives

`meson format` now leaves untouched the lines between
`# meson-format off` and `# meson-format on` comments. When
`# meson-format off` is not followed by `# meson-format on`, formatting
is disabled until the end of the file. `muon fmt`'s `# fmt: off` and
`# fmt: on` directives are also recognized.

```meson
# meson-format off
sources = files(
  'a.c',      'b.c',
  'c.c',      'd.c',
)
# meson-format on
```

## sticky_parens format option

A new `sticky_parens` option for the `meson format` command now sticks the
parentheses to the outer expression instead of putting them on their own line,
and double-indents continuation lines of the expression.

With `sticky_parens = false` (default):

```meson
if (
    host_machine.system() == 'windows'
    or host_machine.system() == 'cygwin'
    or host_machine.system() == 'darwin'
)
    message('...')
endif
```

With `sticky_parens = true`:

```meson
if (host_machine.system() == 'windows'
        or host_machine.system() == 'cygwin'
        or host_machine.system() == 'darwin')
    message('...')
endif
```

## `cpp_rtti` is honored for Objective-C++

The `cpp_rtti` option is now respected when compiling Objective-C++
sources. Setting `cpp_rtti=false` passes `-fno-rtti` for `.mm` files,
just like it already did for C++ sources.

## `meson.override_find_program` can be called multiple times for the same name and program

Meson now allows overriding the same program twice if both calls refer
to the same executable.  This makes it easier to override a program
for both `native: true` and `native: false`, if its output is
target-independent.

## Allow using generator with any [[@build_tgt]] object

Passing any build target to `generator.process()` is now allowed.

## Added support for the QNX qcc/q++ compiler driver

Meson can now detect and use `qcc` and `q++`, the C and C++ compiler drivers shipped with the
QNX Software Development Platform (SDP), and recognizes QNX as a target platform.  See
[Platform notes](Platform-notes.md#qnx) for cross compilation setup and known limitations.

## Jar files are now installed reproducibly

Installing a jar target used to invoke the `jar` tool to strip the
`Class-Path` attribute from its manifest, even when there was none.
This replaced the manifest's timestamp inside the jar with the time of
installation, so two builds of the same sources produced different
installed jars.

Manifests are now edited with Python's `zipfile` module instead. Jars
without a `Class-Path` attribute are installed unmodified, and when the
attribute has to be stripped, all entry metadata such as timestamps is
preserved. As a side effect, the `jar` binary is no longer needed at
install time.

## `meson.can_run_host_binaries()` now accounts for Rosetta 2 on Apple Silicon

Previously, when cross-compiling for `x86_64` on an `aarch64` Mac,
[[meson.can_run_host_binaries]] (and the underlying `needs_exe_wrapper`
logic) always returned `false`, even though Rosetta 2 lets these Macs
execute `x86_64` binaries directly. Meson now detects whether Rosetta 2
is installed and, if so, reports that `x86_64` host binaries can run
natively without requiring an `exe_wrapper`.

## `compiler.run()` results are marked as not compiled if the program fails

When the program given to `compiler.run()` was built successfully but exited with a nonzero
status, the `compiled()` method of the result used to return `true`.  It now returns `false`,
as it does for a program that does not compile.  For backwards compatibility you can
still check for zero `returncode()`, in addition to checking for `compiled()` being `true`.

## Rust now supports the `has_define` method

This method returns true if the given cfg (either a valueless symbol, or
`name="value"`) is defined, else false is returned. Rust does not support
`get_define`.

## New Rust compiler options matching Cargo profile keys

Several new per-machine Rust compiler options have been added so that the
settings found in a Cargo `[profile]` section can be expressed natively:

- `rust_panic` (`none`, `unwind`, `abort`): selects the panic strategy
  (`-C panic=`).  It is ignored for `dylib` and `proc-macro` crates, which must
  always unwind.
- `rust_overflow_checks` (`true`, `false`): toggles runtime integer overflow
  checks (`-C overflow-checks=`).
- `rust_codegen_units` (integer, `0` to use the compiler default): number of
  code generation units to split a crate into (`-C codegen-units=`).
- `rust_incremental` (`true`, `false`): enables incremental compilation
  (`-C incremental=`).
- `rust_incremental_cache_dir` (path): directory used to store the incremental
  compilation data.  When left empty a per-target directory under the build
  directory is used.

The remaining Cargo profile keys map onto existing built-in options:
`opt-level` to `optimization`, `debug` to `debug`, `debug-assertions`
to `b_ndebug` and `lto` to `b_lto`.

The Cargo workspace object will also add these automatically based on
the value of another new option, `rust_cargo_profile`.

## Added support for the Small Device C Compiler (SDCC)

Meson can now detect and use `sdcc` to compile C code for small 8-bit
microcontrollers.  Static libraries are created with `sdar`, and executables are
produced in the Intel HEX (`.ihx`) format, along with a `.cdb` debug file when
`debug` is enabled.  The new CPU families `f8`, `hc08`, `mcs51`, `padauk`,
`stm8` and `z80` are recognized in cross files.

SDCC selects the target architecture with the `-m` option, which must be
passed both when compiling and when linking.  Add it to the `c` entry of the
`[binaries]` section so that it is used for all invocations of the compiler.
See `cross/sdcc-mcs51.txt` for an example:

```ini
[binaries]
c = ['sdcc', '-mmcs51']

[host_machine]
system = 'bare metal'
cpu_family = 'mcs51'
cpu = 'mcs51'
endian = 'little'
```

## `c_std=clatest` support for MSVC

The option enables all currently implemented compiler and standard library
features proposed in the next draft C standard, as well as some in-progress and
experimental features.

## `structured_sources()` is now checked and copies files when needed

A bugs in `structured_sources()` has been fixed which can cause a Rust
target to be built from a different set of files than before.
In particular, the check to detect whether source files have to be copied
to the build directory was previously wrong, and calls that only move
around source files require Meson 1.13.0 or newer.  For example:

```meson
structured_sources(['main.rs'], {'foo': 'linux/foo.rs'})
```

did not place `linux/foo.rs` in `foo.rs`, and `mod foo;` failed to compile.
The layout is now the same whether the structure contains generated
files or not, and files are copied requested layout differs from the
layout in the source directory.

## Per-subproject language arguments are now applied

Compiler and linker arguments set for a specific subproject, for example
`-Dsub:c_args=-DFOO` on the command line or `c_args` in the
`default_options` of a `subproject()` call, are now added to the compile
and link commands of that subproject's targets. Previously such values
were accepted and stored but silently ignored.

Similarly, `<lang>_args` and `<lang>_link_args` entries in a target's
`override_options` now take effect.

In all cases the per-subproject or per-target value replaces the global
value (including flags coming from environment variables such as
`CFLAGS`), it is not appended to it. This matches what
`get_option('c_args')` already returned inside a subproject.

## TAP tests report how many subtests were skipped

The result line of a TAP test now reports how many of its subtests were
skipped, so environment-gated subtests no longer disappear silently from
a passing test:

    1/1 project:gated OK              0.02s   21 subtests passed, 5 skipped

## Failing TAP tests list their subtests in the summary of failures

The summary of failures, printed with `--print-errorlogs` or `--verbose`,
now lists the failing and skipped subtests of each failing TAP test, both
on the console and in `testlog.txt`. On the console, `--verbose` lists all
subtests, including the passing ones:

    Summary of Failures:

    1/1 project:mixed FAIL            0.02s   2/3 subtests passed, 1 skipped
      ▶ sub-fail      FAIL
      ▶ sub-skip      SKIP

## Use `werror` for `gnome.generate_gir(fatal_warnings:)`

If `fatal_warnings` is not passed to `gnome.generate_gir()`, the value of
the `werror` option is now read to determine whether to turn it on.
Explicitly passing `fatal_warnings: true` or `fatal_warnings: false`
still takes precedence over `werror`.

## Wild linker is now supported on Linux

When `CC_LD` environment variables is set to `wild`, Meson will configure GCC 16+ or Clang
to use Wild as the linker on Linux. You should expect to see line like this in the output:
`C linker for the host machine: cc ld.wild 0.10.0` confirming that Wild was picked up.

## Only shared libraries are added to `PATH` for tests and `meson devenv` on Windows

On Windows, the directories of the shared libraries that an executable links to
are added to `PATH` when running tests and in `meson devenv`.  The directories
of other targets listed in `depends` or in the test arguments, for example
a `custom_target()`, were also added.  This was not intended and could cause
the wrong DLL to be found.  Now only the directories containing
`shared_library()` targets, and the shared libraries that they depend on, are
added.

A project that relied on a `custom_target()` output directory being in `PATH`
should add that directory to the test environment explicitly.

