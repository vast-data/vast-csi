import secrets

from coolname import generate_slug


def random_nice_name(max_length=64):
    """Readable, DNS-label-safe random name such as ``garrulous-malamute-3fa9``, at most *max_length* chars."""
    suffix = secrets.token_hex(2)
    slug = generate_slug(2)[: max_length - len(suffix) - 1].strip("-")
    return f"{slug}-{suffix}" if slug else secrets.token_hex(max_length)[:max_length]
