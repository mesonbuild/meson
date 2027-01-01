## `both_libraries()` objects keep their type in several generic APIs

The object returned by `both_libraries()` objects keeps its type,
instead of returning the target indicated by `default_both_libraries`,
when used as fallback values in `get_variable()`, `dict.get()`,
`array.get()`, or when compared with `array.contains()`.  This
preserves the availability of methods of the `both_libraries()` object
such as `get_shared_lib()` and `get_static_lib()`.
