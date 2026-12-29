"""Model gateways use the same reviewed destination as the web and service layers."""
from wta.recipient import CHANGED, check_recipient, reviewed_recipient

__all__ = ["CHANGED", "check_recipient", "reviewed_recipient"]
