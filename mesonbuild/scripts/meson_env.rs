use std::convert::TryFrom; // rust 1.34 or later
use std::env;
use std::ffi::{OsStr, OsString};
use std::io::ErrorKind;
use std::process::{self, Command};

/// Return the position of the first `=` in `NAME=VALUE`, or `None` if there
/// is no `=` or `NAME` is not a valid variable name.  Valid variable names
/// are an ASCII letter or `_` followed by ASCII alphanumeric or `_`.
fn find_name_end<T: Copy + Into<u16>>(arg: &[T]) -> Option<usize> {
    for (i, &c) in arg.iter().enumerate() {
        let c: u16 = c.into();
        match u8::try_from(c) {
            Ok(b'=') if i > 0 => return Some(i),
            Ok(b'_') | Ok(b'a'..=b'z') | Ok(b'A'..=b'Z') => {}
            Ok(b'0'..=b'9') if i > 0 => {}
            _ => return None,
        }
    }
    None
}

/// Split `KEY=VALUE` at the first `=`, if the key is non-empty.
#[cfg(unix)]
fn parse(arg: &OsStr) -> Option<(OsString, OsString)> {
    use std::os::unix::ffi::{OsStrExt, OsStringExt};
    let bytes = arg.as_bytes();
    let i = find_name_end(bytes)?;
    Some((OsString::from_vec(bytes[..i].to_vec()), OsString::from_vec(bytes[i + 1..].to_vec())))
}

/// Split `KEY=VALUE` at the first `=`, if the key is non-empty.
#[cfg(windows)]
fn parse(arg: &OsStr) -> Option<(OsString, OsString)> {
    use std::os::windows::ffi::{OsStrExt, OsStringExt};
    let wide: Vec<u16> = arg.encode_wide().collect();
    let i = find_name_end(bytes)?;
    Some((OsString::from_wide(&wide[..i]), OsString::from_wide(&wide[i + 1..])))
}

fn main() {
    let mut args = env::args_os().skip(1);
    let mut cmd: Option<OsString> = None;
    let mut vars = Vec::new();

    while let Some(arg) = args.next() {
        if arg == "--" {
            cmd = args.next();
            break;
        }
        match parse(&arg) {
            Some(var) => {
                vars.push(var);
            },
            None => {
                cmd = Some(arg);
                break;
            }
        }
    }

    let cmd = match cmd {
        Some(cmd) => cmd,
        None => {
            eprintln!("usage: env [KEY=VALUE]... CMD [ARGS]...");
            process::exit(125);
        }
    };

    let mut command = Command::new(&cmd);
    command.args(args).envs(vars);

    #[cfg(unix)]
    let err = {
        use std::os::unix::process::CommandExt;
        command.exec()
    };

    #[cfg(windows)]
    let err = match command.status() {
        Ok(status) => process::exit(status.code().unwrap_or(1)),
        Err(err) => err,
    };

    eprintln!("env: '{}': {}", cmd.to_string_lossy(), err);
    process::exit(if err.kind() == ErrorKind::NotFound { 127 } else { 126 });
}
