"""Root test configuration.

``APP_ENV`` defaults to ``production`` in code (ADR 0003), where placeholder secrets make every
entry point refuse to start (ADR 0004). ``app.main`` builds the app at import time, so the test
environment must be set before any test module imports it. Assigned outright (not
``setdefault``) so an exported ``APP_ENV=production`` in the shell can't break collection.
Programmatic Alembic runs in the integration harness rely on this too.
"""

import os

os.environ["APP_ENV"] = "test"
