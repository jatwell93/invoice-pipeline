"""Offline-only fallback boundary for the extract step."""


class Fallback:
    def __init__(self, enabled: bool = False, configured: bool = False):
        self.enabled = enabled
        self.configured = configured

    def extract(self, text: str):
        if not self.enabled:
            return None, "disabled"
        if not self.configured:
            return None, "fallback_unconfigured"
        # A provider is intentionally not implemented in Step 1.  In
        # particular, this branch never makes a network call.
        return None, "fallback_provider_unavailable"
