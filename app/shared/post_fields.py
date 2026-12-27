"""Reading a post's tags, flair and poll end from what a form or an API request gives."""
from datetime import timedelta
from typing import List

from app.activitypub.objects import find_hashtag_or_create
from app.activitypub.util import find_flair
from app.models import CommunityFlair, Tag, utcnow


def end_poll_date(end_choice):
    """When a poll closes, from the choice made on the form ('30m' to '7d'); ValueError for any other."""
    delta_mapping = {
        '30m': timedelta(minutes=30),
        '1h': timedelta(hours=1),
        '6h': timedelta(hours=6),
        '12h': timedelta(hours=12),
        '1d': timedelta(days=1),
        '3d': timedelta(days=3),
        '7d': timedelta(days=7)
    }

    if end_choice in delta_mapping:
        return utcnow() + delta_mapping[end_choice]
    else:
        raise ValueError("Invalid choice")


def tags_from_string_old(tags: str) -> List[Tag]:
    """The hashtags of a comma-separated field, made when new, each once whatever its case and with or without its '#'.
    """
    return_value = []
    if tags is None:
        return []
    tags = tags.strip()
    if tags == '':
        return []
    if tags[-1:] == ',':
        tags = tags[:-1]
    tag_list = tags.split(',')
    tag_list = [tag.strip() for tag in tag_list]
    seen = set()
    for tag in tag_list:
        if tag == '':
            continue
        if tag[0] == '#':
            tag = tag[1:]
        # By name: `find_hashtag_or_create` queries without flushing and `Tag.name` is not unique, so a repeat would be
        # stored twice.
        if tag.lower() in seen:
            continue
        seen.add(tag.lower())
        tag_to_append = find_hashtag_or_create(tag)
        if tag_to_append and tag_to_append not in return_value:
            return_value.append(tag_to_append)
    return return_value


def flair_from_form(tag_ids) -> List[CommunityFlair]:
    """The flair rows a form's ids name; none for no choice."""
    if tag_ids is None:
        return []
    return CommunityFlair.query.filter(CommunityFlair.id.in_(tag_ids)).all()


def flairs_from_string(flairs: str, community_id: int) -> List[Tag]:
    """The community's flair named in a comma-separated field. Names the community does not have are left out."""
    return_value = []
    if flairs is None:
        return []
    flairs = flairs.strip()
    if flairs == '':
        return []
    if flairs[-1:] == ',':
        flairs = flairs[:-1]
    flair_list = flairs.split(',')
    flair_list = [tag.strip() for tag in flair_list]
    for f in flair_list:
        flair_to_append = find_flair(f, community_id)
        if flair_to_append and flair_to_append not in return_value:
            return_value.append(flair_to_append)
    return return_value
