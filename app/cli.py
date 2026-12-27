# if commands in this file are not working (e.g. 'flask translate') make sure you set the FLASK_APP environment variable.
# e.g. export FLASK_APP=pyfedi.py
import hashlib
import math
import sys
from collections import Counter, defaultdict
from statistics import median
# This file is part of PieFed, which is licensed under the GNU Affero General Public License (AGPL) version 3.0.
# You should have received a copy of the GPL along with this program. If not, see <http://www.gnu.org/licenses/>.

import imaplib
import poplib
import logging
import os
import re
import uuid
from datetime import datetime, timedelta
from random import randint, uniform
from time import perf_counter, sleep
from zoneinfo import ZoneInfo
import fastfeedparser

import click
import flask
import redis
from flask import json, current_app, g
from flask_babel import _, force_locale
from furl import furl
from sqlalchemy import or_, desc, text, create_engine
from pwinput import pwinput

from app import delivery_health, outage_resend, plugins
from app.extensions import db
from app.activitypub.signature import RsaKeys, send_post_request, default_context
from app.activitypub.objects import extract_domain_and_actor, host_of
from app.shared.post_notices import notify_about_post
from app.auth.util import random_token
from app.community.util import is_bad_name
from app.constants import NOTIF_COMMUNITY, NOTIF_POST, NOTIF_REPLY, POST_STATUS_SCHEDULED, POST_STATUS_PUBLISHED, \
    POST_TYPE_LINK, POST_TYPE_POLL, POST_TYPE_IMAGE, NOTIF_REMINDER, POST_TYPE_VIDEO, POST_TYPE_ARTICLE, SRC_API, \
    ANNOUNCE_MAX_OBJECTS
from app.email import brand_name, from_header, mail_name, send_email
from app.messaging.messages import dispatch_due as dispatch_due_messages
from app.messaging.render import overridden
from app.messaging.values import digest_values
from app.federation_urls import activity_id
from app.error_counts import KEEP_DAYS
from app.onion_media import DEFAULT_CACHE_BYTES, evict
from app.video_copy import evict as evict_copies
from app.payments.btc_price import fix_today
from app.payments.credentials import generate_key
from app.payments.registration import remove_unpaid_registrations
from app.admin.routes import delete_due_communities, delete_due_communities_task
from app.payments.retention import end_expired_subscriptions, pseudonymise_settled
from app.shared.tasks.people import recheck_profile_links
from app.cms import DONATE_BODY, DONATE_BODY_HTML, DONATE_TITLE, DONATE_URL
from app.roles import remove_expired_grants, seed_default_roles
from app.models import CmsPage, CronJobLog, Settings, BannedInstances, Role, User, Domain, ActivityPubLog, utcnow, \
    Site, Instance, File, Notification, Post, CommunityMember, NotificationSubscription, PostReply, Language, \
    Community, SendQueue, _store_files_in_s3, PostVote, Poll, ActivityBatch, Reminder, RssFeed, RssFeedItem, Feed, \
    SiteDomain
from app.tables.delivery import ErrorCount
from app.media_paths import media_of
from app.shared.tasks import task_selector
from app.visibility import listable_clause, post_title_for
from app.media_cap import evict_old_post_media, remove_post_orphans, remove_user_orphans
from app.shared.tasks.maintenance import add_remote_communities, remove_old_bot_content, pwn_bots
from app.shared.post import feature_published_post, make_post
from app.connections.bluesky import new_key_jwk
from app.connections.bluesky_hosted import daily as bluesky_slots, daily_task as bluesky_slots_task
from app.connections.upkeep import daily as check_connections, daily_task as check_connections_task
from app.connections.dispatch import post_published, sweep as sweep_crossposts
from app.shared.tasks.media import requeue_stuck_media
from app.shared import video_uploads
from app.relays.expiry import expire_relayed_posts
from app.utils import retrieve_block_list, blocked_domains, retrieve_peertube_block_list, shorten_string, get_request, \
    blocked_communities, gibberish, recently_upvoted_post_replies, recently_upvoted_posts, jaccard_similarity, \
    get_redis_connection, instance_online, instance_gone_forever, find_next_occurrence, guess_mime_type, \
    ensure_directory_exists, render_from_tpl, get_task_session, patch_db_session, get_setting, get_recipient_language, \
    log_cron_task_to_db, allowlist_html, markdown_to_html, html_to_text, site_language_id, sql_file, can_create_post
from app.user_names import user_name_is_taken
from app.url_checks import canonical_host
from app.capped_fetch import DOMAIN_LIST_MAX_BYTES, DOMAIN_LIST_MAX_SECONDS, LEMMYVERSE_MAX_BYTES, \
    LEMMYVERSE_MAX_SECONDS, MEDIA_MAX_BYTES, MEDIA_MAX_SECONDS
import boto3
import email
from app.shared.tasks.maintenance import (
    cleanup_old_notifications, cleanup_send_queue, process_expired_bans, remove_old_community_content,
    update_hashtag_counts, delete_old_soft_deleted_content, update_community_stats, cleanup_old_voting_data,
    unban_expired_users, sync_defederation_subscriptions, check_instance_health, monitor_healthy_instances,
    recalculate_user_attitudes, calculate_community_activity_stats, cleanup_old_activitypub_logs,
    archive_old_posts, archive_old_users, cleanup_old_read_posts, refresh_instance_chooser, clean_up_tmp,
    clear_old_ip_addresses
)
from app.utils import move_file_to_s3
from app.hidden_routes import hidden_notifications
from app.local_names import local_named
from app.local_only import restamp_notifications, without_local_only
from app.storefront import clear_domain_cache, primary_domain, domain_base_url, home_storefront, hosted_instance_ids, \
    instance_id_of, is_hosted_uri, is_local_server_name, normalise_host
from app.atproto.identity import sweep as atproto_identity_sweep
from app.atproto.jetstream import register_commands as register_atproto_commands
from app.atproto.notify import poll_due as atproto_poll_due
from app.discovery.cli import register_discovery_commands
from app.shared.tasks.media import register_video_thumbnail_commands
from app.relays.cli import register_relay_commands
from app.cms_cli import register_cms_commands
from app.theme_cli import register_theme_commands
from app.tokens.cli import register_token_commands
import app.extensions as app_pkg

logger = logging.getLogger(__name__)


def maintenance_step_name(step) -> str:
    """The name daily-maintenance reports for a failed step: the task's name, also for a task's bound `.delay`."""
    owner = getattr(step, '__self__', None)
    if owner is not None and getattr(step, '__name__', None) == 'delay':
        step = owner
    return str(getattr(step, 'name', None) or getattr(step, '__name__', None) or step)


def rebuild_schema(connection) -> None:
    """What `flask init-db` does to the schema, on `connection`: every table dropped and created again from the
    models. Nothing a migration leaves in the database may depend on a table, or the drop is refused (follow-up F6,
    re-review 4 I-A, tests/test_notification_stamp.py)."""
    db.metadata.drop_all(connection)
    # Drop PostgreSQL functions that are created by migrations but not dropped by drop_all()
    # These functions persist even after tables are dropped and cause errors on db.create_all(), later.
    connection.execute(text("DROP FUNCTION IF EXISTS post_search_vector_update() CASCADE"))
    db.configure_mappers()
    db.metadata.create_all(connection)


