# installer for rxprobe, reception diagnostics for the weewx-rtldavis driver
# Distributed under the terms of the GNU Public License (GPLv3)
#
# This is install.py of the WeeWX add-on package "weewx-rxprobe". Package layout:
#   install.py                 (this file)
#   README.md
#   bin/user/rxprobe.py
#   bin/user/rx_report.py

from weecfg.extension import ExtensionInstaller


def loader():
    return RxProbeInstaller()


class RxProbeInstaller(ExtensionInstaller):
    def __init__(self):
        super(RxProbeInstaller, self).__init__(
            version="2.1",
            name='rxprobe',
            description='Reception diagnostics for the weewx-rtldavis (Python) driver: '
                        'per-frequency signal, noise and the cause of every missed packet',
            author="John (auburnweatherlive.com)",
            author_email="",
            data_services='user.rxprobe.RxProbe',
            config={
                'RxProbe': {
                    'mode': 'light',
                },
            },
            files=[('bin/user', ['bin/user/rxprobe.py',
                                 'bin/user/rx_report.py'])]
        )
