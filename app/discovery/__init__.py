"""Discovery of people, channels and podcasts on platforms other than Lemmy, and Castopod podcasts as communities.
Constants only, with no imports, so every module can import it without a cycle."""
KIND_COMMUNITY = 'community'
KIND_PERSON = 'person'
PLATFORMS = ('peertube', 'castopod', 'mastodon', 'pixelfed')

# Values of discovery_sync.follow_state
SYNC_NONE = 'none'   # no Follow sent yet, or the peer could not take one
SYNC_PENDING = 'pending'   # sent, unanswered
SYNC_ACCEPTED = 'accepted'
SYNC_REJECTED = 'rejected'
SYNC_FAILED = 'failed'   # the peer refused the delivery outright; retried after FOLLOW_RETRY_DAYS

# Instance.software values whose communities are video channels or podcasts (lower-case)
MEDIA_SOFTWARE = ('peertube', 'castopod')

MAX_PER_HOST = 50
ADDS_PER_HOST_PER_RUN = 10   # so that a high setting ramps up over days rather than bursting at one host
# Each add queues a backfill that fans out into one task a post, so an uncapped first run would flood the inbox queue.
ADDS_PER_RUN = 50
FOLLOW_RETRY_DAYS = 7
POLL_SPACING_SECONDS = 2
UNRESOLVED_RETRY_DAYS = 7
# After its rest an entry waits for its own night (id mod this), so those found dead together are not all fetched
# together.
UNRESOLVED_RETRY_SLOTS = 7