def register(app):
    register_relay_commands(app)   # fork: flask relays
    register_cms_commands(app)   # fork: flask cms export / import
    register_theme_commands(app)   # fork: flask themes import
    register_token_commands(app)   # fork: flask tokens (modern UI P0)
    register_discovery_commands(app)   # fork (interop D24): flask refresh_discovery
    register_atproto_commands(app)   # fork (ATProto spec 2026-11-23): flask atproto-jetstream
    register_video_thumbnail_commands(app)   # fork (spec 2026-12-12): flask video-thumbnails

    @app.cli.group()
    def translate():
        """Translation and localization commands."""
        pass

    @translate.command()
    @click.argument('lang')
    def init(lang):
        """Initialize a new language."""
        if os.system('pybabel extract -F babel.cfg -k _l -o messages.pot .'):
            raise RuntimeError('extract command failed')
        if os.system(
                'pybabel init -i messages.pot -d app/translations -l ' + lang):
            raise RuntimeError('init command failed')
        os.remove('messages.pot')

    @translate.command()
    def update():
        """Update all languages."""
        if os.system('pybabel extract -F babel.cfg -k _l -o messages.pot .'):
            raise RuntimeError('extract command failed')
        if os.system('pybabel update -i messages.pot -d app/translations'):
            raise RuntimeError('update command failed')
        os.remove('messages.pot')

    @translate.command()
    def compile():
        """Compile all languages."""
        if os.system('pybabel compile -d app/translations'):
            raise RuntimeError('compile command failed')

    @app.cli.command("keys")
    def keys():
        private_key, public_key = RsaKeys.generate_keypair()
        print(private_key)
        print(public_key)

    @app.cli.command("admin-keys")
    def admin_keys():
        private_key, public_key = RsaKeys.generate_keypair()
        u: User = db.session.get(User, 1)
        u.private_key = private_key
        u.public_key = public_key
        db.session.commit()
        print('Admin keys have been reset')

    @app.cli.command("generate-payment-key")
    def generate_payment_key():
        """Print a new PAYMENT_SECRETS_KEY. It is stored nowhere: put it in the environment, and back it up."""
        print(generate_key())

    @app.cli.command("connections-bluesky-key")
    def connections_bluesky_key():
        """Print a new BLUESKY_OAUTH_KEY (an ES256 private JWK). Put it in the environment; a new one signs Bluesky
        out of nothing, since connections keep their own keys, but PieFed's old client assertions stop verifying."""
        print(new_key_jwk())

    @app.cli.command("init-db")
    @click.option("--interactive", default='yes', help="Create admin user during setup.")
    @click.option("--local-address", "local_address", is_flag=True,
                  help="Allow a SERVER_NAME that is localhost or an IP address, for a test instance that never "
                       "federates.")
    def init_db(interactive, local_address):
        with app.app_context():
            # SERVER_NAME is baked into the ActivityPub URLs of every account made here. An instance set up on a test
            # address and renamed later keeps the old one, and every peer refuses what those accounts send
            server_name = app.config['SERVER_NAME']
            if is_local_server_name(server_name) and not local_address:
                print(f"Error: SERVER_NAME '{server_name}' is a local address (localhost or an IP address).")
                print("Accounts made now keep it in their ActivityPub URLs, and other servers refuse what they send.")
                print("Set SERVER_NAME to the instance's domain name first, or, for a test instance that will never "
                      "federate, run 'flask init-db --local-address'.")
                return

            # Check if alembic_version table exists
            inspector = db.inspect(db.engine)
            if 'alembic_version' not in inspector.get_table_names():
                print("Error: alembic_version table not found. Please run 'flask db upgrade' first.")
                return

            # check database encoding - must be UTF8 for proper Unicode support
            try:
                result = db.session.execute(text("SHOW SERVER_ENCODING")).fetchone()
                encoding = result[0] if result else None

                if encoding and encoding.upper() not in ('UTF8', 'UTF-8'):
                    print(f"Error: Database encoding is '{encoding}' but must be UTF8 for proper Unicode support.")
                    print("\nThis will cause errors when storing Unicode characters (emojis, special symbols, etc.).")
                    print("\nTo fix this, create a new database with UTF8 encoding:")
                    print("  1. createdb -E UTF8 -T template0 pyfedi_new")
                    print("  2. Update your DATABASE_URL in .env to use pyfedi_new")
                    print("  3. Run 'flask db upgrade' on the new database")
                    print("  4. Run 'flask init-db' again")
                    return
            except Exception as e:
                # if the check fails just warn and continue
                print(f"Warning: Could not check database encoding: {e}")
                print("If using PostgreSQL, please ensure your database uses UTF8 encoding.")

            with db.engine.begin() as connection:
                rebuild_schema(connection)
            private_key, public_key = RsaKeys.generate_keypair()
            db.session.add(
                Site(name="PieFed", description='Explore Anything, Discuss Everything.', public_key=public_key,
                     private_key=private_key, language_id=2))
            db.session.add(Instance(domain=app.config['SERVER_NAME'],
                                    software='piefed'))  # Instance 1 is always the local instance
            # The primary domain row the site_domain migration (f1c3a9d7b2e4) seeds: rebuild_schema dropped it, and
            # every local row is stamped with its id. Its before_insert hook gives it Instance 1, added above. Built
            # from the config as the synthesised default is, never from domain_rows' cache of the schema just
            # dropped; the cache is cleared after the flush so the admin below gets the row's id.
            protocol = app.config['HTTP_PROTOCOL']
            db.session.add(SiteDomain(domain=normalise_host(app.config['SERVER_NAME']),
                                      scheme='https' if protocol in ('https', 'mixed') else protocol,
                                      federates=True, is_primary=True))
            db.session.flush()
            clear_domain_cache()
            db.session.add(CmsPage(url=DONATE_URL, title=DONATE_TITLE, body=DONATE_BODY, body_html=DONATE_BODY_HTML,
                                   last_edited_by='PieFed', in_header=True, in_footer=True, show_sidebar=True))
            db.session.add(Settings(name='allow_nsfw', value=json.dumps(False)))
            db.session.add(Settings(name='allow_nsfl', value=json.dumps(False)))
            db.session.add(Settings(name='allow_dislike', value=json.dumps(True)))
            db.session.add(Settings(name='allow_local_image_posts', value=json.dumps(True)))
            db.session.add(Settings(name='allow_remote_image_posts', value=json.dumps(True)))
            db.session.add(Settings(name='federation', value=json.dumps(True)))
            banned_instances = ['anonib.al', 'lemmygrad.ml', 'gab.com', 'rqd2.net', 'exploding-heads.com',
                                'hexbear.net', 'hilariouschaos.com',
                                'threads.com', 'noauthority.social', 'pieville.net', 'links.hackliberty.org',
                                'poa.st', 'freespeechextremist.com', 'bae.st', 'nicecrew.digital',
                                'detroitriotcity.com', 'gregtech.eu',
                                'pawoo.net', 'shitposter.club', 'spinster.xyz', 'catgirl.life', 'gameliberty.club',
                                'yggdrasil.social', 'beefyboys.win', 'brighteon.social', 'cum.salon', 'wizard.casa',
                                'maga.place', 'lemmychan.org']
            # Each host once per table, across this list and the two below: /domains/banned unbans by row id, so a
            # twin row would stay banned. 51 of Peertube Isolation's 52 hosts are also on No-QAnon.
            banned_domain_names = set()
            banned_instance_names = set(banned_instances)
            for bi in banned_instances:
                db.session.add(BannedInstances(domain=bi))
                print("Added banned instance", bi)
            print("Manage banned instances at /admin/federation.")

            # Load initial domain block list
            block_list = retrieve_block_list()
            if block_list:
                for domain in block_list.split('\n'):
                    if not domain.strip():   # the list ends in a newline: not a Domain named ''
                        continue
                    name = canonical_host(domain.strip())
                    if name not in banned_domain_names:
                        banned_domain_names.add(name)
                        db.session.add(Domain(name=name, banned=True))
                print("Added 'No-QAnon' blocklist, see https://github.com/rimu/no-qanon.")
                print("This can be reversed at /domains/banned using the 'unban all' button.")

            # Load peertube domain block list
            block_list = retrieve_peertube_block_list()
            if block_list:
                for domain in block_list.split('\n'):
                    if not domain.strip():   # a blank value: neither a Domain nor a BannedInstances named ''
                        continue
                    # canonical_host: the spelling instance_banned and the Domain lookups compare (an IPv6 literal)
                    name = canonical_host(domain.strip())
                    if name not in banned_domain_names:
                        banned_domain_names.add(name)
                        db.session.add(Domain(name=name, banned=True))
                    if name not in banned_instance_names:
                        banned_instance_names.add(name)
                        db.session.add(BannedInstances(domain=name))
                print("Added 'Peertube Isolation' blocklist, see https://peertube_isolation.frama.io/")
                print("This can be reversed at /domains/banned using the 'unban all' button.")

            # Initial languages
            db.session.add(Language(name='Undetermined', code='und'))
            db.session.add(Language(code='en', name='English'))
            db.session.add(Language(code='de', name='Deutsch'))
            db.session.add(Language(code='es', name='Español'))
            db.session.add(Language(code='fi', name='Finnish'))
            db.session.add(Language(code='fr', name='Français'))
            db.session.add(Language(code='hi', name='हिन्दी'))
            db.session.add(Language(code='ja', name='日本語'))
            db.session.add(Language(code='zh', name='中文'))
            db.session.add(Language(code='pl', name='Polski'))
            db.session.add(Language(code='uk', name='Українська'))

            # Initial roles (ids 1-4, app/roles.py)
            admin_role = seed_default_roles()['Admin']   # the first account's, below

            # Add cron jobs to db to display warning to user if not run recently.
            # Each job has its 'frequency' set with a slight buffer from the recommended time in INSTALL.md
            # email_notifs.sh
            db.session.add(CronJobLog(name='send_missed_notifs', frequency=timedelta(hours=7)))
            db.session.add(CronJobLog(name='process_email_bounces', frequency=timedelta(hours=7)))
            db.session.add(CronJobLog(name='clean_up_old_activities', frequency=timedelta(hours=7)))
            # remove_orphan_files.sh
            db.session.add(CronJobLog(name='remove_orphan_files', frequency=timedelta(days=8)))
            # daily.sh
            db.session.add(CronJobLog(name='daily_maintenance', frequency=timedelta(hours=25)))
            # send_queue.sh
            db.session.add(CronJobLog(name='send_queue', frequency=timedelta(minutes=5)))

            if interactive == 'yes':
                # Admin user
                print('The admin user created here should be reserved for admin tasks and not used as a primary daily identity (unless this instance will only be for personal use).')
                user_name = input("Admin user name (ideally not 'admin'): ")
                email = input("Admin email address: ")
                while '@' in user_name or ' ' in user_name or user_name_is_taken(user_name, primary_domain().id):
                    print('User name cannot be an email address or have spaces, and must not be in use already.')
                    user_name = input("Admin user name (ideally not 'admin'): ")
                password = pwinput(prompt="Admin password: ")
                while len(password) < 8:
                    print('Password must be at least 8 characters')
                    password = pwinput(prompt="Admin password: ")
                verification_token = random_token(16)
                private_key, public_key = RsaKeys.generate_keypair()
                admin_user = User(user_name=user_name, title=user_name,
                                  email=email, verification_token=verification_token,
                                  instance_id=instance_id_of(primary_domain()), site_domain_id=primary_domain().id, email_unread_sent=False,
                                  private_key=private_key, public_key=public_key,
                                  alt_user_name=gibberish(randint(8, 20)))
                admin_user.set_password(password)
                admin_user.roles.append(admin_role)
                admin_user.verified = True
                admin_user.last_seen = utcnow()
                base = domain_base_url(primary_domain())   # the admin's home domain, as site_domain_id says
                admin_user.ap_profile_id = f"{base}/u/{admin_user.user_name.lower()}"
                admin_user.ap_public_url = f"{base}/u/{admin_user.user_name}"
                admin_user.ap_inbox_url = f"{base}/u/{admin_user.user_name.lower()}/inbox"
                db.session.add(admin_user)

            db.session.commit()
            print("Initial setup is finished.")


    @app.cli.command("reset-pwd")
    @click.option('--user', 'user_name', default=None,
                  help='The local account to reset, by user name. Without it, the account with user ID 1.')
    def reset_pwd(user_name):
        """Set a new password for a local account. The password is not echoed and is asked for twice."""
        if user_name:
            user = User.query.filter(db.func.lower(User.user_name) == user_name.lower(), User.ap_id.is_(None),
                                     User.deleted.is_(False)).first()
            if user is None:
                click.echo(f'No local account is called {user_name}.', err=True)
                sys.exit(1)
        else:
            user = db.session.get(User, 1)
        new_password = click.prompt(f'New password for {user.user_name}', hide_input=True, confirmation_prompt=True)
        if len(new_password) < 8:
            # This used to print the warning and then set the short password anyway
            click.echo('Password is too short, it needs to be 8 or more characters. Nothing was changed.', err=True)
            sys.exit(1)
        user.set_password(new_password)
        db.session.commit()
        click.echo(f'Password has been set for {user.user_name}.')

    @app.cli.command("resend-outage")
    @click.option('--since', required=True, type=click.DateTime(formats=['%Y-%m-%d', '%Y-%m-%dT%H:%M', '%Y-%m-%dT%H:%M:%S']),
                  help='Start of the outage, UTC.')
    @click.option('--until', type=click.DateTime(formats=['%Y-%m-%d', '%Y-%m-%dT%H:%M', '%Y-%m-%dT%H:%M:%S']),
                  default=None, help='End of the outage, UTC (exclusive). Without it, up to now.')
    @click.option('--software', default=None,
                  help='Only what was meant for peers running this software (e.g. lemmy). Without it, every peer.')
    @click.option('--kind', 'kinds', multiple=True, type=click.Choice(outage_resend.KINDS),
                  help='What to resend; repeat for more. Without it, posts, comments, votes and follows.')
    @click.option('--apply', 'do_apply', is_flag=True,
                  help='Queue the resends. Without it, only list what would be resent.')
    def resend_outage(since, until, software, kinds, do_apply):
        """Outage recovery: send again what local members posted, commented, voted and followed while peers were
        refusing our deliveries. Lists by default; --apply queues each item through the task that first sent it."""
        try:
            resends = outage_resend.plan(since, until, software, kinds or outage_resend.KINDS)
        except ValueError as error:
            click.echo(str(error), err=True)
            sys.exit(2)
        for resend in resends:
            click.echo(f'{resend.kind}: {resend.label}')
        counts = ', '.join(f'{sum(1 for r in resends if r.kind == kind)} {kind}'
                           for kind in outage_resend.KINDS if not kinds or kind in kinds)
        if do_apply:
            click.echo(f'Queued {outage_resend.apply(resends)}: {counts}.')
        else:
            click.echo(f'Would resend {len(resends)}: {counts}. Nothing was queued; run again with --apply.')

    @app.cli.command("lemmy-import")
    def lemmy_import():
        """Import data from a Lemmy database."""
        lemmy_db = input("Lemmy DB connection: ")
        if not lemmy_db.startswith('postgresql://'):
            print('Connection should be something like "postgresql://lemmy:eeeee@127.0.0.1:5434/lemmy"')
            return

        with app.app_context():


            # Test the Lemmy DB connection
            try:
                lemmy_engine = create_engine(lemmy_db)
                with lemmy_engine.connect() as conn:
                    conn.execute(text("SELECT 1"))
                print("Successfully connected to Lemmy database.")
            except Exception as e:
                print(f"Error connecting to Lemmy database: {e}")
                return

            # Get the local instance
            local_instance = Instance.query.filter_by(domain=current_app.config['SERVER_NAME']).first()
            if not local_instance:
                print("Error: Local instance not found. Make sure the database is initialized.")
                return

            # Get the Admin role for assigning to Lemmy admins
            admin_role = Role.admin()

            print("\nImporting users...")
            with lemmy_engine.connect() as lemmy_conn:
                # Get all instances
                result = lemmy_conn.execute(text('SELECT id, domain FROM "instance"'))

                for row in result:
                    if row.id != 1:
                        existing_instance = db.session.get(Instance, row.id)

                        if existing_instance:
                            existing_instance.domain = row.domain
                        else:
                            instance = Instance(id=row.id, domain=row.domain)
                            db.session.add(instance)
                            db.session.flush()

                # Get all users with their person data
                result = lemmy_conn.execute(text("""
                    SELECT 
                        p.id as person_id, p.name, p.display_name, p.avatar, p.bio,
                        p.published, p.updated, p.actor_id, p.banned, p.deleted,
                        p.private_key, p.public_key, p.matrix_user_id, p.bot_account,
                        p.ban_expires, p.instance_id,
                        lu.email, lu.password_encrypted, lu.email_verified,
                        lu.admin, lu.totp_2fa_secret
                    FROM person p
                    LEFT JOIN local_user lu ON p.id = lu.person_id
                    WHERE p.deleted = false
                """))

                users_imported = 0
                person_to_user_map = {}
                
                for row in result:
                    # Check if user exists, update or create
                    existing_user = db.session.get(User, row.person_id)
                    
                    if existing_user:
                        existing_user.user_name = row.name
                        existing_user.alt_user_name = row.display_name or row.name
                        existing_user.banned = row.banned if row.banned else False
                        existing_user.about = row.bio or ""
                        existing_user.public_key = row.public_key
                        existing_user.matrix_user_id = row.matrix_user_id
                        existing_user.bot = row.bot_account if row.bot_account else False
                        existing_user.instance_id = row.instance_id
                        existing_user.ap_id = actor_id_to_ap_id(row.actor_id)
                        existing_user.ap_profile_id = row.actor_id
                        existing_user.ap_public_url = row.actor_id
                        existing_user.created = row.published if row.published else utcnow()
                        existing_user.last_seen = row.updated if row.updated else utcnow()
                        
                        # Update email/password/verified only if this is a local user
                        if row.password_encrypted:
                            existing_user.email = row.email
                            existing_user.password_hash = row.password_encrypted
                            # set_password()'s stamp: tokens issued before this credential change are refused
                            existing_user.password_updated_at = utcnow()
                            existing_user.private_key = row.private_key
                            existing_user.ap_id = None
                            existing_user.verified = row.email_verified if row.email_verified else False
                            # Assign admin role for local users
                            if row.admin and admin_role and existing_user.id != 1:
                                if admin_role not in existing_user.roles:
                                    existing_user.roles.append(admin_role)
                        
                        person_to_user_map[row.person_id] = existing_user.id
                    else:
                        # Create new user - for remote users, password will be null
                        user = User(
                            id=row.person_id,
                            user_name=row.name,
                            alt_user_name=row.display_name or row.name,
                            email=row.email or "",
                            password_hash=row.password_encrypted or "",
                            verified=row.email_verified if row.email_verified else False,
                            banned=row.banned if row.banned else False,
                            about=row.bio or "",
                            public_key=row.public_key,
                            private_key=row.private_key,
                            matrix_user_id=row.matrix_user_id,
                            bot=row.bot_account if row.bot_account else False,
                            instance_id=row.instance_id,
                            site_domain_id=primary_domain().id if row.instance_id == 1 else None,
                            ap_id=None if row.instance_id == 1 else actor_id_to_ap_id(row.actor_id),
                            ap_profile_id=row.actor_id,
                            ap_public_url=row.actor_id,
                            created=row.published if row.published else utcnow(),
                            last_seen=row.updated if row.updated else utcnow()
                        )
                        db.session.add(user)
                        db.session.flush()
                        person_to_user_map[row.person_id] = user.id
                        
                        # Assign admin role for local users
                        if row.email and row.admin and admin_role and user.id != 1:
                            user.roles.append(admin_role)
                    
                    users_imported += 1

                print(f"  Imported {users_imported} users")
                db.session.commit()

                # Import communities
                print("\nImporting communities...")
                result = lemmy_conn.execute(text("""
                    SELECT 
                        id, name, title, description, published, updated, deleted, removed,
                        nsfw, actor_id, local, private_key, public_key, icon, banner,
                        inbox_url, shared_inbox_url, followers_url, moderators_url,
                        featured_url, visibility, posting_restricted_to_mods, hidden, instance_id
                    FROM community
                    WHERE deleted = false AND removed = false
                """))

                communities_imported = 0
                community_to_community_map = {}
                
                for row in result:
                    # Use admin (user 1) as placeholder creator for all communities
                    # since we can't easily determine the creator from Lemmy schema
                    creator_id = 1

                    existing_community = db.session.get(Community, row.id)
                    
                    if existing_community:
                        existing_community.name = row.name
                        existing_community.title = row.title or row.name
                        existing_community.description = row.description or ""
                        existing_community.instance_id = row.instance_id
                        existing_community.user_id = creator_id
                        existing_community.created_at = row.published if row.published else utcnow()
                        existing_community.last_active = row.updated if row.updated else utcnow()
                        existing_community.nsfw = row.nsfw if row.nsfw else False
                        existing_community.public_key = row.public_key
                        existing_community.private_key = row.private_key
                        existing_community.ap_id = None if row.instance_id == 1 else actor_id_to_ap_id(row.actor_id)
                        existing_community.ap_profile_id = row.actor_id
                        existing_community.ap_public_url = row.actor_id
                        existing_community.ap_inbox_url = row.inbox_url
                        existing_community.ap_followers_url = row.followers_url
                        existing_community.ap_outbox_url = row.shared_inbox_url or row.inbox_url
                        existing_community.restricted_to_mods = row.posting_restricted_to_mods if row.posting_restricted_to_mods else False
                        
                        community_to_community_map[row.id] = existing_community.id
                    else:
                        community = Community(
                            id=row.id,
                            name=row.name,
                            title=row.title or row.name,
                            description=row.description or "",
                            instance_id=row.instance_id,
                            site_domain_id=primary_domain().id if row.instance_id == 1 else None,
                            user_id=creator_id,
                            created_at=row.published if row.published else utcnow(),
                            last_active=row.updated if row.updated else utcnow(),
                            nsfw=row.nsfw if row.nsfw else False,
                            public_key=row.public_key,
                            private_key=row.private_key,
                            ap_id=None if row.instance_id == 1 else actor_id_to_ap_id(row.actor_id) ,
                            ap_profile_id=row.actor_id,
                            ap_public_url=row.actor_id,
                            ap_inbox_url=row.inbox_url,
                            ap_followers_url=row.followers_url,
                            ap_outbox_url=row.shared_inbox_url or row.inbox_url,
                            restricted_to_mods=row.posting_restricted_to_mods if row.posting_restricted_to_mods else False
                        )
                        db.session.add(community)
                        db.session.flush()
                        community_to_community_map[row.id] = community.id
                    
                    communities_imported += 1

                print(f"  Imported {communities_imported} communities")
                db.session.commit()

                # Import community memberships
                print("\nImporting community memberships...")
                
                # Delete existing memberships for communities we're importing
                for community_id in community_to_community_map.values():
                    CommunityMember.query.filter_by(community_id=community_id).delete()
                
                db.session.flush()

                # Import followers
                result = lemmy_conn.execute(text("""
                    SELECT person_id, community_id
                    FROM community_follower
                """))

                memberships_imported = 0
                for row in result:
                    user_id = person_to_user_map.get(row.person_id)
                    community_id = community_to_community_map.get(row.community_id)
                    
                    if user_id and community_id:
                        member = CommunityMember(
                            user_id=user_id,
                            community_id=community_id,
                            is_moderator=False,
                            is_owner=False,
                            created_at=utcnow()
                        )
                        db.session.add(member)
                        memberships_imported += 1

                # Import moderators
                result = lemmy_conn.execute(text("""
                    SELECT person_id, community_id
                    FROM community_moderator
                """))

                mod_imported = 0
                for row in result:
                    user_id = person_to_user_map.get(row.person_id)
                    community_id = community_to_community_map.get(row.community_id)
                    
                    if user_id and community_id:
                        member = CommunityMember.query.filter_by(
                            user_id=user_id, community_id=community_id
                        ).first()
                        
                        if member:
                            member.is_moderator = True
                            if mod_imported == 0:
                                member.is_owner = True
                        else:
                            member = CommunityMember(
                                user_id=user_id,
                                community_id=community_id,
                                is_moderator=True,
                                is_owner=(mod_imported == 0),
                                created_at=utcnow()
                            )
                            db.session.add(member)
                        mod_imported += 1

                print(f"  Imported {memberships_imported} memberships and {mod_imported} moderators")
                db.session.commit()

                # Import posts
                print("\nImporting posts...")
                result = lemmy_conn.execute(text("""
                    SELECT 
                        id, name, url, body, creator_id, community_id,
                        published, updated, deleted, removed, nsfw, ap_id, local,
                        embed_title, embed_description, thumbnail_url, language_id,
                        embed_video_url
                    FROM post
                    WHERE deleted = false AND removed = false
                """))

                posts_imported = 0
                lemmy_to_piefed_post = {}
                
                for row in result:
                    user_id = person_to_user_map.get(row.creator_id)
                    community_id = community_to_community_map.get(row.community_id)
                    
                    if not user_id or not community_id:
                        print(f"  Skipping post {row.id} - missing user or community")
                        continue

                    # Determine post type
                    if row.url:
                        if row.thumbnail_url:
                            post_type = POST_TYPE_IMAGE
                        elif row.embed_video_url and row.embed_video_url.strip():
                            post_type = POST_TYPE_VIDEO
                        else:
                            post_type = POST_TYPE_LINK
                    else:
                        post_type = POST_TYPE_ARTICLE

                    existing_post = db.session.get(Post, row.id)
                    
                    if existing_post:
                        existing_post.user_id = user_id
                        existing_post.community_id = community_id
                        existing_post.title = row.name or ""
                        existing_post.url = row.url or ""
                        existing_post.body = row.body or ""
                        existing_post.body_html=markdown_to_html(row.body or "")
                        existing_post.type = post_type
                        existing_post.created_at = row.published if row.published else utcnow()
                        existing_post.posted_at = row.published if row.published else utcnow()
                        existing_post.last_active = row.updated if row.updated else utcnow()
                        existing_post.nsfw = row.nsfw if row.nsfw else False
                        existing_post.ap_id = row.ap_id
                        existing_post.language_id = row.language_id if row.language_id else 2
                        existing_post.status = POST_STATUS_PUBLISHED
                        existing_post.instance_id = row.instance_id
                        
                        lemmy_to_piefed_post[row.id] = existing_post.id
                    else:
                        post = Post(
                            id=row.id,
                            user_id=user_id,
                            community_id=community_id,
                            title=row.name or "",
                            url=row.url or "",
                            body=row.body or "",
                            body_html=markdown_to_html(row.body or ""),
                            type=post_type,
                            created_at=row.published if row.published else utcnow(),
                            posted_at=row.published if row.published else utcnow(),
                            last_active=row.updated if row.updated else utcnow(),
                            nsfw=row.nsfw if row.nsfw else False,
                            ap_id=row.ap_id,
                            language_id=row.language_id if row.language_id else 2,
                            status=POST_STATUS_PUBLISHED,
                            instance_id=row.instance_id
                        )
                        db.session.add(post)
                        db.session.flush()
                        lemmy_to_piefed_post[row.id] = post.id
                    
                    posts_imported += 1

                print(f"  Imported {posts_imported} posts")
                db.session.commit()

                # Import comments
                print("\nImporting comments...")
                
                # Delete existing comments for posts we're importing
                for post_id in lemmy_to_piefed_post.values():
                    PostReply.query.filter_by(post_id=post_id).delete()
                
                db.session.flush()

                result = lemmy_conn.execute(text("""
                    SELECT 
                        id, creator_id, post_id, content, published, updated,
                        deleted, removed, ap_id, local, path, distinguished, language_id
                    FROM comment
                    WHERE deleted = false AND removed = false
                    ORDER BY id ASC
                """))

                comments_imported = 0
                lemmy_to_piefed_comment = {}
                
                for row in result:
                    user_id = person_to_user_map.get(row.creator_id)
                    piefed_post_id = lemmy_to_piefed_post.get(row.post_id)
                    
                    if not user_id or not piefed_post_id:
                        print(f"  Skipping comment {row.id} - missing user or post")
                        continue

                    post = db.session.get(Post, piefed_post_id)
                    if not post:
                        print(f"  Skipping comment {row.id} - post {piefed_post_id} not found")
                        continue

                    # Parse ltree path
                    path_parts = row.path.split('.') if row.path else []
                    parent_lemmy_id = int(path_parts[-2]) if len(path_parts) > 1 else None
                    parent_piefed_id = lemmy_to_piefed_comment.get(parent_lemmy_id) if parent_lemmy_id else None
                    
                    # Build PieFed path array
                    piefed_ancestors = []
                    if len(path_parts) > 1:
                        for lemmy_ancestor_id in path_parts[1:-1]:
                            if lemmy_ancestor_id != '0':
                                piefed_ancestor_id = lemmy_to_piefed_comment.get(int(lemmy_ancestor_id))
                                if piefed_ancestor_id:
                                    piefed_ancestors.append(piefed_ancestor_id)

                    depth = len(piefed_ancestors)

                    # app/models.py:3053-3060 is the convention every reader of this
                    # column assumes: a leading 0 sentinel, then each ancestor, then
                    # the reply's own id last, so root_id is path[1] and the ancestor
                    # list is path[:-1]. Storing only the ancestors gave a first-level
                    # nested comment a one-element path, which makes tuple(path[:-1])
                    # the empty tuple -- rendered by psycopg2 as `where id in ()` and
                    # rejected by Postgres -- turning delete_reply and restore_reply
                    # into a 500 for the comment's own author.
                    piefed_path = [0] + piefed_ancestors + [row.id]
                    
                    # Set root_id
                    if depth == 0 and parent_lemmy_id:
                        root_id = None
                    elif len(path_parts) > 1:
                        root_lemmy_id = int(path_parts[1]) if len(path_parts) > 1 else None
                        root_id = lemmy_to_piefed_comment.get(root_lemmy_id)
                    else:
                        root_id = None

                    existing_comment = db.session.get(PostReply, row.id)
                    
                    if existing_comment:
                        existing_comment.user_id = user_id
                        existing_comment.post_id = piefed_post_id
                        existing_comment.community_id = post.community_id
                        existing_comment.body = row.content or ""
                        existing_comment.body_html = markdown_to_html(row.content or "")
                        existing_comment.parent_id = parent_piefed_id
                        existing_comment.root_id = root_id
                        existing_comment.depth = depth
                        existing_comment.path = piefed_path
                        existing_comment.created_at = row.published if row.published else utcnow()
                        existing_comment.posted_at = row.published if row.published else utcnow()
                        existing_comment.distinguished = row.distinguished if row.distinguished else False
                        existing_comment.ap_id = row.ap_id
                        existing_comment.language_id = row.language_id if row.language_id else 2
                        existing_comment.instance_id = row.instance_id
                        existing_comment.domain_id = None
                        
                        lemmy_to_piefed_comment[row.id] = existing_comment.id
                    else:
                        comment = PostReply(
                            id=row.id,
                            user_id=user_id,
                            post_id=piefed_post_id,
                            community_id=post.community_id,
                            body=row.content or "",
                            body_html=markdown_to_html(row.content or ""),
                            parent_id=parent_piefed_id,
                            root_id=root_id,
                            depth=depth,
                            path=piefed_path,
                            created_at=row.published if row.published else utcnow(),
                            posted_at=row.published if row.published else utcnow(),
                            distinguished=row.distinguished if row.distinguished else False,
                            ap_id=row.ap_id,
                            language_id=row.language_id if row.language_id else 2,
                            instance_id=row.instance_id,
                            domain_id=None
                        )
                        db.session.add(comment)
                        db.session.flush()
                        lemmy_to_piefed_comment[row.id] = comment.id
                    
                    comments_imported += 1

                print(f"  Imported {comments_imported} comments")
                db.session.commit()

                print("\nImport completed successfully!")

    @app.cli.command('testing')
    def testing():
        with app.app_context():
            # calculate active users for day/week/month/half year
            # for local communities
            print("Calculating community stats...")

            # timing settings
            day = utcnow() - timedelta(hours=24)
            week = utcnow() - timedelta(days=7)
            month = utcnow() - timedelta(weeks=4)
            half_year = utcnow() - timedelta(weeks=26)  # 52 weeks/year divided by 2

            # get a list of the ids for communities
            comm_ids = db.session.query(Community.id).filter(Community.banned == False).all()
            comm_ids = [id for (id,) in comm_ids]  # flatten list of tuples

            for community_id in comm_ids:
                for interval in day, week, month, half_year:
                    count = db.session.execute(text('''
                                 SELECT count(*) FROM
                                 (
                                     SELECT p.user_id FROM "post" p
                                     WHERE p.posted_at > :time_interval
                                         AND p.from_bot = False
                                         AND p.community_id = :community_id
                                     UNION
                                     SELECT pr.user_id FROM "post_reply" pr
                                     WHERE pr.posted_at > :time_interval
                                         AND pr.from_bot = False
                                         AND pr.community_id = :community_id
                                     UNION
                                     SELECT pv.user_id FROM "post_vote" pv
                                     INNER JOIN "user" u ON pv.user_id = u.id
                                     INNER JOIN "post" p ON pv.post_id = p.id
                                     WHERE pv.created_at > :time_interval
                                         AND u.bot = False
                                         AND p.community_id = :community_id
                                     UNION
                                     SELECT prv.user_id FROM "post_reply_vote" prv
                                     INNER JOIN "user" u ON prv.user_id = u.id
                                     INNER JOIN "post_reply" pr ON prv.post_reply_id = pr.id
                                     INNER JOIN "post" p ON pr.post_id = p.id
                                     WHERE prv.created_at > :time_interval
                                         AND u.bot = False
                                         AND p.community_id = :community_id
                                 ) AS activity
                             '''), {'time_interval': interval, 'community_id': community_id}).scalar()

                    # update the community stats in the db
                    try:
                        if interval == day:
                            c = db.session.get(Community, community_id)
                            c.active_daily = count
                        elif interval == week:
                            c = db.session.get(Community, community_id)
                            c.active_weekly = count
                        elif interval == month:
                            c = db.session.get(Community, community_id)
                            c.active_monthly = count
                        elif interval == half_year:
                            c = db.session.get(Community, community_id)
                            c.active_6monthly = count
                        # commit to the db
                        db.session.commit()
                    except Exception as e:
                        print(f"Exception: {e}, db rollback initiated.")
                        db.session.rollback()
                        raise
                    finally:
                        db.session.remove()
            print("Stats update complete.")

    @app.cli.command('daily-maintenance-celery')
    def daily_maintenance_celery():
        """Schedule daily maintenance tasks via Celery background queue"""
        with app.app_context():

            print(f'Scheduling daily maintenance tasks via Celery at {datetime.now()}')

            if not current_app.debug:
                sleep(uniform(0, 30))  # Cron jobs are not very granular so many instances will be doing this at the same time. A random delay avoids this.

            # Schedule all maintenance tasks (sync in debug mode, async in production)
            if current_app.debug:
                if get_setting('enable_instance_chooser', False):
                    refresh_instance_chooser()
                cleanup_old_notifications()
                cleanup_old_read_posts()
                cleanup_send_queue()
                process_expired_bans()
                remove_old_community_content()
                update_hashtag_counts()
                delete_old_soft_deleted_content()
                update_community_stats()
                cleanup_old_voting_data()
                pseudonymise_settled()
                recheck_profile_links()
                clear_old_ip_addresses()
                remove_unpaid_registrations()
                delete_due_communities()
                end_expired_subscriptions()
                unban_expired_users()
                sync_defederation_subscriptions()
                check_instance_health()
                monitor_healthy_instances()
                recalculate_user_attitudes()
                calculate_community_activity_stats()
                cleanup_old_activitypub_logs()
                archive_old_posts()
                archive_old_users()
                if get_setting('auto_add_remote_communities', False):
                    add_remote_communities()
                clean_up_tmp()
                check_connections()
                bluesky_slots()
                print('All maintenance tasks completed synchronously (debug mode)')
            else:
                if get_setting('enable_instance_chooser', False):
                    refresh_instance_chooser.delay()
                cleanup_old_notifications.delay()
                cleanup_old_read_posts.delay()
                cleanup_send_queue.delay()
                process_expired_bans.delay()
                remove_old_community_content.delay()
                update_hashtag_counts.delay()
                delete_old_soft_deleted_content.delay()
                update_community_stats.delay()
                cleanup_old_voting_data.delay()
                pseudonymise_settled.delay()
                recheck_profile_links.delay()
                clear_old_ip_addresses.delay()
                remove_unpaid_registrations.delay()
                delete_due_communities_task.delay()
                end_expired_subscriptions.delay()
                unban_expired_users.delay()
                sync_defederation_subscriptions.delay()
                check_instance_health.delay()
                monitor_healthy_instances.delay()
                recalculate_user_attitudes.delay()
                calculate_community_activity_stats.delay()
                cleanup_old_activitypub_logs.delay()
                archive_old_posts.delay()
                archive_old_users.delay()
                if get_setting('auto_add_remote_communities', False):
                    add_remote_communities.delay()
                clean_up_tmp.delay()
                expire_relayed_posts.delay()
                check_connections_task.delay()
                bluesky_slots_task.delay()
                print('All maintenance tasks scheduled successfully (production mode)')


            log_cron_task_to_db("daily_maintenance_celery")

            plugins.fire_hook('cron_daily')

    @app.cli.command('daily-maintenance')
    def daily_maintenance():

        def checkpoint(label):
            # Release db.session's connection between steps. Steps use their own sessions and can take a long time,
            # during which db.session's connection would otherwise sit 'idle in transaction' and get killed by the DB
            # server / pgbouncer / network, causing the next db.session query to fail. Sometimes, on some servers, occasionally.
            db.session.remove()
            print(f'{label} {datetime.now()}', flush=True)   # flushed: piped stdout would hold it until the job ends

        failed = []

        def run(step):
            # Each step is on its own: one that raises (a deadlock with live traffic, a remote server's bad reply) is
            # logged with its traceback and the rest still run. The command then exits non-zero, so the scheduler still
            # sees the failure. Each step's start and duration are logged, so the log shows which step a long run is
            # in while it runs, and where a run's time went.
            name = maintenance_step_name(step)
            current_app.logger.info(f'daily-maintenance: {name} started')
            started = perf_counter()
            try:
                step()
            except Exception:
                current_app.logger.exception(f'daily-maintenance: {name} failed')
                failed.append(name)
                db.session.remove()   # whatever the failed step left in db.session goes with it
            finally:
                current_app.logger.info(f'daily-maintenance: {name} took {perf_counter() - started:.1f}s')

        if not current_app.debug:
            sleep(uniform(0, 10))  # Cron jobs are not very granular so there is a danger all instances will send in the same instant. A random delay avoids this.
        checkpoint('1')
        if get_setting('enable_instance_chooser', False):
            run(refresh_instance_chooser)
        checkpoint('2')
        run(cleanup_old_notifications)
        checkpoint('3')
        run(cleanup_old_read_posts)
        checkpoint('4')
        run(cleanup_send_queue)
        run(check_connections)   # connected accounts: YouTube's limit on data whose access ended (spec §20)
        checkpoint('5')
        run(process_expired_bans)
        checkpoint('6')
        run(remove_old_community_content)
        run(remove_old_bot_content)
        run(expire_relayed_posts)
        checkpoint('7')
        run(update_hashtag_counts)
        checkpoint('8')
        run(update_community_stats)
        checkpoint('9')
        run(cleanup_old_voting_data)
        run(pseudonymise_settled)
        run(recheck_profile_links)   # modern UI P4: field links checked again weekly
        run(clear_old_ip_addresses)
        run(remove_unpaid_registrations)
        run(delete_due_communities)
        run(end_expired_subscriptions)
        checkpoint('10')
        run(unban_expired_users)
        checkpoint('11')
        run(sync_defederation_subscriptions)
        checkpoint('12')
        run(check_instance_health.delay)
        checkpoint('13')
        run(monitor_healthy_instances.delay)
        checkpoint('14')
        run(recalculate_user_attitudes)
        checkpoint('15')
        run(calculate_community_activity_stats)
        checkpoint('16')
        run(cleanup_old_activitypub_logs)
        checkpoint('17')
        if get_setting('auto_add_remote_communities', False):
            run(add_remote_communities)
            checkpoint('18')
        run(clean_up_tmp)
        checkpoint('19')
        run(delete_old_soft_deleted_content)   # 35 mins
        checkpoint('20')
        run(archive_old_posts)   # 2 hours
        checkpoint('21')
        run(archive_old_users)
        checkpoint('22')
        run(pwn_bots)
        run(bluesky_slots)   # Bluesky accounts made here: free and fill their slots (ATProto spec §9)
        checkpoint('Finished')

        if failed:
            # Logged as run only when every step succeeded, so a partial run still shows as overdue in the admin.
            print(f'daily-maintenance: {len(failed)} step(s) failed: {", ".join(failed)}', file=sys.stderr)
            sys.exit(1)
        log_cron_task_to_db("daily_maintenance")

    @app.cli.command('archive-old-posts')
    def archive_old_p():
        with app.app_context():

            archive_old_posts()
            print('Done')

    @app.cli.command('send-queue')
    def send_queue():
        with app.app_context():
            try:
                try:  # avoid parallel runs of this task using Redis lock
                    with app_pkg.redis_client.lock("lock:send-queue", timeout=300, blocking_timeout=1):
                        remove_expired_grants()   # RB11; the checks already ignore them
                        # Check size of redis memory. Abort if > 200 MB used
                        try:
                            if app_pkg.redis_client and current_app.config['REDIS_MEMORY_LIMIT'] != -1 and \
                                    app_pkg.redis_client.memory_stats()['total.allocated'] > current_app.config['REDIS_MEMORY_LIMIT']:
                                print('Redis memory is quite full - stopping send queue to avoid making it worse.')
                                app_pkg.redis_client.set('pause_federation', "1", ex=600)   # this also stops incoming federation
                                return
                            else:
                                app_pkg.redis_client.set('pause_federation', "0", ex=600)
                        except:  # retrieving memory stats fails on recent versions of redis. Once the redis package is fixed this problem should go away.
                            ...
                        if not current_app.debug:
                            sleep(uniform(0, 10))  # Cron jobs are not very granular so there is a danger all instances will send in the same instant. A random delay avoids this.

                        to_be_deleted = []
                        # Send all waiting Activities that are due to be sent
                        for to_send in db.session.query(SendQueue).filter(SendQueue.send_after < utcnow()):
                            if instance_online(to_send.destination_domain):
                                if to_send.retries <= to_send.max_retries:
                                    send_post_request(to_send.destination, json.loads(to_send.payload), to_send.private_key,
                                                      to_send.actor,
                                                      retries=to_send.retries + 1)
                                to_be_deleted.append(to_send.id)
                            elif instance_gone_forever(to_send.destination_domain):
                                to_be_deleted.append(to_send.id)
                        # Remove them once sent - send_post_request will have re-queued them if they failed
                        if len(to_be_deleted):
                            db.session.execute(text('DELETE FROM "send_queue" WHERE id IN :to_be_deleted'),
                                               {'to_be_deleted': tuple(to_be_deleted)})
                            db.session.commit()

                        publish_scheduled_posts()

                        requeue_stuck_media()   # A13.9: uploads a killed probe_media left behind
                        sweep_crossposts()   # connected accounts: retries and work a lost task left (spec §8)
                        atproto_identity_sweep()   # Bluesky identity records a lost task left half made
                        atproto_poll_due()   # Bluesky notifications, every two minutes for each account

                        send_batched_activities()

                        reminders()

                        dispatch_due_messages()   # admin messages now due (messaging spec D15, D17)

                        if current_app.config['RSS_FEEDS']:
                            rss_feeds()

                        plugins.fire_hook('cron_often')

                except redis.exceptions.LockError:
                    print('Send queue is still running - stopping this process to avoid duplication.')
                    return
                except Exception as e:
                    print('Could not connect to redis or other error occurred')
                    raise e
            except Exception:
                db.session.rollback()
                raise

            log_cron_task_to_db("send_queue")


    @app.cli.command('reopen')
    def reopen():
        app_pkg.redis_client.set('pause_federation', '666', ex=1)
        print('Done')

    @app.cli.command('publish-scheduled-posts')
    def publish_scheduled_posts_command():
        # for dev/debug purposes this is it's own separate cli command but once it's finished we'll want to remove the @app.cli.command decorator
        # so that instance admins don't need to set up another cron job
        publish_scheduled_posts()

    def publish_scheduled_posts():
            """Publish each scheduled post that is due. One post that cannot be published is logged and skipped, as
            requeue_stuck_media does: this runs inside send-queue's minute, whose other work must still run."""
            for post in Post.query.filter(Post.status == POST_STATUS_SCHEDULED, Post.deleted == False,
                                          Post.scheduled_for != None).order_by(Post.id).all():
                post_id = post.id   # read now: the rollback expires the post
                try:
                    publish_scheduled_post(post)
                except Exception as error:
                    db.session.rollback()
                    current_app.logger.error(f'publish_scheduled_posts: post {post_id}: {error!r}')

    def publish_scheduled_post(post):
                if not post.timezone:
                    # an author who never chose a timezone schedules in UTC: without one the post was never published
                    post.timezone = post.author.timezone or 'UTC'
                if post.scheduled_for and post.timezone:  # pragma: no branch -- the query and the line above set both
                    date_with_tz = post.scheduled_for.replace(tzinfo=ZoneInfo(post.timezone))
                    if date_with_tz.astimezone(ZoneInfo('UTC')) > utcnow(naive=False):
                        return
                    if post.repeat and post.repeat != 'none' and media_of(post) is not None:
                        # A copy takes every column, the media record, url and image_id with them: every copy
                        # would share one file and thumbnail, and purging any one would remove them for all
                        logger.info(f'Scheduled post {post.id} has uploaded media: published once, not repeated')
                        next_occurrence = None
                    elif post.repeat and post.repeat != 'none':
                        next_occurrence = post.scheduled_for + find_next_occurrence(post)
                    else:
                        next_occurrence = None
                    # F7: the author may have lost the right to post here since scheduling. Skip this occurrence;
                    # a repeating schedule moves on to its next one
                    if not can_create_post(post.author, post.community):
                        logger.info(f'Scheduled post {post.id} not published: its author may not post in '
                                    f'community {post.community_id}')
                        if next_occurrence:
                            post.scheduled_for = next_occurrence
                            db.session.commit()
                        return
                    # One shot scheduled post
                    if not next_occurrence:
                        post.status = POST_STATUS_PUBLISHED
                        post.scheduled_for = None
                        post.posted_at = utcnow()
                        post.edited_at = None
                        post.title = render_from_tpl(post.title)
                        post.community.last_active = utcnow()   # the community feed's ETag is its last_active
                        if post.type == POST_TYPE_POLL:
                            # its end was set when it was written: keep the duration its author chose from now
                            poll = db.session.get(Poll, post.id)
                            if poll is not None and poll.end_poll is not None:
                                poll.end_poll = post.posted_at + (poll.end_poll - post.created_at)
                        db.session.commit()

                        # Federate post
                        task_selector('make_post', post_id=post.id)
                        feature_published_post(post)   # add_post left a scheduled post's sticky to its publish

                        # create Notification()s for all the people subscribed to this post.community, post.author, post.topic_id and feed
                        notify_about_post(post)
                        post_published(post)   # connected accounts

                    # Scheduled post with multiple occurences
                    else:
                        # Create a new instance and copy all fields
                        scheduled_post = Post()
                        for column in post.__table__.columns:
                            setattr(scheduled_post, column.name, getattr(post, column.name))
                        scheduled_post.id = None
                        scheduled_post.ap_id = None
                        scheduled_post.scheduled_for = None
                        scheduled_post.archived = None
                        scheduled_post.posted_at = utcnow()
                        scheduled_post.created_at = utcnow()
                        scheduled_post.edited_at = None
                        scheduled_post.reports = 0
                        scheduled_post.up_votes = 0
                        scheduled_post.down_votes = 0
                        scheduled_post.ranking = 0.0
                        scheduled_post.ranking_scaled = 0.0
                        scheduled_post.last_active = None
                        scheduled_post.ip = None
                        scheduled_post.status = POST_STATUS_PUBLISHED
                        scheduled_post.title = render_from_tpl(scheduled_post.title)
                        post.community.last_active = utcnow()   # the community feed's ETag is its last_active
                        scheduled_post.flair = post.flair
                        scheduled_post.tags = post.tags
                        db.session.add(scheduled_post)
                        db.session.commit()

                        scheduled_post.generate_ap_id(scheduled_post.community)
                        # Update the scheduled_for with the next occurrence date
                        post.scheduled_for = next_occurrence

                        # Small hack to make image urls unique and avoid creating
                        # a crosspost when scheduling an image post
                        if post.type == POST_TYPE_IMAGE:
                            uid = uuid.uuid4().hex
                            if "?uid=" in post.image.source_url:
                                post.image.source_url = re.sub(r"\?uid=.*$", f"?uid={uid}", post.image.source_url)
                            else:
                                post.image.source_url += f"?uid={uid}"

                        vote = PostVote(user_id=post.user_id, post_id=scheduled_post.id, author_id=scheduled_post.user_id,
                                        effect=1)
                        db.session.add(vote)
                        db.session.commit()

                        task_selector('make_post', post_id=scheduled_post.id)
                        notify_about_post(scheduled_post)
                        post_published(scheduled_post, template=post)   # connected accounts: the template's choices


    @app.cli.command('send-batched-activities')
    def send_batched_activities_command():
        send_batched_activities()

    def send_batched_activities():
        instances_and_communities = db.session.execute(text("""SELECT DISTINCT instance_id, community_id
                                                                FROM "activity_batch"
                                                                ORDER BY instance_id, community_id""")).fetchall()
        current_instance = None
        for instances_and_community in instances_and_communities:
            if current_instance is None or current_instance.id != instances_and_community[0]:
                current_instance = db.session.get(Instance, instances_and_community[0])
            community = db.session.get(Community, instances_and_community[1])

            payloads = ActivityBatch.query.filter(ActivityBatch.instance_id == current_instance.id, ActivityBatch.community_id == community.id).order_by(ActivityBatch.created).all()
            # D54 (owner ruling): at most ANNOUNCE_MAX_OBJECTS objects per Announce, the most a receiver processes
            for start in range(0, len(payloads), ANNOUNCE_MAX_OBJECTS):
                announce_id = activity_id('announce', community)
                actor = community.public_url()
                to = ["https://www.w3.org/ns/activitystreams#Public"]
                cc = [community.ap_followers_url]
                announce = {
                    'id': announce_id,
                    'type': 'Announce',
                    'actor': actor,
                    'object': [],
                    '@context': default_context(),
                    'to': to,
                    'cc': cc
                }
                delete_payloads = []
                for payload in payloads[start:start + ANNOUNCE_MAX_OBJECTS]:
                    announce['object'].append(payload.payload)
                    delete_payloads.append(payload.id)
                send_post_request(current_instance.inbox, announce, community.private_key, community.public_url() + '#main-key')
                ActivityBatch.query.filter(ActivityBatch.id.in_(delete_payloads)).delete()
                db.session.commit()

    @app.cli.command('reminders')
    def reminders_command():
        reminders()

    def reminders():
        pending_reminders = Reminder.query.filter(Reminder.remind_at < utcnow()).all()
        for pending_reminder in pending_reminders:
            targets_data = {'gen': '0'}
            with force_locale(get_recipient_language(pending_reminder.user_id)):
                if pending_reminder.reminder_type == 1:
                    post = db.session.get(Post, pending_reminder.reminder_destination)
                    title = _('Reminder: %(title)s', title=post_title_for(post, pending_reminder.user_id))
                    url = f'/post/{post.id}'
                    targets_data['post_id'] = post.id
                elif pending_reminder.reminder_type == 2:
                    post_reply = db.session.get(PostReply, pending_reminder.reminder_destination)
                    title = _('Reminder: comment on %(title)s',
                              title=post_title_for(post_reply.post, pending_reminder.user_id))
                    url = f'/post/{post_reply.post.id}/comment/{post_reply.id}'
                    targets_data['comment_id'] = post_reply.id
                else:
                    db.session.delete(pending_reminder)
                    db.session.commit()
                    continue
            notify = Notification(title=shorten_string(title, 140), url=url,
                                  user_id=pending_reminder.user_id,
                                  author_id=pending_reminder.user_id, notif_type=NOTIF_REMINDER,
                                  subtype=None,
                                  targets=targets_data)
            db.session.add(notify)
            db.session.execute(text('UPDATE "user" SET unread_notifications = unread_notifications + 1 WHERE id = :user_id'), {
                'user_id': pending_reminder.user_id
            })
            db.session.delete(pending_reminder)
            db.session.commit()

    @app.cli.command('rss-feeds')
    def rss_feeds_command():
        rss_feeds()

    def rss_feeds():

        # Find or create the feed_bot user
        feed_bot = User.query.filter(local_named(User, 'feed_bot', primary_domain())).first()
        if not feed_bot:
            # Create the feed_bot user, on the primary domain its RSS posts federate from
            private_key, public_key = RsaKeys.generate_keypair()
            base = domain_base_url(primary_domain())
            feed_bot = User(
                user_name='feed_bot',
                title='RSS',
                email='feed_bot@' + current_app.config['SERVER_NAME'],
                verification_token=random_token(16),
                private_key=private_key,
                public_key=public_key,
                instance_id=instance_id_of(primary_domain()),
                site_domain_id=primary_domain().id,
                bot=True,
                verified=True,
                email_unread_sent=False,
                alt_user_name=random_token(20),
                ap_profile_id=f"{base}/u/feed_bot",
                ap_public_url=f"{base}/u/feed_bot",
                ap_inbox_url=f"{base}/u/feed_bot/inbox",
                suppress_crossposts=True,
                accept_private_messages=0,
                admin_note='Automatically created bot to author RSS feed posts',
                searchable=False,
                indexable=False,
                newsletter=False,
            )
            feed_bot.set_password(random_token(32))
            db.session.add(feed_bot)
            db.session.commit()

        # Generate JWT token for feed_bot
        auth_token = f"Bearer {feed_bot.encode_jwt_token()}"

        # Get all feeds that need checking
        feeds = RssFeed.query.filter(RssFeed.next_check < utcnow(), RssFeed.error_count < 30).all()

        g.site = db.session.get(Site, 1)

        for feed in feeds:
            try:
                # Fetch the RSS feed
                response = get_request(feed.url, max_bytes=MEDIA_MAX_BYTES, max_seconds=MEDIA_MAX_SECONDS, retry=True)

                if response.status_code >= 400:
                    feed.last_error = utcnow()
                    feed.error_count += 1
                    feed.next_check = utcnow() + timedelta(minutes=feed.check_frequency)
                    db.session.commit()
                    continue

                # Check for 304 Not Modified
                if response.status_code == 304:
                    feed.next_check = utcnow() + timedelta(minutes=feed.check_frequency)
                    feed.error_count = 0
                    db.session.commit()
                    continue

                if response.status_code == 302:  # Follow redirections once only
                    response = get_request(response.headers['Location'], max_bytes=MEDIA_MAX_BYTES,
                                           max_seconds=MEDIA_MAX_SECONDS, retry=True)
                    if response.status_code >= 400:
                        feed.last_error = utcnow()
                        feed.error_count += 1
                        feed.next_check = utcnow() + timedelta(minutes=feed.check_frequency)
                        db.session.commit()
                        continue

                    # Check for 304 Not Modified
                    if response.status_code == 304:
                        feed.next_check = utcnow() + timedelta(minutes=feed.check_frequency)
                        feed.error_count = 0
                        db.session.commit()
                        continue

                # Client-side etag check: if etag hasn't changed, skip processing
                # This handles servers that don't return 304 properly
                new_etag = response.headers.get('etag') or response.headers.get('ETag')
                new_last_modified = response.headers.get('last-modified') or response.headers.get('Last-Modified')

                # Normalize etag by removing compression suffixes and weak etag prefix
                normalized_new_etag = new_etag
                if new_etag:
                    # Remove W/ prefix for weak etags
                    if new_etag.startswith('W/'):
                        normalized_new_etag = new_etag[2:]
                    # Remove compression suffixes
                    for suffix in ['-gzip', '-br', '-compress', '-deflate']:
                        if normalized_new_etag.endswith(suffix):
                            normalized_new_etag = normalized_new_etag[:-len(suffix)]
                            break

                # Compare with stored etag (also normalize it)
                normalized_stored_etag = feed.etag
                if feed.etag:
                    if feed.etag.startswith('W/'):
                        normalized_stored_etag = feed.etag[2:]
                    for suffix in ['-gzip', '-br', '-compress', '-deflate']:
                        if normalized_stored_etag.endswith(suffix):
                            normalized_stored_etag = normalized_stored_etag[:-len(suffix)]
                            break

                # Check if content is unchanged
                if normalized_new_etag and normalized_stored_etag and normalized_new_etag == normalized_stored_etag:
                    feed.next_check = utcnow() + timedelta(minutes=feed.check_frequency)
                    feed.error_count = 0
                    db.session.commit()
                    continue

                # Update etag and last_modified from response headers
                # Normalize and store the new etag
                normalized_etag_for_storage = normalized_new_etag

                # Update feed metadata
                feed.next_check = utcnow() + timedelta(minutes=feed.check_frequency)
                if normalized_etag_for_storage:
                    feed.etag = normalized_etag_for_storage
                if new_last_modified:
                    feed.last_modified = new_last_modified
                db.session.commit()

                if not response.content:
                    continue

                # Parse the feed
                parsed_feed = fastfeedparser.parse(response.content, include_media=False, include_enclosures=False)

                # Check if feed has entries
                if not hasattr(parsed_feed, 'entries') or not parsed_feed.entries:
                    db.session.commit()
                    continue

                # Check if this is the first time we're retrieving this feed
                # If there are no existing RssFeedItems (this is the first fetch), record all current guids without creating posts, to avoid an initial flood of posts
                existing_items_count = RssFeedItem.query.filter_by(feed_id=feed.id).count()
                is_first_fetch = existing_items_count == 0

                items_processed = 0
                items_recorded = 0
                # Process each item in the feed
                for item in parsed_feed.entries:
                    # Generate a GUID for the item - use item.id if available, otherwise create one
                    item_guid = item.get('id') or item.get('link')
                    if not item_guid:
                        item_guid = hashlib.sha256(
                            f"{item.get('title', '')}|{item.get('published', '')}|{item.get('description', '')}".encode()
                        ).hexdigest()

                    # Check if this item has already been processed
                    existing_item = RssFeedItem.query.filter_by(feed_id=feed.id, guid=item_guid).first()

                    if existing_item:
                        continue

                    # If this is the first fetch, just record the guid without creating a post
                    if is_first_fetch:
                        rss_item = RssFeedItem(feed_id=feed.id, guid=item_guid, post_id=None)
                        db.session.add(rss_item)
                        items_recorded += 1
                        continue

                    # Prepare input for make_post
                    item_title = item.get('title') or 'Untitled'
                    item_url = item.get('link') or ''
                    item_body = item.get('description') or item.get('summary') or ''

                    input_data = {
                        'title': shorten_string(item_title, 250),
                        'url': strip_tracking(item_url),
                        'body': shorten_string(html_to_text(item_body), 500),
                        'language_id': site_language_id(g.site),  # Default language. Can this be found in the rss feed?
                        'nsfw': False,
                        'ai_generated': False,
                        'notify_author': False,
                        'image_alt_text': '',
                        'flair_id': feed.flair_id,
                        'crosspost_to': [],   # an imported feed item goes to no connected account
                    }

                    try:
                        # Create the post!
                        result = make_post(
                            input=input_data,
                            community=feed.community,
                            type=POST_TYPE_LINK,
                            src=SRC_API,
                            auth=auth_token
                        )

                        # get post from result - for SRC_API, result is (user.id, post)
                        if isinstance(result, tuple):
                            post_obj = result[1]
                        else:
                            post_obj = result

                        # Record that we've processed this item
                        rss_item = RssFeedItem(feed_id=feed.id, guid=item_guid, post_id=post_obj.id)
                        db.session.add(rss_item)
                        items_processed += 1

                    except Exception as e:
                        current_app.logger.error(f"Error creating post from item {item_guid}: {e}")
                        db.session.rollback()
                        rss_item = RssFeedItem(feed_id=feed.id, guid=item_guid, post_id=None)
                        db.session.add(rss_item)
                        continue

                # Commit all the new items and feed updates
                feed.error_count = 0
                db.session.commit()

            except Exception as e:
                current_app.logger.error(f"Error processing feed {feed.id}: {e}")
                # Update error tracking
                feed.error_count += 1
                feed.last_error = utcnow()
                db.session.commit()

    @app.cli.command('move-files-to-s3')
    def move_files_to_s3():
        with app.app_context():

            print('This will run for a long time, you should run it in a tmux session. Hit Ctrl+C now if not using tmux.')
            sleep(5.0)
            boto3_session = boto3.session.Session()
            s3 = boto3_session.client(
                service_name='s3',
                region_name=current_app.config['S3_REGION'],
                endpoint_url=current_app.config['S3_ENDPOINT'],
                aws_access_key_id=current_app.config['S3_ACCESS_KEY'],
                aws_secret_access_key=current_app.config['S3_ACCESS_SECRET'],
            )
            for community in Community.query.filter(Community.banned == False):
                did_something = False
                if community.icon_id:
                    did_something = True
                    move_file_to_s3(community.icon_id, s3)
                if community.image_id:
                    did_something = True
                    move_file_to_s3(community.image_id, s3)
                if did_something:
                    print(f'Moved image for community {community.link()}')

            for user in User.query.filter(User.deleted == False, User.banned == False,
                                          User.last_seen > utcnow() - timedelta(days=180)):
                did_something = False
                if user.avatar_id:
                    did_something = True
                    move_file_to_s3(user.avatar_id, s3)
                if user.cover_id:
                    did_something = True
                    move_file_to_s3(user.cover_id, s3)
                if did_something:
                    print(f'Moved image for user {user.link()}')
            s3.close()
            print('Done')

    @app.cli.command('move-post-images-to-s3')
    def move_post_images_to_s3():
        with app.app_context():
            processed = 0
            print('Beginning move of post images... this could take a long time. Use tmux.')
            hosted = {'hosted': tuple(sorted(hosted_instance_ids()))}
            local_post_image_ids = list(db.session.execute(text(
                'SELECT image_id FROM "post" WHERE deleted is false and image_id is not null and instance_id IN :hosted ORDER BY id DESC'), hosted).scalars())
            remote_post_image_ids = list(db.session.execute(text(
                'SELECT image_id FROM "post" WHERE deleted is false and image_id is not null and instance_id NOT IN :hosted ORDER BY id DESC'), hosted).scalars())
            boto3_session = boto3.session.Session()
            s3 = boto3_session.client(
                service_name='s3',
                region_name=current_app.config['S3_REGION'],
                endpoint_url=current_app.config['S3_ENDPOINT'],
                aws_access_key_id=current_app.config['S3_ACCESS_KEY'],
                aws_secret_access_key=current_app.config['S3_ACCESS_SECRET'],
            )
            for post_image_id in local_post_image_ids:
                move_file_to_s3(post_image_id, s3)
                processed += 1
                if processed % 5:
                    print(processed)

            print('Finished moving local post images, doing remote ones now...')
            for post_image_id in remote_post_image_ids:
                move_file_to_s3(post_image_id, s3)
                processed += 1
                if processed % 5:
                    print(processed)
            s3.close()
            print('Done')

    @app.cli.command('move-more-post-images-to-s3')
    def move_more_post_images_to_s3():
        with app.app_context():
            server_name = current_app.config['SERVER_NAME']
            boto3_session = boto3.session.Session()
            s3 = boto3_session.client(
                service_name='s3',
                region_name=current_app.config['S3_REGION'],
                endpoint_url=current_app.config['S3_ENDPOINT'],
                aws_access_key_id=current_app.config['S3_ACCESS_KEY'],
                aws_secret_access_key=current_app.config['S3_ACCESS_SECRET'],
            )

            file_ids = list(db.session.execute(
                text(f'select id from "file" where source_url like \'https://{server_name}/static%\'')).scalars())
            for file_id in file_ids:
                file = db.session.get(File, file_id)
                content_type = guess_mime_type(file.source_url)
                extra_args = {'ContentType': content_type}
                if current_app.config.get('S3_STORAGE_CLASS'):
                    extra_args['StorageClass'] = current_app.config['S3_STORAGE_CLASS']
                if current_app.config.get('S3_PUBLIC_ACL'):
                    extra_args['ACL'] = 'public-read'
                new_path = file.source_url.replace('/static/media/', "/")
                s3_path = new_path.replace(f'https://{server_name}/', '')
                new_path = new_path.replace(server_name, current_app.config['S3_PUBLIC_URL'])
                local_file = file.source_url.replace(f'https://{server_name}/static/media/', 'app/static/media/')
                if os.path.isfile(local_file):
                    try:
                        s3.upload_file(local_file, current_app.config['S3_BUCKET'], s3_path,
                                       ExtraArgs=extra_args)
                    except Exception as e:
                        print(f"Error uploading {local_file}: {e}")
                        continue   # keep the only copy and the record that names it; a later run tries again
                    os.unlink(local_file)
                    file.source_url = new_path
                    print(new_path)
                else:
                    print('Could not find ' + local_file)

                db.session.commit()
        print('Done')

    @app.cli.command("spaceusage")
    def spaceusage():
        with app.app_context():
            for user in User.query.all():
                filesize = user.filesize()
                num_content = user.num_content()
                if filesize > 0 and num_content > 0:
                    print(f'{user.id},"{user.ap_id}",{filesize},{num_content}')

    @app.cli.command("remove_orphan_files")
    def remove_orphan_files():
        """Delete media files no record names: under media/users (remove_user_orphans), then media/posts."""
        with app.app_context():
            remove_user_orphans()
            remove_post_orphans()
            log_cron_task_to_db("remove_orphan_files")

    @app.cli.command("expire_old_media")
    def expire_old_media():
        """ Hourly: relayed posts past their retention, then local copies of remote images past the media cap. Each has
        a time budget, and relayed posts arrive faster than one budget a day can expire them. Then video uploads no post
        came of """
        with app.app_context():
            expire_relayed_posts()
            evict_old_post_media()
            video_uploads.sweep()   # uploads no post came of, a day past their last part (W2.3 ruling U2)
            log_cron_task_to_db("expire_old_media")

    @app.cli.command("fix_btc_price")
    def fix_btc_price():
        """ Hourly: fix today's bitcoin price, read just after midnight UTC, unless it is fixed already. Until it can
        be read, yesterday's holds (plan 2026-11-15-btc-daily-price.md, B1) """
        with app.app_context():
            fix_today()
            log_cron_task_to_db("fix_btc_price")

    @app.cli.command("evict_onion_media")
    def evict_onion_media():
        """ Keep the onion remote-media cache under the admin's size cap, dropping the least recently used files """
        with app.app_context():
            evict(get_setting('onion_media_cache_bytes', DEFAULT_CACHE_BYTES))
            log_cron_task_to_db("evict_onion_media")

    @app.cli.command("evict_video_copies")
    def evict_video_copies():
        """ Daily: delete the copies of other servers' videos unplayed for VIDEO_COPY_KEEP_DAYS, and the least recently
        played while they pass VIDEO_COPY_CAP_BYTES (spec 2026-12-22-c2s-video-copies-design V6) """
        with app.app_context():
            evict_copies()
            log_cron_task_to_db("evict_video_copies")

    @app.cli.command("error-counts")
    @click.option('--days', default=KEEP_DAYS, show_default=True, help='How many days back to show')
    def error_counts(days):
        """ Print the daily error counts: day, unit, level, count, kind """
        with app.app_context():
            since = utcnow().date() - timedelta(days=days)
            for row in ErrorCount.query.filter(ErrorCount.day >= since).order_by(
                    ErrorCount.day, ErrorCount.unit, ErrorCount.level, ErrorCount.kind):
                click.echo(f'{row.day} {row.unit} {row.level} {row.count} {row.kind}')

    @app.cli.command("check-deliveries")
    @click.option('--report', 'show_report', is_flag=True, help='Also print the window\'s counts per software and '
                                                                 'the most-refused hosts.')
    def check_deliveries(show_report):
        """ Count outbound deliveries and tell the admins when peers refuse them (spec
        2026-12-10-outbound-delivery-alert-design.md) """
        with app.app_context():
            opened, closed = delivery_health.check()
            for scope in opened:
                click.echo(f'Alert raised: {scope}')
            for scope in closed:
                click.echo(f'Alert ended: {scope}')
            if show_report:
                click.echo(delivery_health.report())
            log_cron_task_to_db("check_deliveries")

    @app.cli.command("prune-error-counts")
    def prune_error_counts():
        """ Delete the daily error counts older than 21 days """
        with app.app_context():
            ErrorCount.query.filter(ErrorCount.day < utcnow().date() - timedelta(days=KEEP_DAYS)).delete()
            db.session.commit()
            log_cron_task_to_db("prune_error_counts")

    @app.cli.command("restamp-notifications")
    @click.option('--since-id', type=click.IntRange(min=1), help='The notifications from this id on.')
    @click.option('--since', 'since_time', type=click.DateTime(), help='The notifications written at or after this '
                                                                       'time (UTC).')
    @click.option('--all', 'everything', is_flag=True, help='Every notification.')
    def restamp_notifications_command(since_id, since_time, everything):
        """ Set notification.local_only where the rule says so, a batch at a time; it never clears a stamp. Idempotent. Run once after deploying migration
        c6e2a8f4b1d9, for the notifications code without the stamp wrote during the deploy (follow-up F6) """
        if [since_id is not None, since_time is not None, everything].count(True) != 1:
            raise click.UsageError('Give exactly one of --since-id, --since and --all.')
        with app.app_context():
            click.echo(f'notifications restamped: {restamp_notifications(since_id, since_time)}')

    @app.cli.command("send_missed_notifs")
    def send_missed_notifs():
        with app.app_context():
            session = get_task_session()
            try:
                with patch_db_session(session):
                    site = db.session.get(Site, 1)
                    users_to_notify = User.query.join(Notification, User.id == Notification.user_id).filter(
                        User.ap_id == None,
                        User.verified.is_(True),
                        User.banned.is_(False),
                        User.deleted.is_(False),
                        Notification.created_at > User.last_seen,
                        Notification.read == False,
                        User.email_unread_sent == False,  # they have not been emailed since last activity
                        User.email_unread == True  # they want to be emailed
                    ).all()

                    for user in users_to_notify:
                        notifications = Notification.query.filter(Notification.user_id == user.id, Notification.read == False,
                                                                  Notification.created_at > user.last_seen).all()
                        if notifications:
                            # Also get the top 20 posts since their last login
                            posts = Post.query.join(CommunityMember, Post.community_id == CommunityMember.community_id).filter(
                                CommunityMember.is_banned == False, listable_clause(Post))
                            posts = posts.filter(CommunityMember.user_id == user.id)
                            if user.ignore_bots == 1:
                                posts = posts.filter(Post.from_bot == False)
                            if user.ignore_reposters == 1:
                                posts = posts.filter(Post.from_reposter == False)
                            if user.hide_nsfl == 1:
                                posts = posts.filter(Post.nsfl == False)
                            if user.hide_nsfw == 1:
                                posts = posts.filter(Post.nsfw == False)
                            domains_ids = blocked_domains(user.id)
                            if domains_ids:
                                posts = posts.filter(or_(Post.domain_id.not_in(domains_ids), Post.domain_id == None))
                            community_ids = blocked_communities(user.id)
                            if community_ids:
                                posts = posts.filter(Post.community_id.not_in(community_ids))
                            posts = posts.filter(Post.posted_at > user.last_seen).order_by(desc(Post.score))

                            # Send email! Its links name the domain the user logs in on, and it shows nothing that
                            # domain hides: off the onion, none of the onion's posts or notifications (follow-up F6)
                            with home_storefront(user):
                                notifications = [n for n, hidden in zip(notifications, hidden_notifications(notifications))
                                                 if not hidden]
                                if not notifications:
                                    # nothing to tell this run; not settled, so a visible one before the next login
                                    # still gets its email (N3). Each run's check looks up only the stamped ones.
                                    continue
                                posts = without_local_only(posts, Post, True).limit(20).all()
                                # no token, no link: as unread_notifications.html does
                                unsubscribe = flask.url_for('user.user_email_notifs_unsubscribe', user_id=user.id,
                                                            token=user.verification_token, _external=True) \
                                    if user.verification_token else None
                                custom = overridden('unread_notifications', digest_values(user, notifications, posts),
                                                    unsubscribe, _('Unsubscribe from these emails'))
                                text_body = custom.text_body if custom else \
                                    flask.render_template('email/unread_notifications.txt', user=user,
                                                          notifications=notifications, site=site)
                                html_body = custom.html_body if custom else \
                                    flask.render_template('email/unread_notifications.html', user=user,
                                                          notifications=notifications, posts=posts, site=site)
                            send_email(custom.subject if custom else _('[%(name)s] You have unread notifications', name=brand_name(user)),
                                       sender=from_header(mail_name(user), current_app.config["MAIL_FROM"]),
                                       recipients=[user.email],
                                       text_body=text_body,
                                       html_body=html_body, list_unsubscribe=unsubscribe)
                            user.email_unread_sent = True


                            db.session.commit()

            except Exception:
                session.rollback()
                raise
            finally:
                session.close()

            log_cron_task_to_db("send_missed_notifs")

    @app.cli.command("process_email_bounces")
    def process_email_bounces():
        with app.app_context():
            session = get_task_session()
            try:
                with patch_db_session(session):

                    bounce_host = current_app.config['BOUNCE_HOST']
                    host_type = current_app.config['BOUNCE_HOST_TYPE']
                    inbox_user = current_app.config['BOUNCE_USERNAME']
                    inbox_pass = current_app.config['BOUNCE_PASSWORD']
                    something_deleted = False
                    emails = set()

                    if bounce_host:

                        if host_type.lower() == 'imap':
                            # connect to host using SSL
                            imap = imaplib.IMAP4_SSL(bounce_host, port=993)

                            ## login to server
                            imap.login(inbox_user, inbox_pass)

                            imap.select('Inbox')

                            tmp, data = imap.search(None, 'ALL')
                            rgx = r'[\w\.-]+@[\w\.-]+'

                            for num in data[0].split():
                                tmp, data = imap.fetch(num, '(RFC822)')
                                email_message = email.message_from_bytes(data[0][1])
                                match = []
                                if not isinstance(email_message._payload, str):
                                    if isinstance(email_message._payload[0]._payload, str):
                                        payload = email_message._payload[0]._payload.replace("\n", " ").replace("\r", " ")
                                        match = re.findall(rgx, payload)
                                    elif isinstance(email_message._payload[0]._payload, list):
                                        if isinstance(email_message._payload[0]._payload[0]._payload, str):
                                            payload = email_message._payload[0]._payload[0]._payload.replace("\n", " ").replace("\r", " ")
                                            match = re.findall(rgx, payload)

                                    for m in match:
                                        if current_app.config['SERVER_NAME'] not in m and current_app.config['SERVER_NAME'].upper() not in m:
                                            emails.add(m)
                                            print(str(num) + ' ' + m)

                                imap.store(num, '+FLAGS', '\\Deleted')
                                something_deleted = True

                            if something_deleted:
                                imap.expunge()
                                pass

                            imap.close()

                        elif host_type.lower() == 'pop3':
                            # connect to host
                            pop3 = poplib.POP3(bounce_host, port=110)

                            ## login to server
                            pop3.user(inbox_user)
                            pop3.pass_(inbox_pass)

                            rgx = r'[\w\.-]+@[\w\.-]+'

                            # Get message count
                            tmp = pop3.list()
                            message_ids = [msg.decode().split()[0] for msg in tmp[1]]

                            for msg_id in message_ids:
                                tmp, lines, octets = pop3.retr(msg_id)
                                email_message = email.message_from_bytes(b'\n'.join(lines))
                                match = []
                                if not isinstance(email_message._payload, str):
                                    if isinstance(email_message._payload[0]._payload, str):
                                        payload = email_message._payload[0]._payload.replace("\n", " ").replace("\r", " ")
                                        match = re.findall(rgx, payload)
                                    elif isinstance(email_message._payload[0]._payload, list):
                                        if isinstance(email_message._payload[0]._payload[0]._payload, str):
                                            payload = email_message._payload[0]._payload[0]._payload.replace("\n", " ").replace("\r", " ")
                                            match = re.findall(rgx, payload)

                                    for m in match:
                                        if current_app.config['SERVER_NAME'] not in m and current_app.config['SERVER_NAME'].upper() not in m:
                                            emails.add(m)
                                            print(str(msg_id) + ' ' + m)

                                pop3.dele(msg_id)

                            pop3.quit()

                        # Keep track of how many times email to an account has bounced. Each run counts a bounce until 3 are counted;
                        # the 4th bounce turns off email to them (newsletter and unread-notification digests)
                        # compared case-insensitively, as sign-in looks addresses up; one bounce per address per run
                        for bounced_email in {address.strip().lower() for address in emails}:
                            bounced_accounts = session.query(User).filter(
                                db.func.lower(User.email) == bounced_email).all()
                            for account in bounced_accounts:
                                if account.bounces is None:
                                    account.bounces = 0
                                if account.bounces > 2:
                                    account.newsletter = False
                                    account.email_unread = False
                                else:
                                    account.bounces += 1
                                session.commit()
            except Exception:
                session.rollback()
                raise
            finally:
                session.close()

            log_cron_task_to_db("process_email_bounces")

    @app.cli.command("clean_up_old_activities")
    def clean_up_old_activities():
        with app.app_context():
            session = get_task_session()
            try:
                with patch_db_session(session):
                    db.session.query(ActivityPubLog).filter(ActivityPubLog.created_at < utcnow() - timedelta(days=3)).delete()
                    db.session.commit()
            except Exception:
                session.rollback()
                raise
            finally:
                session.close()

            log_cron_task_to_db("clean_up_old_activities")

    @app.cli.command("detect_vote_manipulation")
    def detect_vote_manipulation():
        with app.app_context():
            print('Getting user ids...')
            all_user_ids = [user.id for user in User.query.filter(User.last_seen > utcnow() - timedelta(days=7))]
            print('Checking...')
            for i, first_user_id in enumerate(all_user_ids):
                current_user_upvoted_posts = ['post/' + str(id) for id in recently_upvoted_posts(first_user_id)]
                current_user_upvoted_replies = ['reply/' + str(id) for id in recently_upvoted_post_replies(first_user_id)]

                current_user_upvotes = set(current_user_upvoted_posts + current_user_upvoted_replies)
                if len(current_user_upvotes) > 12:
                    print(i)
                    for j in range(i + 1, len(all_user_ids)):
                        other_user_id = all_user_ids[j]
                        if jaccard_similarity(current_user_upvotes, other_user_id) >= 95:
                            first_user = db.session.get(User, first_user_id)
                            other_user = db.session.get(User, other_user_id)
                            print(f'{first_user.link()} votes the same as {other_user.link()}')

    @app.cli.command("find-alt-accounts")
    @click.argument('authors_file', default='authors.txt', type=click.Path(exists=True))
    def find_alt_accounts(authors_file):
        """Print same-username accounts on other instances for each author URL in AUTHORS_FILE."""
        with app.app_context():
            authors = []
            with open(authors_file) as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    match = re.match(r'https?://([^/]+)/u/([^/?#\s]+)', line)
                    if match:
                        authors.append((match.group(1).lower(), match.group(2)))
                    else:
                        match = re.match(r'@?([^@\s]+)@([^\s]+)', line)
                        if match:
                            authors.append((match.group(2).lower(), match.group(1)))

            if not authors:
                print('No authors found in', authors_file)
                return

            usernames = list({name.lower() for _, name in authors})
            users = User.query.filter(User.ap_id.isnot(None),
                                      db.func.lower(User.user_name).in_(usernames)).all()
            by_name = defaultdict(list)
            for user in users:
                # ap_profile_id is the full https://server/u/username URL; ap_id is user@server
                by_name[user.user_name.lower()].append(user.ap_profile_id or user.ap_id)

            for home_domain, name in authors:
                alts = []
                for profile_id in sorted(by_name.get(name.lower(), [])):
                    match = re.match(r'https?://([^/]+)/', profile_id)
                    if match:
                        if match.group(1).lower() != home_domain:
                            alts.append(profile_id)
                    elif '@' in profile_id and profile_id.rsplit('@', 1)[1].lower() != home_domain:
                        alts.append(profile_id)
                if alts:
                    print(f'https://{home_domain}/u/{name}')
                    for alt in alts:
                        print(f'  {alt}')

    @app.cli.command("migrate_community_notifs")
    def migrate_community_notifs():
        with app.app_context():
            member_infos = CommunityMember.query.filter(CommunityMember.notify_new_posts == True,
                                                        CommunityMember.is_banned == False).all()
            for member_info in member_infos:
                new_notification = NotificationSubscription(user_id=member_info.user_id,
                                                            entity_id=member_info.community_id,
                                                            type=NOTIF_COMMUNITY)
                db.session.add(new_notification)
            db.session.commit()
            print('Done')

    @app.cli.command("migrate_post_notifs")
    def migrate_post_notifs():
        with app.app_context():
            posts = Post.query.filter(Post.notify_author == True).all()
            for post in posts:
                new_notification = NotificationSubscription(name=shorten_string(_('Replies to my post %(post_title)s',
                                                                                  post_title=post.title)),
                                                            user_id=post.user_id, entity_id=post.id,
                                                            type=NOTIF_POST)
                db.session.add(new_notification)
            db.session.commit()

            post_replies = PostReply.query.filter(PostReply.notify_author == True).all()
            for reply in post_replies:
                new_notification = NotificationSubscription(
                    name=shorten_string(_('Replies to my comment on %(post_title)s',
                                          post_title=post_title_for(reply.post, reply.user_id))),
                    user_id=reply.user_id, entity_id=reply.id,
                    type=NOTIF_REPLY)
                db.session.add(new_notification)
            db.session.commit()

            print('Done')

    @app.cli.command("populate_community_search")
    def populate_community_search():
        with app.app_context():
            # pull down the community.full.json
            print('Pulling in the lemmyverse data ...')
            community_json = None
            try:
                resp = get_request('https://data.lemmyverse.net/data/community.full.json', max_bytes=LEMMYVERSE_MAX_BYTES,
                                   max_seconds=LEMMYVERSE_MAX_SECONDS, retry=True)
                try:
                    if resp.status_code == 200:
                        community_json = resp.json()
                    else:
                        print(f'Could not get lemmyverse data: HTTP {resp.status_code}')
                finally:
                    resp.close()
            except Exception as e:
                print(f'Could not get lemmyverse data: {e}')

            if community_json is None:
                print('Skipping community lists, existing files left unchanged.')
            else:
                # get the banned urls list
                print('Getting the banned domains list ...')
                banned_urls = list(db.session.execute(text('SELECT domain FROM "banned_instances"')).scalars())

                # iterate over the entries and get out the url and the nsfw status in a new list
                print('Generating the communities lists ...')
                all_communities = []
                all_sfw_communities = []
                for c in community_json:
                    # skip if the domain is banned
                    if c['baseurl'] in banned_urls:
                        continue

                    # sort out any that have less than 50 posts
                    elif c['counts']['posts'] < 50:
                        continue

                    # sort out any that do not have greater than 10 active users over the past week
                    elif c['counts']['users_active_week'] < 10:
                        continue

                    if is_bad_name(c['name']):
                        continue

                    # convert the url to server, community
                    server, community = extract_domain_and_actor(c['url'])

                    # if the community is nsfw append to the all_communites only, if sfw, append to both
                    if c['nsfw']:
                        all_communities.append(f'{community}@{server}')
                    else:
                        all_communities.append(f'{community}@{server}')
                        all_sfw_communities.append(f'{community}@{server}')

                # add those lists to dicts
                all_communities_json = {}
                all_sfw_communities_json = {}
                all_communities_json['all_communities'] = all_communities
                all_sfw_communities_json['all_sfw_communities'] = all_sfw_communities

                # write those files to disk as json
                print('Saving the communities lists to app/static/tmp/ ...')
                ensure_directory_exists('app/static/tmp')
                with open('app/static/tmp/all_communities.json', 'w') as acj:
                    json.dump(all_communities_json, acj)

                with open('app/static/tmp/all_sfw_communities.json', 'w') as asfwcj:
                    json.dump(all_sfw_communities_json, asfwcj)

            print('Getting disposable email domain list...')
            try:
                resp = get_request(
                    'https://raw.githubusercontent.com/disposable/disposable-email-domains/master/domains.txt',
                    max_bytes=DOMAIN_LIST_MAX_BYTES, max_seconds=DOMAIN_LIST_MAX_SECONDS, retry=True)
                try:
                    if resp.status_code == 200:
                        ensure_directory_exists('app/static/tmp')
                        with open('app/static/tmp/disposable_domains.txt', 'w') as f:
                            f.write(resp.content.decode('utf-8'))
                    else:
                        print(f'Could not get disposable email domain list: HTTP {resp.status_code}')
                finally:
                    resp.close()
            except Exception as e:
                print(f'Could not get disposable email domain list: {e}')

            print('Done!')

    @app.cli.command("remove-unnecessary-images")
    def remove_unnecessary_images():
        # link posts only need a thumbnail but for a long time we have been generating both a thumbnail and a medium-sized image
        # AS OF JUN 2025 link posts DO need a medium-sized version, as some mobile apps need larger images. DO NOT RUN THIS.
        with app.app_context():
            sql = '''select file_path from "file" as f
                    inner join "post" as p on p.image_id  = f.id
                    where p.type = :type and f.file_path  is not null'''
            files = list(db.session.execute(text(sql), {'type': POST_TYPE_LINK}).scalars())
            s3_files_to_delete = []
            print('Gathering file list...')
            for file in files:
                if file:
                    if file.startswith(f'https://{current_app.config["S3_PUBLIC_URL"]}') and _store_files_in_s3():
                        s3_path = file.replace(f'https://{current_app.config["S3_PUBLIC_URL"]}/', '')
                        s3_files_to_delete.append(s3_path)
                    elif os.path.isfile(file):
                        try:
                            os.unlink(file)
                        except FileNotFoundError:
                            ...
            print(f'Sending list to S3 ({len(s3_files_to_delete)} files to delete)...')
            if len(s3_files_to_delete) > 0:
                boto3_session = boto3.session.Session()
                s3 = boto3_session.client(
                    service_name='s3',
                    region_name=current_app.config['S3_REGION'],
                    endpoint_url=current_app.config['S3_ENDPOINT'],
                    aws_access_key_id=current_app.config['S3_ACCESS_KEY'],
                    aws_secret_access_key=current_app.config['S3_ACCESS_SECRET'],
                )

                # S3 can only process 1000 files per delete operation, so we need to batch
                batch_size = 1000
                total_deleted = 0

                for i in range(0, len(s3_files_to_delete), batch_size):
                    batch = s3_files_to_delete[i:i + batch_size]
                    delete_payload = {
                        'Objects': [{'Key': key} for key in batch],
                        'Quiet': True  # If True, successful deletions are not returned
                    }
                    s3.delete_objects(Bucket=current_app.config['S3_BUCKET'], Delete=delete_payload)
                    total_deleted += len(batch)
                    print(f'Deleted batch {i // batch_size + 1}, progress: {total_deleted}/{len(s3_files_to_delete)} files')

                s3.close()
            print(f'Done, {len(s3_files_to_delete)} files deleted.')

    @app.cli.command("populate_post_reply_for_api")
    def populate_post_reply_for_api():
        with app.app_context():
            sql = '''WITH RECURSIVE reply_path AS (
                        -- Base case: each reply starts with its own ID
                        SELECT
                            id,
                            parent_id,
                            ARRAY[0, id] AS path
                        FROM post_reply
                        WHERE parent_id IS NULL  -- Top-level replies

                        UNION ALL

                        -- Recursive case: build the path from parent replies
                        SELECT
                            pr.id,
                            pr.parent_id,
                            rp.path || pr.id  -- Append current reply ID to the parent's path
                        FROM post_reply pr
                        JOIN reply_path rp ON pr.parent_id = rp.id
                    )
                    UPDATE post_reply
                    SET path = reply_path.path
                    FROM reply_path
                    WHERE post_reply.id = reply_path.id;
                    '''
            db.session.execute(text(sql))
            db.session.commit()

            db.session.execute(text('update post_reply set child_count = 0'))

            sql = '''WITH unnested_paths AS (
                        SELECT
                            UNNEST(path[2:array_length(path, 1) - 1]) AS parent_id  -- Exclude the last element (self)
                        FROM post_reply
                        WHERE array_length(path, 1) > 2  -- Ensure the path contains at least one parent
                    ),
                    child_counts AS (
                        SELECT
                            parent_id,
                            COUNT(*) AS child_count
                        FROM unnested_paths
                        GROUP BY parent_id
                    )
                    UPDATE post_reply
                    SET child_count = COALESCE(child_counts.child_count, 0)
                    FROM child_counts
                    WHERE post_reply.id = child_counts.parent_id;'''
            db.session.execute(text(sql))
            db.session.commit()

            # Postgres arrays count from 1: path[1] is the leading 0, path[2] the top-level reply (new_reply's path[1])
            sql = 'UPDATE post_reply SET root_id = path[2] WHERE path IS NOT NULL;'
            db.session.execute(text(sql))
            db.session.commit()

            print('Done!')

    @app.cli.command("config_check")
    def config_check():
        """Perform basic sanity checks on site configuration."""
        with app.app_context():
            session = get_task_session()
            try:
                with patch_db_session(session):
                    print("PieFed Configuration Check")
                    print("=" * 40)
                    errors = []
                    warnings = []

                    # Check required environment variables and their formats
                    print("\n1. Checking required environment variables...")

                    # Check SERVER_NAME
                    server_name = current_app.config.get('SERVER_NAME')
                    if not server_name or server_name == 'localhost':
                        errors.append("   ❌ SERVER_NAME is not set or using default value")
                    else:
                        # Check for common format issues
                        format_issues = []
                        if server_name.startswith('http://') or server_name.startswith('https://'):
                            format_issues.append("should not include protocol (http:// or https://)")
                        if server_name.endswith('/'):
                            format_issues.append("should not end with trailing slash")
                        if ' ' in server_name:
                            format_issues.append("should not contain spaces")
                        if server_name.startswith("'") and server_name.endswith("'"):
                            format_issues.append("should not be wrapped in quotes")

                        if format_issues:
                            errors.append(f"   ❌ SERVER_NAME format issues: {', '.join(format_issues)}")
                        else:
                            print(f"   ✅ SERVER_NAME is configured: {server_name}")

                    # Check SECRET_KEY
                    secret_key = current_app.config.get('SECRET_KEY')
                    if not secret_key or secret_key == 'you-will-never-guesss' or secret_key == 'change this to random characters':
                        errors.append("   ❌ SECRET_KEY is not set or using default value")
                    elif len(secret_key) < 32:
                        warnings.append("   ⚠️  SECRET_KEY should be at least 32 characters long")
                        print("   ✅ SECRET_KEY is configured (but short)")
                    else:
                        print("   ✅ SECRET_KEY is configured")

                    # Check DATABASE_URL
                    database_url = current_app.config.get('SQLALCHEMY_DATABASE_URI')
                    if not database_url:
                        errors.append("   ❌ DATABASE_URL is not set")
                    elif database_url.startswith('sqlite://'):
                        warnings.append("   ⚠️  Using SQLite database - consider PostgreSQL for production")
                        print("   ✅ DATABASE_URL is configured (SQLite)")
                    elif database_url.startswith('postgresql'):
                        print("   ✅ DATABASE_URL is configured (PostgreSQL)")
                    else:
                        print("   ✅ DATABASE_URL is configured")

                    # Check numeric environment variables
                    print("\n   Checking numeric environment variables...")
                    numeric_vars = {
                        'MAIL_PORT': current_app.config.get('MAIL_PORT'),
                        'DB_POOL_SIZE': current_app.config.get('DB_POOL_SIZE'),
                        'DB_MAX_OVERFLOW': current_app.config.get('DB_MAX_OVERFLOW'),
                    }

                    for var, value in numeric_vars.items():
                        if value is not None:
                            try:
                                int_val = int(value)
                                if var == 'MAIL_PORT' and (int_val < 1 or int_val > 65535):
                                    warnings.append(f"   ⚠️  {var} should be between 1 and 65535")
                                else:
                                    print(f"   ✅ {var} is valid: {int_val}")
                            except (ValueError, TypeError):
                                errors.append(f"   ❌ {var} should be a number, got: {value}")

                    # Check boolean environment variables
                    print("\n   Checking boolean environment variables...")
                    boolean_vars = ['MAIL_USE_TLS', 'SESSION_COOKIE_SECURE', 'SESSION_COOKIE_HTTPONLY']
                    for var in boolean_vars:
                        env_value = os.environ.get(var)
                        if env_value is not None:
                            if env_value.lower() in ['true', 'false', '1', '0', 'yes', 'no']:
                                print(f"   ✅ {var} is valid: {env_value}")
                            else:
                                warnings.append(f"   ⚠️  {var} should be true/false or 1/0, got: {env_value}")

                    # Check URL format variables
                    print("\n   Checking URL format variables...")
                    url_vars = {
                        'CACHE_REDIS_URL': current_app.config.get('CACHE_REDIS_URL'),
                        'CELERY_BROKER_URL': current_app.config.get('CELERY_BROKER_URL'),
                        'SENTRY_DSN': current_app.config.get('SENTRY_DSN'),
                        'S3_ENDPOINT': current_app.config.get('S3_ENDPOINT'),
                        'S3_PUBLIC_URL': current_app.config.get('S3_PUBLIC_URL'),
                    }

                    for var, value in url_vars.items():
                        if value:
                            format_issues = []
                            if var in ['CACHE_REDIS_URL', 'CELERY_BROKER_URL'] and not (value.startswith('redis://') or value.startswith('unix://')):
                                format_issues.append("should start with redis:// or unix://")
                            if var == 'SENTRY_DSN' and not (value.startswith('https://') or value.startswith('http://')):
                                format_issues.append("should start with https:// or http://")
                            if var in ['S3_ENDPOINT'] and not (value.startswith('https://') or value.startswith('http://')):
                                format_issues.append("should start with https:// or http://")
                            if var in ['S3_PUBLIC_URL'] and value.startswith('https://'):
                                format_issues.append("should start with https://")
                            if value.endswith('/') and var in ['S3_ENDPOINT', 'S3_PUBLIC_URL']:
                                format_issues.append("should not end with trailing slash")

                            if format_issues:
                                warnings.append(f"   ⚠️  {var} format issues: {', '.join(format_issues)}")
                            else:
                                print(f"   ✅ {var} format is valid")

                    # Check database connection
                    print("\n2. Checking database connection...")
                    try:
                        db.session.execute(text('SELECT 1'))
                        print("   ✅ Database connection successful")
                    except Exception as e:
                        errors.append(f"   ❌ Database connection failed: {e}")

                    # Check Redis connection
                    print("\n3. Checking Redis connection...")
                    try:
                        redis = get_redis_connection()
                        if redis:
                            redis.ping()
                            print("   ✅ Redis connection successful")
                        else:
                            warnings.append("   ⚠️  Redis connection could not be established")
                    except Exception as e:
                        warnings.append(f"   ⚠️  Redis connection failed: {e}")

                    # Check write access to critical directories
                    print("\n4. Checking directory write permissions...")
                    critical_dirs = [
                        'app/static/tmp',
                        'app/static/media',
                        'logs'
                    ]

                    for dir_path in critical_dirs:
                        try:
                            if not os.path.exists(dir_path):
                                os.makedirs(dir_path, exist_ok=True)

                            # Test write access
                            test_file = os.path.join(dir_path, 'config_check_test.txt')
                            with open(test_file, 'w') as f:
                                f.write('test')
                            os.remove(test_file)
                            print(f"   ✅ {dir_path} is writable")
                        except Exception as e:
                            errors.append(f"   ❌ {dir_path} is not writable: {e}")

                    # Check mail configuration
                    print("\n5. Checking mail configuration...")
                    mail_server = current_app.config.get('MAIL_SERVER')
                    if mail_server:
                        print(f"   ✅ Mail server configured: {mail_server}. Visit /test_email in your browser to test.")
                        mail_from = current_app.config.get('MAIL_FROM')
                        if mail_from:
                            print(f"   ✅ Mail from address: {mail_from}")
                        else:
                            warnings.append("   ⚠️  MAIL_FROM not configured")
                        errors_to = current_app.config.get('ERRORS_TO')
                        if errors_to:
                            print(f"   ✅ Error messages sent to: {errors_to}")
                    else:
                        warnings.append("   ⚠️  Mail server not configured - email functionality will be disabled")

                    # Check cache configuration
                    print("\n6. Checking cache configuration...")
                    cache_type = current_app.config.get('CACHE_TYPE')
                    print(f"   ✅ Cache type: {cache_type}")

                    if cache_type == 'FileSystemCache':
                        cache_dir = current_app.config.get('CACHE_DIR')
                        if cache_dir:
                            try:
                                os.makedirs(cache_dir, exist_ok=True)
                                print(f"   ✅ Cache directory: {cache_dir}")
                            except Exception as e:
                                errors.append(f"   ❌ Cache directory not accessible: {e}")

                    # Check S3 configuration (if used)
                    print("\n7. Checking S3 configuration...")
                    s3_bucket = current_app.config.get('S3_BUCKET')
                    if s3_bucket:
                        s3_required = ['S3_REGION', 'S3_ENDPOINT', 'S3_ACCESS_KEY', 'S3_ACCESS_SECRET', 'S3_PUBLIC_URL']
                        s3_missing = []
                        for var in s3_required:
                            if not current_app.config.get(var):
                                s3_missing.append(var)

                        if s3_missing:
                            warnings.append(f"   ⚠️  S3 partially configured, missing: {', '.join(s3_missing)}")
                        else:
                            print("   ✅ S3 configuration appears complete")
                    else:
                        print("   ℹ️  S3 not configured (local file storage will be used)")

                    # Check ActivityPub configuration
                    print("\n8. Checking ActivityPub configuration...")
                    server_name = current_app.config.get('SERVER_NAME')
                    if server_name and server_name != 'localhost' and '127.0.0.1' not in server_name:
                        print(f"   ✅ Server name configured for federation: {server_name}")

                        # Check if we have a site with keys
                        site = Site.query.first()
                        if site and site.private_key and site.public_key:
                            print("   ✅ Site ActivityPub keys are configured")
                        else:
                            warnings.append("   ⚠️  Site ActivityPub keys not found - run 'flask init-db' if this is a new installation")
                    else:
                        warnings.append("   ⚠️  SERVER_NAME not properly configured for federation")

                    admin = db.session.get(User, 1)
                    if admin and admin.private_key and admin.public_key:
                        print("   ✅ Admin user configured")
                    else:
                        warnings.append("   ⚠️  Admin user not found - run 'flask init-db' if this is a new installation")

                    # Check migration system
                    print("\n9. Checking database migration system...")
                    try:
                        inspector = db.inspect(db.engine)
                        if 'alembic_version' in inspector.get_table_names():
                            print("   ✅ Database migration system is initialized")
                        else:
                            errors.append("   ❌ alembic_version table not found")
                    except Exception as e:
                        errors.append(f"   ❌ Error checking database migration system: {e}")

                    # Summary
                    print("\n" + "=" * 40)
                    print("CONFIGURATION CHECK SUMMARY")
                    print("=" * 40)

                    if not errors and not warnings:
                        print("✅ All checks passed! Your PieFed configuration looks good.")
                    else:
                        if errors:
                            print(f"❌ {len(errors)} error(s) found:")
                            for error in errors:
                                print(error)

                        if warnings:
                            print(f"\n⚠️  {len(warnings)} warning(s) found:")
                            for warning in warnings:
                                print(warning)

                        if errors:
                            print("\n❌ Configuration has critical issues that need to be resolved.")
                            exit(1)
                        else:
                            print("\n⚠️  Configuration has warnings but should work.")

                    print("\nFor more information, see the installation documentation.")
            except Exception:
                session.rollback()
                raise
            finally:
                session.close()

    @app.cli.command("voting_clusters")
    @click.option("--days", default=30, help="Size of the window to analyse.")
    @click.option("--cap", default=25,
                  help="Ignore items with more voters than this. Two people both upvoting a "
                       "2000-vote front page post means nothing; both upvoting a 3-vote comment "
                       "means a lot. Also the main cost control.")
    @click.option("--min-shared", default=10, help="Ignore pairs sharing fewer items than this.")
    @click.option("--min-communities", default=2,
                  help="Ignore pairs whose shared items sit in fewer communities than this, "
                       "which drops people who simply read the same thread.")
    @click.option("--min-logp", default=20.0, help="Edge strength, as -log10 of the chance overlap.")
    @click.option("--min-clique", default=4, help="Smallest group to report.")
    @click.option("--top", default=25, help="How many groups to print.")
    @click.option("--min-inward", default=0.25,
                  help="Treat a group as a boost ring when the typical member aims at least "
                       "this share of its own voting at the rest of the group.")
    @click.option("--min-promoted", default=10,
                  help="Votes the beneficiary must receive from the group before we will "
                       "characterise it at all. Guards against verdicts drawn from a "
                       "handful of votes.")
    @click.option("--min-hub-share", default=0.4,
                  help="Share of internal votes landing on one account for the group to be "
                       "described as a boost ring rather than mutual boosting. Affects "
                       "wording and ordering only, not whether a group is reported.")
    @click.option("--overlap", default=0.7,
                  help="Hide a group when this share of its members already appeared in a "
                       "higher-ranked one. Clique enumeration emits many near-duplicates of "
                       "the same ring.")
    @click.option("--all", "show_all", is_flag=True,
                  help="Also show groups with no clear beneficiary - usually friends who "
                       "read the same communities. Off by default because they outnumber "
                       "the real findings by roughly twenty to one.")
    @click.option("--min-vote-only-containment", default=0.5,
                  help="Report a group whose members have never posted or commented when their "
                       "overlap is at least this share of the smallest account's voting. Such "
                       "accounts have no content to vote on each other with, so the inward "
                       "test can never flag them.")
    @click.option("--sync-minutes", default=15,
                  help="Describe a group as voting together in real time when the median gap "
                       "between members' votes on the same item is under this. Affects wording "
                       "only.")
    @click.option("--burst-hours", default=48,
                  help="Burst search: only compare accounts from the same instance first seen "
                       "within this many hours of each other.")
    @click.option("--min-vote-only", default=3,
                  help="Smallest group of vote-only accounts to report, from either route. "
                       "Can be below --min-clique: a tight core inside a larger clique counts.")
    @click.option("--burst-min-shared", default=5,
                  help="Burst search: ignore pairs sharing fewer items than this.")
    @click.option("--burst-min-logp", default=10.0,
                  help="Burst search: edge strength, as -log10 of the chance overlap. Lower than "
                       "--min-logp because throwaway accounts cast few votes.")
    @click.option("--no-bursts", is_flag=True, help="Skip the burst search (it takes about a minute).")
    def voting_clusters(days, cap, min_shared, min_communities, min_logp, min_clique, top,
                        min_inward, min_promoted, min_hub_share, overlap, show_all,
                        min_vote_only_containment, sync_minutes, burst_hours, min_vote_only,
                        burst_min_shared, burst_min_logp, no_bursts):
        """Find groups of accounts that vote on the same content far more than chance allows.

        The admin dashboard only catches manipulation that is blatant on its own terms - one
        account hammering one target, or a username reused across servers. This catches the
        case neither of those can: a group whose members each look unremarkable in isolation.
        The known Vegan_Joe farm had focus values of 0.11-0.54 per account and was invisible to
        every per-account heuristic, but its eight members form a perfect clique in this report.

        Stage 1, FIND PAIRS. Only items with few voters count (--cap): two people both
        upvoting a 2000-vote front page post means nothing, both upvoting a 3-vote comment
        means a lot. Each pair is scored against a popularity-corrected null - if an account
        picked items in proportion to how popular they are, how much overlap would we expect?
        Overlap far above that expectation (--min-logp) becomes an edge.

        Stage 2, FIND GROUPS. Maximal cliques of those edges, because a farm is a clique
        sitting inside an ordinary topical community. Connected components just percolate into
        one giant blob - 11k accounts at any useful threshold - and modularity clustering
        returns the topic rather than the farm.

        Stage 3, WORK OUT WHAT THEY DO. Cliques alone say a group is coordinated, not what it
        is up to, so every group is described by where its votes go. The deciding
        number is the inward share: how much of a typical member's own voting is aimed at the
        rest of the group (median, so the beneficiary - who votes outward like anyone else -
        does not drag it down). Above --min-inward the group is reported; below it they are
        people who happen to read the same things, hidden unless you pass --all.

        The inward test has a blind spot: accounts that never post or comment have nothing
        to vote on each other with, so their inward share is always 0. So within every
        non-ring clique, the members with no content whose pairwise overlap clears
        --min-vote-only-containment are reported as a vote-only group (--min-vote-only or
        more), described by whose content they push up and down. The core is judged on its
        own because one loosely attached member would otherwise drag the clique's weakest
        link below the bar. The kid_gojira accounts - namesakes on several servers, no
        content, voting on the same comments minutes apart - were a clique this test used
        to hide.

        Every group also gets a timing figure: the median gap between members' votes on the
        same item. Real coordination tends to be minutes; people reading the same thread
        are usually hours apart.

        SECOND WAY IN, BURSTS. Throwaway farms never reach Stage 2: each account casts ~20
        votes, mostly on popular items, so --cap, --min-shared and --min-communities filter
        out every pair. A separate search picks candidates by who they are rather than what
        they voted on - accounts from the same instance, first seen within --burst-hours of
        each other, that have never posted or commented - then compares them on all items,
        popular ones included, against the same popularity-weighted null. Connected groups
        of --min-vote-only or more are reported as vote-only groups. This is what catches a
        lemmy.cafe-style farm: 55 random-name accounts created in batches.

        Stage 4, MERGE AND DESCRIBE. One dense blob yields dozens of near-identical cliques,
        so everything pointing at the same beneficiary is merged into a single finding and
        re-described from the union. Each group is then reported as one of two shapes, which
        --min-hub-share distinguishes for wording and ordering only:

        \b
          boost ring      - internal votes funnel to one account (vegan_joe: 106 of 118)
          mutual boosting - members boost each other reciprocally, no dominant recipient
                            (RustyShackleford's nine accounts, four already banned)

        Caveats worth keeping in mind. A group all on one server is often just that server's
        regulars, and is flagged as such. The null ignores subscriptions, so accounts that
        follow the same communities look more alike than they should. And this only sees votes
        that reached this instance, which for remote accounts is not all of them.

        """
        sql = sql_file('voting_clusters')
        print('This report is to *suggest* accounts to investigate further and should not be used as the final or only basis for a moderation decision.')
        print(f"scanning {days} days (items with <= {cap} voters) ...", flush=True)
        rows = db.session.execute(text(sql), {'days': days, 'cap': cap,
                                              'min_shared': min_shared,
                                              'min_communities': min_communities}).all()
        edges = {}
        adj = defaultdict(set)
        if rows:
            universe = rows[0].universe
            print(f"{len(rows):,} candidate pairs over {universe:,} votes on low-traffic items")
            for r in rows:
                # Expected overlap if each account picked items in proportion to their
                # popularity. Symmetrised over the two directions.
                mu = (r.n2 * float(r.s1) + r.n1 * float(r.s2)) / (2.0 * universe)
                strength = poisson_tail_log10(r.shared, mu)
                if strength < min_logp:
                    continue
                # Containment: the overlap as a share of the SMALLER account's own
                # activity. Without this the ranking fills up with the instance's
                # heaviest voters, who overlap in absolute terms simply because they
                # all read /new, and real farms sink hundreds of places.
                containment = r.shared / max(1, min(r.n1, r.n2))
                edges[(r.u1, r.u2)] = {'shared': r.shared, 'communities': r.communities,
                                       'strength': strength, 'containment': containment}
                adj[r.u1].add(r.u2)
                adj[r.u2].add(r.u1)
            print(f"{len(edges):,} edges at -log10(p) >= {min_logp}")
        else:
            print("no candidate pairs")

        cliques = maximal_cliques(adj, min_clique) if edges else []
        print(f"{len(cliques):,} groups of >= {min_clique} accounts")

        def edge(u, v):
            return edges.get((u, v)) or edges[(v, u)]

        groups = []
        for members in cliques:
            pair_data = [edge(u, v) for i, u in enumerate(members) for v in members[i + 1:]
                         if (u, v) in edges or (v, u) in edges]
            groups.append({
                'members': members,
                'source': 'clique',
                'containment': min(d['containment'] for d in pair_data),
                'strength': min(d['strength'] for d in pair_data),
                'communities': min(d['communities'] for d in pair_data),
                'shared': max(d['shared'] for d in pair_data),
            })

        # SECOND WAY IN. Throwaway accounts never survive the pair query above, so look
        # for them by who they are - new, silent, from the same instance at the same time -
        # and only then by what they voted on.
        burst_groups = []
        if not no_bursts:
            print(f"looking for bursts of new accounts that never post or comment (same instance, "
                  f"first seen within {burst_hours}h of each other) ...", flush=True)
            burst_rows = db.session.execute(text(sql_file('account_bursts')),
                                            {'days': days, 'burst_hours': burst_hours,
                                             'burst_min_shared': burst_min_shared}).all()
            burst_edges = {}
            burst_adj = defaultdict(set)
            for r in burst_rows:
                mu = (r.n2 * float(r.s1) + r.n1 * float(r.s2)) / (2.0 * r.universe)
                strength = poisson_tail_log10(r.shared, mu)
                containment = r.shared / max(1, min(r.n1, r.n2))
                if strength < burst_min_logp or containment < min_vote_only_containment:
                    continue
                burst_edges[(r.u1, r.u2)] = {'shared': r.shared, 'strength': strength,
                                             'containment': containment}
                burst_adj[r.u1].add(r.u2)
                burst_adj[r.u2].add(r.u1)
            # Connected components rather than cliques: a throwaway that cast six votes
            # cannot overlap strongly with every sibling, but it is still part of the batch.
            # The same-instance, same-time restriction keeps components from percolating.
            for members in connected_components(burst_adj):
                if len(members) < min_vote_only:
                    continue
                pair_data = [d for (u, v), d in burst_edges.items() if u in members]
                burst_groups.append({
                    'members': sorted(members),
                    'source': 'burst',
                    'containment': median(d['containment'] for d in pair_data),
                    'strength': min(d['strength'] for d in pair_data),
                    'communities': None,
                    'shared': max(d['shared'] for d in pair_data),
                })
            print(f"{len(burst_groups):,} bursts of >= {min_vote_only} silent accounts voting together")

        if not groups and not burst_groups:
            return
        ids = sorted({u for group in groups + burst_groups for u in group['members']})

        # The clique statistics say a group is coordinated but not what it is
        # DOING, which is the tell. To find out, pull every
        # vote these accounts cast so each group can be assessed:
        # who they boost, and whether they boost each other.
        votes_by_member = defaultdict(list)
        for row in db.session.execute(text("""
                SELECT user_id, post_id * 2 AS item, author_id, effect, created_at
                FROM post_vote
                WHERE created_at >= NOW() - make_interval(days => :days)
                  AND effect <> 0 AND author_id IS NOT NULL AND user_id = ANY(:ids)
                UNION ALL
                SELECT user_id, post_reply_id * 2 + 1, author_id, effect, created_at
                FROM post_reply_vote
                WHERE created_at >= NOW() - make_interval(days => :days)
                  AND effect <> 0 AND author_id IS NOT NULL AND user_id = ANY(:ids)
                """), {'days': days, 'ids': ids}).all():
            votes_by_member[row.user_id].append((row.item, row.author_id, row.effect,
                                                 row.created_at))

        # Posts + comments ever made, so groups of vote-only accounts can be recognised.
        content = defaultdict(int)
        for row in db.session.execute(text("""
                SELECT user_id, COUNT(*) AS n FROM post WHERE user_id = ANY(:ids) GROUP BY user_id
                UNION ALL
                SELECT user_id, COUNT(*) FROM post_reply WHERE user_id = ANY(:ids) GROUP BY user_id
                """), {'ids': ids}).all():
            content[row.user_id] += row.n

        def describe(members):
            """Who does this set of accounts vote for, and how inward-facing is it?"""
            members = set(members)
            internal = defaultdict(lambda: [0, 0])          # (voter, author) -> [up, down]
            upvoters_of_item = defaultdict(set)             # item -> members who upvoted it
            item_author = {}
            for u in members:
                for item, author, effect, _voted_at in votes_by_member.get(u, ()):
                    if author in members and author != u:
                        internal[(u, author)][0 if effect > 0 else 1] += 1
                    if effect > 0:
                        upvoters_of_item[item].add(u)
                        item_author[item] = author
            co_authors = Counter(item_author[i] for i, us in upvoters_of_item.items()
                                 if len(us) >= 2)
            # Does the group exist to promote somebody, or do its members just
            # read the same things? Judge this on where the votes GO, not on
            # which items happen to overlap: in a group of eight, "two of them
            # upvoted it" is a low bar that incidental overlap on outside
            # content easily clears, which is how the Vegan_Joe ring - where
            # seven of eight accounts point 14-16 upvotes at the same member -
            # initially got classified as friends.
            cast_inside = defaultdict(int)
            received_inside = defaultdict(int)
            for (voter, author), (ups, downs) in internal.items():
                cast_inside[voter] += ups + downs
                received_inside[author] += ups + downs
            # Share of each member's own voting that is aimed at the group. An
            # alt spends most of its life on the account it exists to boost; a
            # real person spends most of theirs elsewhere. Take the median so
            # the beneficiary - who votes outward like anyone else - does not
            # drag an otherwise inward-facing group down.
            shares = [cast_inside.get(u, 0) / max(1, len(votes_by_member.get(u, ())))
                      for u in members]
            top_recv = max(received_inside, key=received_inside.get) if received_inside else None
            return {
                'members': sorted(members),
                'internal': sorted(internal.items(), key=lambda kv: -sum(kv[1]))[:8],
                'internal_total': sum(sum(v) for v in internal.values()),
                'co_authors': co_authors,
                'total_co': sum(co_authors.values()),
                'contentless': all(content.get(u, 0) == 0 for u in members),
                'inward': median(shares) if shares else 0.0,
                'beneficiary': top_recv,
                'ben_votes': received_inside[top_recv] if top_recv else 0,
                # Share of the group's internal votes going to one member. A
                # hub-and-spoke ring is near 1.0; a dense community spreads its
                # internal votes around and sits far lower.
                'hub_share': (received_inside[top_recv] / sum(received_inside.values())
                              if top_recv else 0.0),
            }

        def vote_pattern(members):
            """Downvote targets and timing. Only needed for groups that get printed, and
            costly to build for thousands of cliques, so kept out of describe()."""
            members = set(members)
            downvoters_of_item = defaultdict(set)           # item -> members who downvoted it
            vote_times = defaultdict(list)                  # (item, up?) -> when members voted
            item_author = {}
            for u in members:
                for item, author, effect, voted_at in votes_by_member.get(u, ()):
                    vote_times[(item, effect > 0)].append(voted_at)
                    if effect < 0:
                        downvoters_of_item[item].add(u)
                        item_author[item] = author
            down_authors = Counter(item_author[i] for i, us in downvoters_of_item.items()
                                   if len(us) >= 2)
            # How far apart in time do members vote the same way on the same item? An operator
            # cycling through logins, or a script, lands minutes apart; people who merely read
            # the same thread are typically hours apart.
            spreads = [(max(ts) - min(ts)).total_seconds() / 60
                       for ts in vote_times.values() if len(ts) >= 2]
            return {
                'down_authors': down_authors,
                'total_down': sum(down_authors.values()),
                'sync_minutes': median(spreads) if spreads else None,
                'sync_items': len(spreads),
            }

        for group in groups + burst_groups:
            group.update(describe(group['members']))
            group['is_ring'] = group['inward'] >= min_inward and group['ben_votes'] >= min_promoted
            group['is_voteonly'] = False

        # Accounts with no content can't vote on each other, so the inward test is blind
        # to them. Strong overlap among silent accounts is a finding in its own right.
        # Judge it on the core, not the whole clique: one loosely attached heavy voter in a
        # clique drags its weakest-link containment down and would hide a tight farm (the
        # kid_gojira accounts overlap 64-83%, but share a clique with a lurker at 10%).
        voteonly = []
        for group in groups:
            if group['is_ring']:
                continue
            silent = [u for u in group['members'] if content.get(u, 0) == 0]
            strong = defaultdict(set)
            for i, u in enumerate(silent):
                for v in silent[i + 1:]:
                    d = edges.get((u, v)) or edges.get((v, u))
                    if d and d['containment'] >= min_vote_only_containment:
                        strong[u].add(v)
                        strong[v].add(u)
            for core in connected_components(strong):
                if len(core) < min_vote_only:
                    continue
                pair_data = [edge(u, v) for u in core for v in strong[u] if u < v]
                entry = describe(core)
                entry.update({
                    'members': sorted(core),
                    'source': 'clique',
                    'is_ring': False,
                    'is_voteonly': True,
                    'containment': min(d['containment'] for d in pair_data),
                    'strength': min(d['strength'] for d in pair_data),
                    'communities': min(d['communities'] for d in pair_data),
                    'shared': max(d['shared'] for d in pair_data),
                })
                voteonly.append(entry)
                group['has_voteonly_core'] = True
        # Burst groups are silent by construction and their edges already passed the
        # containment bar; anything that somehow became a ring is handled with the rings.
        for group in burst_groups:
            group['is_voteonly'] = not group['is_ring'] and group['contentless']
            if group['is_voteonly']:
                voteonly.append(group)

        rings = [group for group in groups + burst_groups if group['is_ring']]
        print(f"{len(rings):,} of them concentrate on one account and {len(voteonly):,} are "
              f"vote-only accounts; the rest look like people who read the same things")

        # Clique enumeration emits many overlapping cliques out of one dense
        # blob, so the same ring otherwise gets reported again and again under
        # slightly different membership. Everything pointing at the same
        # beneficiary is one finding - merge them and re-describe the union.
        merged, by_beneficiary = [], defaultdict(list)
        for ring in rings:
            by_beneficiary[ring['beneficiary']].append(ring)
        for beneficiary, gs in by_beneficiary.items():
            union = set().union(*(group['members'] for group in gs))
            entry = describe(union)
            # Re-test after merging: a hub that looked dominant inside one small
            # clique can turn out to receive a minority of the merged group's
            # internal votes, which means it is a community, not a ring.
            entry.update({
                'is_ring': (entry['inward'] >= min_inward
                            and entry['ben_votes'] >= min_promoted),
                'merged_from': len(gs),
                # cohesion stats describe a clique, so quote the best constituent
                'containment': max(group['containment'] for group in gs),
                'strength': max(group['strength'] for group in gs),
                'communities': max(group['communities'] for group in gs),
                'shared': max(group['shared'] for group in gs),
            })
            merged.append(entry)
        collapsed = len(rings) - len(merged)
        if collapsed > 0:
            print(f"merged {collapsed:,} overlapping groups into the ones below "
                  f"(same beneficiary)")
        demoted = [group for group in merged if not group['is_ring']]
        merged = [group for group in merged if group['is_ring']]
        if demoted:
            print(f"{len(demoted):,} looked like rings per-clique but spread their votes much "
                  f"more widely once merged - treating those as communities")
        # Hub-and-spoke rings first: they are the least ambiguous. Mesh rings,
        # where members boost each other reciprocally, follow.
        merged.sort(key=lambda group: (-group['hub_share'], -group['inward'], -group['ben_votes']))

        # Vote-only groups have no beneficiary to merge on, so merge any that share a member -
        # overlapping cliques from one farm, or a clique and a burst describing the same
        # accounts - and re-describe the union.
        voteonly_merged = []
        pending = list(voteonly)
        while pending:
            cluster = [pending.pop(0)]
            ms = set(cluster[0]['members'])
            grew = True
            while grew:
                grew = False
                for group in list(pending):
                    # At least half of the group must already be in the cluster. Merging on
                    # any shared member lets one well-connected account chain unrelated
                    # groups into a blob.
                    if len(ms & set(group['members'])) * 2 >= len(group['members']):
                        cluster.append(group)
                        ms |= set(group['members'])
                        pending.remove(group)
                        grew = True
            entry = describe(ms)
            communities = [group['communities'] for group in cluster if group['communities'] is not None]
            entry.update({
                'is_ring': False,
                'is_voteonly': True,
                'merged_from': len(cluster),
                'source': ('burst' if all(group['source'] == 'burst' for group in cluster) else
                           'mixed' if any(group['source'] == 'burst' for group in cluster) else
                           'clique'),
                'containment': max(group['containment'] for group in cluster),
                'strength': max(group['strength'] for group in cluster),
                'communities': max(communities) if communities else None,
                'shared': max(group['shared'] for group in cluster),
            })
            voteonly_merged.append(entry)
        # Biggest first; among equals, the most tightly overlapping.
        voteonly_merged.sort(key=lambda group: (-len(group['members']), -group['containment']))

        kept = merged[:top]
        kept += voteonly_merged[:max(0, top - len(kept))]
        if show_all:
            # Non-rings stay as individual cliques; suppress near-duplicates so a
            # single blob does not fill the page.
            others = sorted([group for group in groups
                             if not group['is_ring'] and not group.get('has_voteonly_core')]
                            + demoted,
                            key=lambda group: (-group['containment'], -len(group['members'])))
            shown_sets = [set(group['members']) for group in kept]
            for group in others:
                if len(kept) >= top:
                    break
                ms = set(group['members'])
                if any(len(ms & prev) / len(ms) >= overlap for prev in shown_sets):
                    continue
                group.setdefault('merged_from', 1)
                kept.append(group)
                shown_sets.append(ms)
        for group in kept:
            group.update(vote_pattern(group['members']))
        reports = [(group, group['internal'], group['co_authors']) for group in kept]

        # one label lookup covering members and the authors they promote
        label_ids = set(ids)
        for group, _internal, co_authors in reports:
            label_ids.update(a for a, _ in co_authors.most_common(4))
            label_ids.update(a for a, _ in group['down_authors'].most_common(4))
        info = {}
        for row in db.session.execute(text(
                'SELECT id, COALESCE(ap_id, user_name) AS label, ap_id IS NULL AS is_local, '
                'created::date AS created, banned FROM "user" WHERE id = ANY(:ids)'),
                {'ids': sorted(label_ids)}).all():
            info[row.id] = row

        def label(uid):
            row = info.get(uid)
            if row is None:
                return f'user {uid}'
            return f'{row.label} (LOCAL)' if row.is_local else str(row.label)

        for i, (group, internal, co_authors) in enumerate(reports, 1):
            members = sorted(group['members'], key=label)
            instances = {'(local)' if info[u].is_local else str(info[u].label).split('@')[-1]
                         for u in members if u in info}
            merged_note = (f" (merged from {group['merged_from']} overlapping groups)"
                           if group.get('merged_from', 1) > 1 else "")
            print(f"\n=== group {i}: {len(members)} accounts{merged_note} ===")

            total_co = group['total_co']
            if group.get('is_voteonly'):
                # Checked first: these accounts never vote on each other, so the
                # "too few internal votes" branch below would otherwise swallow them.
                print("    Looks like vote-only accounts working together - none of them has "
                      "ever posted or commented, but they keep voting the same way on the same "
                      "content. Judge them by whose content they push up and down (below).")
            elif group['ben_votes'] < min_promoted:
                # A "60% of their votes go to X" verdict off five items is noise
                # dressed as a finding. Say nothing rather than overclaim.
                print(f"    They only cast {group['ben_votes']} votes on each other - too little "
                      f"to say what they are doing.")
            elif group['is_ring'] and group['hub_share'] < min_hub_share:
                print(f"    Looks like a mutual boosting group - its members upvote each "
                      f"other rather than funnelling to one account "
                      f"({group['internal_total']} votes cast within the group, top recipient "
                      f"{label(group['beneficiary'])} on {group['hub_share'] * 100:.0f}%), and the "
                      f"typical member aims {group['inward'] * 100:.0f}% of all its voting at "
                      f"the group.")
            elif group['is_ring']:
                top_author = group['beneficiary']
                inside = ' (one of the group)' if top_author in group['members'] else ''
                print(f"    Looks like a boost ring for {label(top_author)}{inside}: "
                      f"it received {group['ben_votes']} of the {group['internal_total']} votes this "
                      f"group cast on its own members ({group['hub_share'] * 100:.0f}%), and the "
                      f"typical member aims {group['inward'] * 100:.0f}% of all its voting at "
                      f"the group.")
            else:
                print(f"    Probably not a ring - the typical member aims only "
                      f"{group['inward'] * 100:.0f}% of its voting at the group, so they look like "
                      f"people who read the same things.")
            if group['communities'] is not None:
                print(f"    Overlap is {group['containment'] * 100:.0f}% of the smallest account's "
                      f"voting, up to {group['shared']} shared items, spread over at least "
                      f"{group['communities']} communities "
                      f"(weakest link -log10(p)={group['strength']:.0f}).")
            else:
                print(f"    Overlap is {group['containment'] * 100:.0f}% of the typical pair's "
                      f"smaller account's voting, up to {group['shared']} shared items, popular "
                      f"items included (weakest link -log10(p)={group['strength']:.0f}).")
            if group['sync_minutes'] is not None:
                sync = group['sync_minutes']
                gap = (f"{sync * 60:.0f} seconds" if sync < 1 else
                       f"{sync:.0f} minutes" if sync < 120 else f"{sync / 60:.0f} hours")
                tempo = (" - voting together in real time" if sync <= sync_minutes else "")
                print(f"    When two or more of them voted the same way on an item, the votes "
                      f"landed a median of {gap} apart{tempo} ({group['sync_items']} items).")
            if group.get('source') == 'burst':
                print(f"    Found by the burst search: all on {', '.join(sorted(instances))}, "
                      f"each first seen within {burst_hours}h of another member.")
            elif group.get('source') == 'mixed':
                print("    Some of these accounts were found by the burst search (new, silent, "
                      "first seen together on one instance).")
            elif len(instances) == 1:
                print("    NOTE: all on one server - could just be that server's regulars.")

            print("    Accounts:")
            for u in members:
                row = info.get(u)
                if row is None:
                    continue
                print(f"      {label(u):46} joined {row.created}"
                      f"{'  BANNED' if row.banned else ''}")

            if internal:
                print("    Votes they cast on each other:")
                for (voter, author), (ups, downs) in internal:
                    detail = f"{ups} up" + (f", {downs} down" if downs else "")
                    print(f"      {label(voter):30} -> {label(author):30} {detail}")

            if co_authors:
                print("    Whose content two or more of them upvoted:")
                for author, n in co_authors.most_common(4):
                    print(f"      {label(author):46} {n} items")
                rest = total_co - sum(n for _, n in co_authors.most_common(4))
                if rest > 0:
                    print(f"      {'everyone else combined':46} {rest} items")

            down_authors = group['down_authors']
            if down_authors:
                print("    Whose content two or more of them downvoted:")
                for author, n in down_authors.most_common(4):
                    print(f"      {label(author):46} {n} items")
                rest = group['total_down'] - sum(n for _, n in down_authors.most_common(4))
                if rest > 0:
                    print(f"      {'everyone else combined':46} {rest} items")

    @app.cli.command("audit-cross-host-actors")
    def audit_cross_host_actors():
        """Report User, Community and Feed rows whose ap_profile_id host disagrees with ap_domain, and local ones with
        a URL on no domain of ours.

        Read-only: issues no UPDATE, DELETE or migration. See
        find_cross_host_actors and find_unhosted_local_actors for what each reports and why.
        """
        with app.app_context():
            session = get_task_session()
            try:
                with patch_db_session(session):
                    mismatches = find_cross_host_actors(session)
                    unhosted = find_unhosted_local_actors(session)
            finally:
                session.close()

            if not mismatches and not unhosted:
                print("No cross-host actor rows found.")
                return
            if mismatches:
                print(f"{len(mismatches)} row(s) with a profile host that disagrees with ap_domain:")
                for model_name, row_id, ap_profile_id, ap_domain in mismatches:
                    print(f"  {model_name} id={row_id}: ap_profile_id={ap_profile_id!r} ap_domain={ap_domain!r}")
            if unhosted:
                print(f"{len(unhosted)} local row(s) with a URL on no domain of ours:")
                for model_name, row_id, column, value in unhosted:
                    print(f"  {model_name} id={row_id}: {column}={value!r}")


