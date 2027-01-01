"""Dot: the channel carries the user's words; the configured Harness chooses tools."""


def enabled(config: dict) -> bool:
    spec = config.get("dot", {})
    if not isinstance(spec, dict) or type(spec.get("enabled", False)) is not bool:
        raise ValueError("Invalid [dot] configuration")
    return spec.get("enabled", False)
