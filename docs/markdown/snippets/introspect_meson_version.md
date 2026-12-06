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
