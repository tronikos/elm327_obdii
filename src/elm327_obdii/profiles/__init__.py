"""Profile importers for WiCAN and OBDb.

No built-in profiles are shipped — the integration fetches from
upstream repositories at runtime:

  - **WiCAN**: ``meatpiHQ/wican-fw/vehicle_profiles.json`` (GPL-3.0)
  - **OBDb**: ``github.com/OBDb`` per-vehicle repositories (CC-BY-SA 4.0)

Nothing from the source JSON is persisted or redistributed; only the
resulting :class:`ProfileConfig` is stored in the user's HA config
entry.
"""
