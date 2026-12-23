"""v0.3 web UI (M2 web part): setup, login, and later the first-boot wizard.

Needs the `onda[web]` extra (starlette, hypercorn, argon2-cffi, segno). Nothing in
here is imported unless `OndaSettings.web_enabled` is true, so a node
without the extra behaves exactly as v0.2.

Modules:
  * `auth`   - password policy, argon2id hashing, setup code, sessions,
               login throttling, `auth.sqlite`;
  * `app`    - the Starlette application and its security middleware;
  * `server` - `WebUI`: wires auth + app and serves them with hypercorn's
               trio worker inside the node's nursery.
"""

from __future__ import annotations

from .server import WebUI

__all__ = ["WebUI"]
