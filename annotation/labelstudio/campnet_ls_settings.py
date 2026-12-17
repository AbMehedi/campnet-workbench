"""Label Studio settings for the CampNet copies (ADR 0009).

All copies are served from one Tailscale host name on different ports. Browsers keep cookies
per host name, not per port, so with the default names every copy overwrote the others' login
and CSRF cookies. Each copy gets its own cookie names, taken from CAMPNET_LS_INSTANCE.

Label Studio's settings module reads django.conf.settings while it is still being imported
(Sentry set-up). If DJANGO_SETTINGS_MODULE named this file at that moment, Django would load
this half-imported module and fail. So the stock module is named while it loads, and this one
again afterwards; Django then builds the final settings from this complete module.
"""

import os
import re

_instance = os.environ["CAMPNET_LS_INSTANCE"]
if not re.fullmatch(r"[a-z0-9]+", _instance):
    raise RuntimeError("CAMPNET_LS_INSTANCE must be lowercase letters and digits")

_SELF = os.environ["DJANGO_SETTINGS_MODULE"]
os.environ["DJANGO_SETTINGS_MODULE"] = "label_studio.core.settings.label_studio"
try:
    from label_studio.core.settings.label_studio import *  # noqa: F403
finally:
    os.environ["DJANGO_SETTINGS_MODULE"] = _SELF

SESSION_COOKIE_NAME = f"{_instance}_sessionid"
CSRF_COOKIE_NAME = f"{_instance}_csrftoken"

# Served only over https (Tailscale) or from 127.0.0.1, which browsers treat as secure.
SESSION_COOKIE_SECURE = True
CSRF_COOKIE_SECURE = True

# No error reports to Heartex's Sentry: the stock defaults point at it, from the server and from
# the browser. compose.yaml also blanks them; this keeps them off if that is ever lost.
SENTRY_DSN = ""
FRONTEND_SENTRY_DSN = ""