def poisson_tail_log10(k, mu):
    """-log10 of the chance that Poisson(mu) reaches k or more."""
    if mu <= 0:
        return 1e4
    log_first = -mu + k * math.log(mu) - math.lgamma(k + 1)
    total, term = 1.0, 1.0
    for j in range(1, 64):
        term *= mu / (k + j)
        total += term
        if term < 1e-12 * total:
            break
    return -(log_first + math.log(total)) / math.log(10)


def connected_components(adj):
    """Connected components of an undirected graph given as {node: set(neighbours)}."""
    seen, components = set(), []
    for start in adj:
        if start in seen:
            continue
        component, stack = set(), [start]
        while stack:
            node = stack.pop()
            if node in component:
                continue
            component.add(node)
            stack.extend(adj[node] - component)
        seen |= component
        components.append(component)
    return components


def maximal_cliques(adj, min_size):
    """Maximal cliques of at least min_size, via Bron-Kerbosch with pivoting."""
    found = []

    def expand(r, p, x):
        if not p and not x:
            if len(r) >= min_size:
                found.append(sorted(r))
            return
        pivot = max(p | x, key=lambda v: len(adj[v] & p))
        for v in list(p - adj[pivot]):
            expand(r | {v}, p & adj[v], x & adj[v])
            p.discard(v)
            x.add(v)

    limit = sys.getrecursionlimit()
    sys.setrecursionlimit(max(limit, 10000))
    try:
        expand(set(), set(adj), set())
    finally:
        sys.setrecursionlimit(limit)
    return found


