"""Builders of what a post is sent as: the microblog Note, the PeerTube Video and a podcast episode's audio, each used
by both the push (send_post) and the fetch (post_to_page) so that the two agree, and the Loops Note, only pushed.
"""
from app.activitypub.serializers.microblog import (gallery_documents, link_mentions, microblog_note, note_addressing,
                                                   note_attachments, note_content, uses_microblog_note)
from app.activitypub.serializers.peertube import peertube_video, uses_peertube_video
from app.activitypub.serializers.loops import loops_video, uses_loops_video
from app.activitypub.serializers.podcast import episode_attachment, uses_podcast_episode

__all__ = ['gallery_documents', 'link_mentions', 'microblog_note', 'note_addressing', 'note_attachments', 'note_content', 'uses_microblog_note',
           'peertube_video', 'uses_peertube_video', 'loops_video', 'uses_loops_video', 'episode_attachment', 'uses_podcast_episode']
