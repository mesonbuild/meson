custom_schema = custom_target(
  'custom-schema',
  input: '../genschema.xml.in',
  output: 'com.github.meson.custom.gschema.xml',
  command: [py3, '@CURRENT_SOURCE_DIR@/../gencustom.py', '@INPUT@', '@OUTPUT@'],
)
