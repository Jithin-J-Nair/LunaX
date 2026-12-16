"""Freefall for Windows 11 — the app client (protocol v1).

The brain plans; this client captures the screen, streams frames to the brain,
executes the brain's computer.commands through freefall's own Windows
primitives (SendInput, low-level hooks, mss, DPI-aware display enumeration),
and hosts the MCP control channel so Claude / ChatGPT / Gemini drive the same
session.
"""

__version__ = "0.1.0"