def find_cross_host_actors(session=None):
    """Report User, Community and Feed rows whose ap_profile_id host disagrees with ap_domain.

    Read-only: this only queries and returns a list; it issues no UPDATE,
    DELETE or migration. Task 3 closed the gate in actor_json_to_model that
    let a cooperating peer mint a row whose ap_profile_id host differs from
    both the host PieFed fetched from and the row's own ap_domain. Closing
    the gate stops new ones; this is how an existing database is checked for
    rows that predate it.

    Uses host_of -- the same host-extraction function actor_json_to_model's
    gate uses -- so a row the gate would now reject is a row this reports.
    Comparing on the same function is what rules out the audit and the gate
    disagreeing about what a host is; there is no separate SQL host
    extraction here for that reason.

    A row is skipped, not reported, when ap_profile_id or ap_domain is NULL:
    both columns are nullable, and a local row (one never fetched from a
    remote peer) carries neither -- create_new_user and the local-community
    path in community/routes.py leave ap_profile_id and ap_domain unset. A
    NULL cannot disagree with anything; reporting one would be a false
    positive; a local user reported as a cross-host actor would make the
    report useless.

    ap_domain is compared case-insensitively. actor_json_to_model always
    lowercases ap_profile_id, and its User branch used to store ap_domain as
    the `server` argument it was given, unlowered (D25, since fixed). User
    rows created before that fix can still have an ap_domain differing from
    ap_profile_id's host only in case, which is not a cross-host mismatch;
    folding case in this comparison keeps them from being reported as false
    positives.

    Returns a list of (model_name, row_id, ap_profile_id, ap_domain) tuples,
    ordered by table (User, Community, Feed) then primary key.
    """
    session = session or db.session
    mismatches = []
    for model in (User, Community, Feed):
        rows = (
            session.query(model)
            .filter(model.ap_profile_id.isnot(None), model.ap_domain.isnot(None))
            .order_by(model.id)
            .all()
        )
        for row in rows:
            profile_host = host_of(row.ap_profile_id)
            domain = row.ap_domain.lower()
            if profile_host != domain:
                mismatches.append((model.__name__, row.id, row.ap_profile_id, row.ap_domain))
    return mismatches


