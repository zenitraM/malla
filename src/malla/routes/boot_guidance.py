"""The coded answer for a capture-less boot (uninitialized database).

Both the dashboard route (which renders a data-free shell and must still say
"not initialized" up front) and the app-wide ``OperationalError`` handler use
this, so the page and the JSON envelope cannot drift.
"""

from flask import jsonify, render_template_string, request

#: Shown (plainly styled, no DB access) while the database is still
#: uninitialized; the capture daemon or the migration CLI bootstraps it.
UNINITIALIZED_DB_PAGE = """<!doctype html>
<html lang="en">
<head><meta charset="utf-8"><title>Database not initialized</title>
<style>
body { font-family: system-ui, sans-serif; max-width: 42rem; margin: 4rem auto; padding: 0 1rem; color: #1f2430; }
h1 { font-size: 1.25rem; } code, pre { background: #f2f4f8; border-radius: 4px; }
code { padding: 0.1rem 0.35rem; } pre { padding: 0.75rem 1rem; overflow-x: auto; }
</style></head>
<body>
<h1>Database not initialized</h1>
<p>{{ message }}</p>
<pre>malla-capture
{{ cli_command }}</pre>
</body>
</html>"""

BOOTSTRAP_CLI_COMMAND = "python -m malla.migrations.cli"

#: What every caller that answers an uninitialized database says, so the
#: dashboard route's up-front 503 (it renders before any query could fail)
#: and the error handler below cannot drift.
NOT_INITIALIZED_MESSAGE = (
    "Database not initialized. Run the capture daemon once "
    "(malla-capture) to bootstrap it, then retry."
)


def uninitialized_db_response(message: str | None = None):
    """The coded 503: JSON for API paths, guidance page for everything else."""
    text = message or NOT_INITIALIZED_MESSAGE
    if request.path.startswith("/api/"):
        return (
            jsonify({"error": {"code": "database_not_initialized", "message": text}}),
            503,
        )
    return (
        render_template_string(
            UNINITIALIZED_DB_PAGE,
            message=text,
            cli_command=BOOTSTRAP_CLI_COMMAND,
        ),
        503,
    )
