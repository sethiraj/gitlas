"""Gitlas Server: the organisation deployment of Gitlas.

Layering (enforced by ``tests/test_layering.py``):

* ``gitlas_server`` may import ``gitlas``; ``gitlas`` never imports ``gitlas_server``.
  The core stays a library anyone can embed without a database or a web framework.
* ``gitlas_server`` never imports graphify. Extraction is the core's business and goes
  through ``gitlas.compat`` like everything else.

Processes:

* ``api``    -- FastAPI. Reads the vault, never writes it.
* ``worker`` -- the only process that writes the vault (clone, fetch, sync, link).
* Postgres   -- the control plane: jobs, secrets (encrypted), settings, audit.
"""

from gitlas import __version__

__all__ = ["__version__"]
