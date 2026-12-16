# Holdout Checks for Halden Trail (halden-trail-766ba5)

Isolated examiner checks repository (physically separate from the product repository).
Directory permissions are restricted to `0o700` for the harness user; in the sandbox container, builder verification and candidate holdout processes run as dedicated unprivileged `dh-candidate` (UID 65501).
