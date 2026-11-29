"""`agt share`: keep agents and skills the same across Claude Code, Codex, Antigravity and Kiro.

The modules here only read and write the CLIs' own files. `frontmatter`,
`codex_toml` and `kiro_json` are the format adapters; `model` turns each
provider's agent file into the same core fields; `normalize`, `names`,
`toolmap` and `exclude` hold the rules every sync applies.
"""


def report_completed(write):
    """Send the app a receipt on the child's stderr, even if the final JSON never arrives."""
    import os
    import sys

    if os.environ.get("AGT_APP_SHARE_SYNC") == "1":
        try:
            print("agt-share-progress 1 0" if write.ok else "agt-share-progress 0 1", file=sys.stderr, flush=True)
        except OSError:
            pass  # the app quit; finish the user's sync
    return write
