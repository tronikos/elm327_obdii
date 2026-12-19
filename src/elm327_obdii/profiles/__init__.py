"""Profile importers and fetchers for WiCAN and OBDb.

No built-in profiles are shipped — callers fetch vehicle profiles from
upstream repositories at runtime:

  - **WiCAN**: ``meatpiHQ/wican-fw/vehicle_profiles.json`` (GPL-3.0)
  - **OBDb**: ``github.com/OBDb`` per-vehicle repositories (CC-BY-SA 4.0)

Nothing from the source JSON is bundled or redistributed; importers
translate upstream definitions into :class:`elm327_obdii.ProfileConfig`
instances.
"""
