"""Private values for the portable scripts in bin/: which houses, repos and machines this fleet has.

    CONFIG = fleet_overlay.load('daily')      # factory/overlay/bin-daily.json, or {} when there is none

The scripts are public and those files are not, so without them a script runs on its own generic defaults.
SISO_OVERLAY names another place: a file, a folder of bin-<name>.json files, or a checkout that has factory/overlay.
Set it to 0, none or nothing at all to run without private values. bin/siso-map.mjs reads the same files in JavaScript.
"""
import json
import os

ROOT = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
OFF = ('', '0', 'false', 'none', os.devnull)


def path_of(name):
    """The file for one script, or None when the overlay is switched off or has no such file."""
    place, file = os.environ.get('SISO_OVERLAY', ROOT).strip(), f'bin-{name}.json'
    if place.lower() in OFF:
        return None
    place = os.path.expanduser(place)
    tries = (place, os.path.join(place, 'factory', 'overlay', file), os.path.join(place, file))
    return next((p for p in tries if os.path.isfile(p)), None)


def load(name):
    """The script's private values. A file that is there but cannot be read is an error, never taken for no file."""
    path = path_of(name)
    if path is None:
        return {}
    with open(path, encoding='utf-8') as f:
        try:
            return json.load(f)
        except ValueError as e:
            raise ValueError(f'{path} is not valid JSON: {e}') from e
