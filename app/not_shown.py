"""The page that answers a link to a post or community this domain's NSFW or NSFL switch keeps off it
(app.local_only.switched_off)."""
from flask_babel import _

from app.usage_stats import mark_error_page
from app.utils import render_template


def not_shown_here():
    """A 404 that says why. Only for a row its reader could otherwise open, so it tells of nothing private."""
    mark_error_page()
    return render_template('generic_message.html', title=_('Not shown here'),
                           message=_('This site does not show NSFW content.')), 404
