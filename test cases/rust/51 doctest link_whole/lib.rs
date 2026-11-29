extern "C" {
    fn c_value() -> i32;
}

/// ```
/// assert_eq!(doctest_link_whole::value(), 42);
/// ```
pub fn value() -> i32 {
    unsafe { c_value() }
}
