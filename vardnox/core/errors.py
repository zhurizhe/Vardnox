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
    "browser_no_read": "The model answered without reading the bound page; inspect the model and MCP wiring.",
    "browser_record": "The reading credential did not match the task binding; inspect the reader and retry after checking logs.",
    "browser_runtime": "The browser runtime exited after the attempt started; inspect the MCP runtime before resubmitting.",
    "all_unavailable": "All configured model candidates are disabled, cooling down, missing credentials or not permitted.",
    "approval_denied": "The paid fallback request was denied; no paid endpoint was called.",
    "approval_expired": "The paid fallback approval expired; no paid endpoint was called.",
    "approval_config_changed": "The paid candidate configuration changed after approval; no paid endpoint was called.",
    "daily_budget": "The local daily call budget is exhausted; no further endpoint was called.",
    "browser_denied": "The browsing authorization was revoked or does not cover this task.",
    "browser_unavailable": "Page-level read failure; the task was cancelled without a model answer.",
    "browser_preflight": "Restricted browser preflight failed; fix the browser runtime, then submit the browsing request again.",
    "isolation_unavailable": "Isolation launcher or workspace is unavailable; restore the configured isolation facility and retry.",
    "unknown": "Inspect the harness and workspace before resubmitting.",
}


class TaskFailure(RuntimeError):
    def __init__(self, code: str, message: str, *, retry_after: int | None = None):
        self.code = code
        self.message = message
        self.retry_after = retry_after
        super().__init__(f"[{code}] {message} {HINTS[code]}")


class PageUnavailable(RuntimeError):
    """A page-level read failure: cancelled, charged if already reserved, not a model failure."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)