LOCAL_ACTOR_URL_COLUMNS = ('ap_profile_id', 'ap_public_url', 'ap_inbox_url')


def find_unhosted_local_actors(session=None):
    """Report local User, Community and Feed rows (no `ap_id`) with an ActivityPub URL that no domain of ours serves.

    Read-only. find_cross_host_actors skips local rows, which carry no ap_domain, so it cannot see this: an account
    made while SERVER_NAME was a test address keeps that address in its URLs after a rename, and every peer refuses
    what it sends (its activity ids are built on the current domain, its actor is not). A NULL column names nothing
    and is not reported; a row never set up (no URLs yet) has none.

    Returns (model_name, row_id, column, value) tuples, ordered by table (User, Community, Feed), primary key and
    column (LOCAL_ACTOR_URL_COLUMNS)."""
    session = session or db.session
    found = []
    for model in (User, Community, Feed):
        for row in session.query(model).filter(model.ap_id.is_(None)).order_by(model.id):
            for column in LOCAL_ACTOR_URL_COLUMNS:
                value = getattr(row, column)
                if value is not None and not is_hosted_uri(value):
                    found.append((model.__name__, row.id, column, value))
    return found


def parse_communities(interests_source, segment):
    lines = interests_source.split("\n")
    include_in_output = False
    output = []

    for line in lines:
        line = line.strip()
        if line == segment:
            include_in_output = True
            continue
        elif line == '':
            include_in_output = False
        if include_in_output:
            output.append(line)

    return "\n".join(output)


def actor_id_to_ap_id(actor_id) -> str:
    # turn a string like https://example.com/u/username into username@example.com
    url = furl(actor_id)
    segments = [segment for segment in url.path.segments if segment]   # a Path, not a str; a trailing '/' is ''
    return f'{segments[-1]}@{url.host}'


def strip_tracking(url):
    if url is None or url == '':
        return ''

    try:
        f = furl(url)
    except ValueError:
        # A feed's item link furl cannot read ('https://[x') has no query furl can strip. It used to raise out of
        # the import loop, outside its per-item handling, and stop the whole feed every run; make_post decides it.
        return url

    tracking_prefixes = (
        "utm_",
        "at_",
        "traffic_source"
    )

    for key in list(f.args):
        if key.startswith(tracking_prefixes):
            del f.args[key]

    return f.url
