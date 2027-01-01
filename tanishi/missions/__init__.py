"""Durable missions (F12): a mission and its steps live in the Core State and survive a crash at any point.

`create_mission` writes one. `tanishi.missions.runner` runs them. `python -m tanishi.runner` is the process
launchd keeps alive. Importing this package never opens a database or checks SQLite.
"""
from tanishi.missions.create import create_mission

__all__ = ["create_mission"]
