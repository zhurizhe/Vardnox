"""Stable task diagnostics. Messages must never include native CLI output."""

HINTS = {
    "context": "Check that the constitution is nonempty and all context files are readable UTF-8.",
    "auth": "Check the harness login and credentials.",
    "quota": "Check the configured account's usage limit and billing status.",
    "rate_limit": "Check the provider's rate limits before submitting another task.",
    "network": "Check connectivity, proxy settings and the configured provider endpoint.",
    "timeout": "Check for partial work before adjusting timeout_seconds.",
    "process_exit": "Run vardnox check and review the native CLI configuration.",
    "no_reply": "Check support for final-message output and the temporary directory.",
    "invalid_reply": "Check that the harness writes its final message as UTF-8.",
    "local_io": "Check the executable, workspace and temporary directory permissions.",
    "interrupted": "Check for partial work before resubmitting.",
    "browser_busy": "Wait for active browser sessions to finish, then resubmit the task.",
    "unknown": "Inspect the harness and workspace before resubmitting.",
}


class TaskFailure(RuntimeError):
    def __init__(self, code: str, message: str):
        self.code = code
        self.message = message
        super().__init__(f"[{code}] {message} {HINTS[code]}")
