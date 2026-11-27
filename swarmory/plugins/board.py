"""Board plugin: typed posts on the shared or group-scoped message board."""


def board(max_bytes: int = 4096):
    """Post messages with an optional tag (`swarmory board post --text ... [--tag ...] [--to ...] [--on N]`)."""
    return {
        "acts": {
            "post": {
                "text": ("str", max_bytes),
                "tag": ("opt", ("str", 32)),
            }
        }
    }
