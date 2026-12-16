#!/usr/bin/env python3

# Check that a generated .qmltypes file declares the given component.

import sys

qmltypes, component = sys.argv[1:]
with open(qmltypes, encoding='utf-8') as f:
    content = f.read()
if f'name: "{component}"' not in content:
    sys.exit(f'{component} is not described in {qmltypes}')
