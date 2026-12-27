"""Moving an old post, with its replies, out of the database and into a file."""
import gzip
import os

import meteorjson as orjson
from flask import current_app
from sqlalchemy import desc, text

from app.constants import VISIBILITY_PUBLIC, VISIBILITY_UNLISTED
from app.models import ArchivedPostReply, File, Post, PostReply
from app.media_paths import s3_key_from_url
from app.post.util import post_replies
from app.utils import ensure_directory_exists, get_task_session, gibberish, patch_db_session, store_files_in_s3
from app.visibility import is_open


def archive_post(post_id: int, s3_connection):
    session = get_task_session()
    try:
        with patch_db_session(session):
            if current_app.debug:
                filename = f'post_{post_id}{gibberish(5)}.json'
            else:
                filename = f'post_{post_id}.json'
            post = session.get(Post, post_id)

            if post is None:
                return

            # D1335. Archiving moves the post's body and every reply INTO the
            # archive and removes them from the database, so a second run starts
            # from a post that has nothing left: it writes `body: null` and
            # `replies: []` over the archive the first run made, at the same
            # path, and the text is then gone from both places. Measured:
            #
            #   PROBE pi after one archive:    body='wwwwwwwwwwww' replies=1
            #   PROBE pj after a second archive: path_same=True body=None replies=0
            #
            # `archive_old_posts` selects `WHERE p.archived IS NULL`, so nothing
            # reaches here twice today. That is the caller's care, not this
            # function's, and the cost of being wrong about it is unrecoverable.
            if post.archived:
                return

            # A post that is not public stays in the database: its text is for its followers, and an archive is a file
            # anyone can read who guesses its name, post_<id>.json.gz
            if not is_open(post):
                return

            # Spec §3.4: an archive is a public file (under S3_PUBLIC_URL or app/static/media/archived), so a
            # local-only post, or a thread holding a local-only reply, stays in the database instead
            if post.local_only or session.query(PostReply.id).filter(PostReply.post_id == post.id,
                                                                     PostReply.local_only.is_(True)).first():
                return

            # Delete thumbnail and medium sized versions if post has an image
            if post.image_id is not None:

                image_file = session.get(File, post.image_id)
                if image_file:

                    # Delete thumbnail
                    if image_file.thumbnail_path:
                        if image_file.thumbnail_path.startswith('app/'):
                            # Local file deletion
                            try:
                                os.unlink(image_file.thumbnail_path)
                            except (OSError, FileNotFoundError):
                                pass
                        elif store_files_in_s3() and s3_key_from_url(image_file.thumbnail_path):
                            # S3 file deletion. `s3_key_from_url` is the one
                            # reading of what an S3 URL of ours is and which key
                            # it names; this used to be
                            # `.split(S3_PUBLIC_URL)[-1].lstrip('/')` behind a
                            # prefix test with no boundary (D1343).
                            try:
                                s3_connection.delete_object(
                                    Bucket=current_app.config['S3_BUCKET'],
                                    Key=s3_key_from_url(image_file.thumbnail_path))
                            except Exception:  # noqa: S110 - a file left in the bucket does not stop the archiving
                                pass
                        image_file.thumbnail_path = None

                    # Delete medium sized version (file_path)
                    if image_file.file_path:
                        if image_file.file_path.startswith('app/'):
                            # Local file deletion
                            try:
                                os.unlink(image_file.file_path)
                            except (OSError, FileNotFoundError):
                                pass
                        elif store_files_in_s3() and s3_key_from_url(image_file.file_path):
                            # S3 file deletion. `s3_key_from_url` is the one
                            # reading of what an S3 URL of ours is and which key
                            # it names; this used to be
                            # `.split(S3_PUBLIC_URL)[-1].lstrip('/')` behind a
                            # prefix test with no boundary (D1343).
                            try:
                                s3_connection.delete_object(
                                    Bucket=current_app.config['S3_BUCKET'],
                                    Key=s3_key_from_url(image_file.file_path))
                            except Exception:  # noqa: S110 - a file left in the bucket does not stop the archiving
                                pass
                        image_file.file_path = None

                session.commit()

            if post.reply_count == 0 and (post.body is None or len(post.body) < 200):  # don't save to json when the url of the json will be longer than the savings from removing the body
                return

            save_this = {}

            save_this['id'] = post.id
            save_this['version'] = 1
            save_this['body'] = post.body
            save_this['body_html'] = post.body_html
            save_this['replies'] = []
            post.body = None
            post.body_html = None
            if post.reply_count:
                # Get replies sorted by 'hot' with scores preserved - keep hierarchical structure
                hot_replies = post_replies(post, 'hot', None, db_only=True)  # No viewer to get all replies

                # Serialization of hierarchical tree
                def serialize_tree(reply_tree):
                    result = []
                    for reply_dict in reply_tree:
                        comment = reply_dict['comment']
                        if comment.visibility not in (VISIBILITY_PUBLIC, VISIBILITY_UNLISTED):
                            # D18: an archive keeps the position of a non-public reply, never its content
                            result.append({
                                'id': int(comment.id),
                                'parent_id': int(comment.parent_id) if comment.parent_id else None,
                                'depth': int(comment.depth) if comment.depth else 0,
                                'post_id': int(comment.post_id),
                                'visibility': comment.visibility,
                                'path': list(comment.path) if comment.path else [],
                                'replies': serialize_tree(reply_dict['replies'])
                            })
                            continue
                        serialized = {
                            'id': int(comment.id) if comment.id else None,
                            'visibility': comment.visibility,
                            'local_only': bool(comment.local_only),
                            'body': str(comment.body) if comment.body else '',
                            'body_html': str(comment.body_html) if comment.body_html else '',
                            'posted_at': comment.posted_at.isoformat() if comment.posted_at else None,
                            'edited_at': comment.edited_at.isoformat() if comment.edited_at else None,
                            'score': int(comment.score) if comment.score else 0,
                            'ranking': float(comment.ranking) if comment.ranking else 0.0,
                            'parent_id': int(comment.parent_id) if comment.parent_id else None,
                            'distinguished': bool(comment.distinguished),
                            'deleted': bool(comment.deleted),
                            'deleted_by': int(comment.deleted_by) if comment.deleted_by else None,
                            'user_id': int(comment.user_id) if comment.user_id else None,
                            'depth': int(comment.depth) if comment.depth else 0,
                            'language_id': int(comment.language_id) if comment.language_id else None,
                            'replies_enabled': bool(comment.replies_enabled),
                            'community_id': int(comment.community_id) if comment.community_id else None,
                            'up_votes': int(comment.up_votes) if comment.up_votes else 0,
                            'down_votes': int(comment.down_votes) if comment.down_votes else 0,
                            'child_count': int(comment.child_count) if comment.child_count else 0,
                            'path': list(comment.path) if comment.path else [],
                            'answer': bool(comment.answer),
                            'author_name': str(comment.author.display_name()) if comment.author and comment.author.display_name() else 'Unknown',
                            'author_id': int(comment.author.id) if comment.author and comment.author.id else None,
                            'author_indexable': bool(comment.author.indexable) if comment.author else True,
                            'author_deleted': bool(comment.author.deleted) if comment.author else False,
                            'author_user_name': comment.author.user_name if comment.author else False,
                            # the domain a local author's name is on (C1): read back, the author links by it
                            'author_site_domain_id': comment.author.site_domain_id if comment.author else None,
                            'author_ap_id': comment.author.ap_id if comment.author else False,
                            'author_ap_profile_id': comment.author.ap_profile_id if comment.author else False,
                            'author_reputation': comment.author.reputation if comment.author else 0,
                            'author_created': comment.author.created.isoformat() if comment.author else None,
                            'author_ap_domain': comment.author.ap_domain if comment.author else '',
                            'author_bot': comment.author.bot if comment.author else False,
                            'author_banned': comment.author.banned if comment.author else False,
                            'replies': serialize_tree(reply_dict['replies'])
                        }
                        result.append(serialized)
                    return result

                save_this['replies'] = serialize_tree(hot_replies)

            if store_files_in_s3():
                # upload orjson(save_this) to a file in S3 named f'archived/{filename}'
                # save url to  new file into s3_url variable
                s3_key = f'archived/{filename}.gz'
                json_data = orjson.dumps(save_this)
                compressed_data = gzip.compress(json_data)

                s3_connection.put_object(
                    Bucket=current_app.config['S3_BUCKET'],
                    Key=s3_key,
                    Body=compressed_data,
                    ContentType='application/gzip',
                    ContentEncoding='gzip'
                )

                s3_url = f"https://{current_app.config['S3_PUBLIC_URL']}/{s3_key}"

                post.archived = s3_url
            else:
                ensure_directory_exists('app/static/media/archived')
                file_path = f'app/static/media/archived/{filename}'
                with gzip.open(file_path + '.gz', 'wb') as f:
                    f.write(orjson.dumps(save_this))
                post.archived = file_path + '.gz'

            session.commit()

            # Delete all post_replies associated with the post
            # First, get all reply IDs that have bookmarks by users other than the reply author
            bookmarked_reply_ids = set(
                session.execute(text('''
                    SELECT DISTINCT prb.post_reply_id
                    FROM post_reply_bookmark prb
                    JOIN post_reply pr ON prb.post_reply_id = pr.id
                    WHERE pr.post_id = :post_id
                '''), {'post_id': post.id}).scalars()
            )

            for reply in session.query(PostReply).filter(PostReply.post_id == post.id).order_by(desc(PostReply.created_at)):
                session.add(ArchivedPostReply(user_id=reply.user_id, post_id=post.id, post_reply_id=reply.id,
                                              created_at=reply.created_at))
                if reply.id not in bookmarked_reply_ids:
                    reply.delete_dependencies()
                    session.delete(reply)
                session.commit()

    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
