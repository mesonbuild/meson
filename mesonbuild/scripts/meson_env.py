import os
import re
import subprocess
import sys


NAME = re.compile(r'[A-Za-z_][A-Za-z0-9_]*=')


def main() -> None:
    args = iter(sys.argv[1:])

    for arg in args:
        if arg == '--':
            cmd = next(args)
            break
        m = NAME.match(arg)
        if not m:
            cmd = arg
            break
        name = arg[:m.end() - 1]
        value = arg[m.end():]
        # os.environ upper-cases variable names on Windows.
        os.putenv(name, value)
    else:
        print('usage: env [NAME=VALUE]... CMD [ARGS]...', file=sys.stderr)
        sys.exit(125)

    try:
        # Windows has no exec().
        sys.exit(subprocess.run([cmd, *args]).returncode)
    except OSError as err:
        print(f'env: \'{cmd}\': {err.strerror}', file=sys.stderr)
        sys.exit(127 if isinstance(err, FileNotFoundError) else 126)


if __name__ == '__main__':
    main()
