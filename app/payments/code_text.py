"""How a gift or discount code is stored and looked up: stripped and lower case, so it can be typed as it was read out.
A member's referral code is a UUID, read by app.referral."""


def normalise(text: str | None) -> str | None:
    """`text` as a code, or None for what names none. Every lookup and every new code goes through it."""
    return text.strip().lower() if isinstance(text, str) and text.strip() else None
