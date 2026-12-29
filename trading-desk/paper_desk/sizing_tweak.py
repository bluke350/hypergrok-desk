"""Shared position-size parameters for normal/aggressive profiles."""
# Normal is intentionally the *smaller, higher-confidence* profile used to
# collect paper evidence toward a tiny live rehearsal. Aggressive remains
# available for manual opt-in but is not the default.
SIZING_PROFILES = {
    "normal": {"risk": 0.01, "depth": 0.18, "deploy_frac": 0.50},
    "aggressive": {"risk": 0.03, "depth": 0.40, "deploy_frac": 0.90},
}
