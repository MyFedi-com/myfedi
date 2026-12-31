"""ATProto names, handles and DIDs. It imports nothing from the app, so any module may use it (app.local_names does)."""
import re

# Use with fullmatch, as DID
HANDLE = re.compile(r'([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]([a-z0-9-]{0,61}[a-z0-9])?')
DID = re.compile(r'did:(plc:[a-z2-7]{24}|web:[a-z0-9.:-]{1,253})')
RKEY = re.compile(r'[A-Za-z0-9._:~-]{1,64}')   # the protocol allows 512; Bluesky's own are 13, and our columns take 64
DOMAIN = 'bsky.app'   # every ATProto actor's Instance, and where its profile and posts are seen


def looks_atproto(name) -> str | None:
    """`name` as an ATProto handle or DID (`@alice.bsky.social`, `did:plc:...`), or None when it is neither, such as
    an ActivityPub `user@server` or a local name."""
    text = (name or '').strip().lstrip('@').lower() if isinstance(name, str) else ''
    if '@' in text or '/' in text:
        return None
    if DID.fullmatch(text) or HANDLE.fullmatch(text):
        return text
    return None
