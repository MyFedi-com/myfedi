"""How a gift, discount or referral code is stored and looked up: stripped and lower case, so it can be typed as it was
read out."""


def normalise(text: str | None) -> str | None:
    """`text` as a code, or None for what names none. Every lookup and every new code goes through it."""
    return text.strip().lower() if isinstance(text, str) and text.strip() else None
