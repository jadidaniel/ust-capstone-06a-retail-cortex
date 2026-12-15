"""Exceptions shared by the policy layer. Kept in their own module so reloading
refund_policy (as the eval-gate test does) never creates a second, uncatchable class."""


class RefundLimitError(Exception):
    """Raised when a stateful abuse limit (duplicate / cumulative / velocity) trips."""
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason
