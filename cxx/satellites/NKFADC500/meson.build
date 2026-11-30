# SPDX-FileCopyrightText: 2026 DESY and the Constellation authors
# SPDX-License-Identifier: CC0-1.0

if not get_option('satellite_nkfadc500')
  subdir_done()
endif

nkfadc500_sdk = get_option('nkfadc500_sdk')
if not import('fs').is_absolute(nkfadc500_sdk)
  error('Set -Dnkfadc500_sdk to the absolute path to the Notice Korea SDK')
endif

notice_include = include_directories(nkfadc500_sdk / 'include', is_system: true)
notice_libusb = dependency('libusb-1.0', include_type: 'system')
notice_libs = []
foreach lib : ['NoticeMINITCB_V2', 'usb3com', 'nkusb']
  notice_libs += [cpp.find_library(lib, dirs: [nkfadc500_sdk / 'lib'])]
endforeach

notice_dep = declare_dependency(
  include_directories: notice_include,
  dependencies: notice_libs + [notice_libusb],
)

satellites_to_build += [['NKFADC500', files('NKFADC500Satellite.cpp'), [notice_dep]]]
