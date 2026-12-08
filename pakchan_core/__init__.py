"""Pakchan's code. pakchan.py is the app: the window shell and the start-up.

    model, config, util, net, versions   the base: used by everything else
    system/      what is installed on this computer, and updates
    changelog/   where release notes come from and how they are read
    ui/          the GTK window parts and the tray icon

Layers: base <- system <- changelog <- ui. Nothing imports upwards.
"""

import logging

# The app (pakchan.py) decides where log lines go (util.setup_logging); until then, stay silent.
logging.getLogger("pakchan").addHandler(logging.NullHandler())
