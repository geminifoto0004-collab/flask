"""Stable ORDER B2 slot contract. Legacy routing is unchanged unless active-only is enabled."""
import os
import re

PRIMARY = "b2_primary"
SECONDARY = "b2_secondary"
LEGACY = (PRIMARY, SECONDARY)
_FIELDS = ("KEY_ID", "APPLICATION_KEY", "BUCKET_NAME", "ENDPOINT")


def valid_backend(name):
    return isinstance(name, str) and (name in LEGACY or bool(re.fullmatch(r"b2_(?:[3-9]|[1-9][0-9]{1,8})", name)))


def active_only():
    return str(os.getenv("ORDER_B2_ACTIVE_ONLY", "0")).strip().lower() in ("1", "true", "yes", "on")


def selected_backend():
    name = str(os.getenv("ORDER_B2_PREFERRED_BACKEND") or PRIMARY).strip().lower()
    if not valid_backend(name):
        raise ValueError("invalid B2 slot")
    if name not in LEGACY and not active_only():
        raise ValueError("additional B2 slots require active-only mode")
    return name


def operation_backends():
    return (selected_backend(),) if active_only() else LEGACY


def new_write_backend():
    return selected_backend() if active_only() else PRIMARY


def recorded_backend(name, *, failover=False):
    name = str(name or PRIMARY).strip().lower()
    if name not in operation_backends():
        raise ValueError("asset backend is not active or is invalid")
    if failover and not active_only():
        return SECONDARY if name == PRIMARY else PRIMARY
    return name


def config(name, *, required=False):
    name = str(name or PRIMARY).strip().lower()
    if not valid_backend(name):
        raise ValueError("invalid B2 slot")
    if name not in operation_backends():
        if required:
            raise ValueError("B2 slot is inactive")
        return dict(name=name, backend=name, configured=False, missing=["inactive"],
                    key_id="", application_key="", bucket_name="", endpoint="")
    prefixes = ("B2",) if name == PRIMARY else (("B2_SECONDARY", "B2_2") if name == SECONDARY else (name.upper(),))
    values = {field.lower(): next((str(os.getenv(prefix + "_" + field) or "").strip()
                                    for prefix in prefixes
                                    if str(os.getenv(prefix + "_" + field) or "").strip()), "")
              for field in _FIELDS}
    values["endpoint"] = values["endpoint"].rstrip("/")
    missing = [prefixes[0] + "_" + field for field in _FIELDS if not values[field.lower()]]
    if required and missing:
        raise RuntimeError("Missing B2 configuration: " + ", ".join(missing))
    return dict(name=name, backend=name, configured=not missing, missing=missing, **values)
