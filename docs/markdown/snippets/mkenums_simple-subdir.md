---
kind: feature
---

`gnome.mkenums_simple()` now accepts a `subdir` keyword argument to install the
generated header into a subdirectory of the include directory, matching the
behaviour of `install_headers()`. It is mutually exclusive with `install_dir`.