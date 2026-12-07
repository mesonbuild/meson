# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import os
import subprocess
import typing as T

from ..mesonlib import MesonException


def _make_unescape_dependencies(text: str) -> T.List[str]:
    text = text.replace('\\\r\n', ' ').replace('\\\n', ' ')
    separator = -1
    escaped = False
    for i, char in enumerate(text):
        if char == ':' and not escaped:
            if i == 1 and text[0].isalpha() and text[i + 1:i + 2] in {'/', '\\'}:
                continue
            separator = i
            break
        if char == '\\':
            escaped = not escaped
        else:
            escaped = False
    if separator < 0:
        raise MesonException('Odin produced an invalid Makefile dependency file.')
    body = text[separator + 1:]

    dependencies: T.List[str] = []
    current: T.List[str] = []
    escaped = False
    i = 0
    while i < len(body):
        char = body[i]
        if escaped:
            current.append(char)
            escaped = False
        elif char == '\\':
            escaped = True
        elif char == '$' and i + 1 < len(body) and body[i + 1] == '$':
            current.append('$')
            i += 1
        elif char.isspace():
            if current:
                dependencies.append(''.join(current))
                current = []
        else:
            current.append(char)
        i += 1
    if escaped:
        current.append('\\')
    if current:
        dependencies.append(''.join(current))
    return dependencies


def _make_escape(path: str) -> str:
    return (path.replace('\\', '/')
            .replace('$', '$$')
            .replace('#', '\\#')
            .replace('"', '\\"')
            .replace(' ', '\\ '))


def _add_package_directories(depfile: str, output: str, collection_dirs: T.List[str]) -> None:
    with open(depfile, encoding='utf-8') as f:
        contents = f.read()

    dependencies = _make_unescape_dependencies(contents)
    directories = {
        os.path.normpath(os.path.dirname(path) or '.')
        for path in dependencies
    }
    directories.update(os.path.normpath(path) for path in collection_dirs)
    directories = {path for path in directories if os.path.isdir(path)}
    dependencies.extend(sorted(directories))
    normalized = dict.fromkeys(dependencies)
    with open(depfile, 'w', encoding='utf-8', newline='\n') as f:
        f.write(_make_escape(output) + ': ')
        f.write(' '.join(_make_escape(path) for path in normalized))
        f.write('\n')


def run(args: T.List[str]) -> int:
    if '--' not in args:
        raise MesonException('Odin build helper requires a command after "--".')
    separator = args.index('--')
    if separator < 2 or len(args) <= separator + 1:
        raise MesonException('Odin build helper requires a depfile, output, and compiler command.')

    depfile, output = args[:2]
    collection_dirs = args[2:separator]
    command = args[separator + 1:]
    try:
        result = subprocess.run(command, check=False)
    except OSError as e:
        raise MesonException(f'Could not execute Odin compiler: {e!s}') from e
    if result.returncode != 0:
        if os.path.exists(depfile):
            os.unlink(depfile)
        return result.returncode

    if not os.path.isfile(output):
        if os.path.exists(depfile):
            os.unlink(depfile)
        raise MesonException(f'Odin compiler reported success but did not produce the requested output {output!r}.')

    if not os.path.isfile(depfile):
        raise MesonException(f'Odin compiler did not generate the requested dependency file {depfile!r}.')
    _add_package_directories(depfile, output, collection_dirs)
    return 0
