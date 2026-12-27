# Piped into the harness PieFed by interop/run.sh bluesky, after `from pyfedi import app` and an app context.
# STATE is 'on' or 'off'. On: Bluesky switched on, members may create accounts on the PDS, and piefed.test public for
# the run (it is private for the rest of the harness, and nothing from a private instance ever goes to a connected
# account). Off turns all three back. Either way it first forgets every connection and copy an earlier run made, and
# deletes the accounts PieFed made from the PDS, so each run starts clean.
from app import cache, db
from app.connections import bluesky_hosted, setting_name
from app.models import AtprotoCursor, Site, SocialConnection, SocialCrosspost, User, UserFollower
from app.utils import get_site_as_dict, set_setting

on = STATE == 'on'   # noqa: F821  (run.sh prepends it)
site = db.session.get(Site, 1)
site.private_instance = not on
SocialCrosspost.query.delete()
for hosted_row in bluesky_hosted.hosted_rows().all():
    bluesky_hosted.delete_account(hosted_row)
SocialConnection.query.delete()
atproto_users = db.session.query(User.id).filter(User.ap_domain == 'bsky.app')
UserFollower.query.filter(UserFollower.remote_user_id.in_(atproto_users)).delete(synchronize_session=False)
AtprotoCursor.query.delete()   # the run's Jetstream is a new one, whose numbers start again
db.session.commit()
cache.delete_memoized(get_site_as_dict)   # as the admin pages do: requests read the site through a 60 s cache
set_setting(setting_name('bluesky'), on)
set_setting(setting_name(bluesky_hosted.HOSTING), on)
print(f'piefed_state: bluesky {"on" if on else "off"}, private_instance={site.private_instance}')
