#!/usr/bin/env python3

import sys

template, output = sys.argv[1:3]

with open(template, encoding='utf-8') as f:
    data = f.read()

data = data.replace('@SCHEMA_ID@', 'com.github.meson.custom').replace('@GREETING@', 'Custom')

with open(output, 'w', encoding='utf-8') as f:
    f.write(data)
