"""
LDAP utilities for user synchronization
"""
from __future__ import annotations

import logging
from typing import Optional

from flask import current_app
from ldap3 import Server, Connection, ALL, SUBTREE, MODIFY_REPLACE
from ldap3.core.exceptions import LDAPException
from ldap3.utils.conv import escape_filter_chars
from ldap3.utils.dn import escape_rdn

logger = logging.getLogger(__name__)


def _bind_user(dn: str, password: str) -> Optional[Connection]:
    """
    Create and return a bound LDAP connection using configuration from Flask app.
    Returns None if LDAP is not configured, the bind is refused or the connection fails.
    """
    conn, bound = _bind_for_login(dn, password)
    if conn is not None and not bound:
        conn.unbind()
        return None
    return conn


def _bind_for_login(dn: str, password: str) -> tuple[Optional[Connection], bool]:
    """An LDAP connection and whether its bind worked. A bind refused for its credentials still answers its
    connection (`bound` False), so a login can make the same round trips either way (`login_with_ldap`). None, and
    no connection, when LDAP is not configured, for an empty password, or on a connection error."""
    if not current_app.config.get('LDAP_SERVER'):
        logger.info("LDAP_SERVER not configured, skipping LDAP operations")
        return None, False

    # A simple bind with an empty password is an unauthenticated bind, which RFC 4513 has a server treat as anonymous,
    # and an anonymous bind succeeds: any name would log in with ''. Refused here, where every caller passes through.
    if not password or not password.strip():
        logger.error("refusing an LDAP bind with an empty password")
        return None, False

    try:
        server = Server(
            current_app.config['LDAP_SERVER'],
            port=current_app.config.get('LDAP_PORT', 389),
            use_ssl=current_app.config.get('LDAP_USE_SSL', False),
            get_info=ALL
        )
        # Nothing is sent while the connection is made: a simple bind carries the password in the clear, so with
        # LDAP_USE_TLS the StartTLS goes first and the bind only on the encrypted connection.
        conn = Connection(server, user=dn, password=password, auto_bind=False)
        if current_app.config.get('LDAP_USE_TLS', False):
            try:
                if not conn.start_tls():  # ldap3 can answer False rather than raise: still in the clear
                    raise LDAPException(f"StartTLS failed: {conn.result}")
            except Exception:
                conn.unbind()  # no bind was made and none will be
                raise
        bound = bool(conn.bind())
        if not bound:
            logger.error(f"LDAP bind failed: {conn.result}")
        return conn, bound

    except LDAPException as e:
        logger.error(f"LDAP connection error: {e}")
        return None, False
    except Exception as e:
        logger.error(f"Unexpected error connecting to LDAP: {e}")
        return None, False


def sync_user_to_ldap(username: str, email: str, password: Optional[str]) -> bool:
    """
    Synchronize user data to LDAP server.

    Args:
        username: User's username
        email: User's email address
        password: User's plain text password (optional)

    Returns:
        bool: True if sync was successful or skipped, False if failed
    """
    if not current_app.config.get('LDAP_WRITE_ENABLE'):
        logger.info("LDAP_WRITE_ENABLE set to false, skipping LDAP writing operations")
        return True

    username = username.lower()

    conn = _bind_user(current_app.config.get('LDAP_WRITE_BIND_DN'), current_app.config.get('LDAP_WRITE_BIND_PASSWORD'))
    if not conn:
        return True

    try:
        base_dn = current_app.config.get('LDAP_BASE_DN', '')
        # Escaped in both places: a name carrying filter syntax would widen the search and choose the DN of the entry
        # created below.
        user_filter = current_app.config.get('LDAP_WRITE_USER_FILTER', '(uid={username})').format(
            username=escape_filter_chars(username))

        username_attr = current_app.config.get('LDAP_WRITE_ATTR_USERNAME', 'uid')
        email_attr = current_app.config.get('LDAP_WRITE_ATTR_EMAIL', 'mail')
        password_attr = current_app.config.get('LDAP_WRITE_ATTR_PASSWORD', 'userPassword')

        # Search for existing user
        conn.search(
            search_base=base_dn,
            search_filter=user_filter,
            search_scope=SUBTREE,
            attributes=[username_attr, email_attr]
        )

        if conn.entries:
            # User exists, update their attributes
            user_dn = conn.entries[0].entry_dn
            changes = {}

            # Update email if different
            current_email = getattr(conn.entries[0], email_attr, None)
            if current_email != email:
                changes[email_attr] = [(MODIFY_REPLACE, [email])]

            # Update password if given (assume it's hashed appropriately by LDAP server)
            if password and password.strip():
                changes[password_attr] = [(MODIFY_REPLACE, [password])]

            if changes:
                success = conn.modify(user_dn, changes)
                if success:
                    logger.info(f"Successfully updated LDAP user {username}")
                    return True
                else:
                    logger.error(f"Failed to update LDAP user {username}: {conn.result}")
                    return False
            else:
                logger.info(f"No changes needed for LDAP user {username}")
                return True
        else:
            # Skip if no password provided
            if not password or not password.strip():
                logger.info(f"No password provided for user {username}, couldn't create user")
                return True

            # User doesn't exist, create new entry
            user_dn = f"{username_attr}={escape_rdn(username)},{base_dn}"
            attributes = {
                username_attr: username,
                email_attr: email,
                password_attr: password,
                'cn': username,  # Common name (required)
                'sn': username,  # Surname (required for inetOrgPerson)
                'objectClass': ['inetOrgPerson']
            }

            success = conn.add(user_dn, attributes=attributes)
            if success:
                logger.info(f"Successfully created LDAP user {username}")
                return True
            else:
                logger.error(f"Failed to create LDAP user {username}: {conn.result}")
                return False

    except LDAPException as e:
        logger.error(f"LDAP error syncing user {username}: {e}")
        return False
    except Exception as e:
        logger.error(f"Unexpected error syncing user {username} to LDAP: {e}")
        return False
    finally:
        if conn:
            conn.unbind()


def login_with_ldap(user_name: str, password: str) -> str | bool:
    if not current_app.config.get('LDAP_READ_ENABLE'):
        logger.info("LDAP_READ_ENABLE set to false, skipping LDAP reading operations")
        return False

    base_dn = current_app.config.get('LDAP_BASE_DN', '')
    user_name_attr = current_app.config.get('LDAP_READ_ATTR_USERNAME', 'uid')

    # The name is whatever was typed into the login form, so it is escaped for the DN here and for the search filter
    # below. Otherwise `*` matches every entry, and the account would be made around the first one's address, and a ','
    # chooses the subtree the bind is tried against.
    full_dn = f"{user_name_attr}={escape_rdn(user_name)},{base_dn}"

    conn, bound = _bind_for_login(full_dn, password)
    if not conn:
        return False

    # The search runs whether or not the bind worked, on the same connection (anonymous after a failed bind), and a
    # failed bind's results are thrown away: a right and a wrong password then cost the same round trips, so timing does
    # not tell them apart.
    try:
        user_filter = current_app.config.get('LDAP_READ_USER_FILTER', '(uid={username})').format(
            username=escape_filter_chars(user_name))
        email_attr = current_app.config.get('LDAP_READ_ATTR_EMAIL', 'mail')

        conn.search(
            search_base=base_dn,
            search_filter=user_filter,
            search_scope=SUBTREE,
            attributes=[email_attr]
        )

        if not bound:
            return False

        if conn.entries:
            email = getattr(conn.entries[0], email_attr)
            return email.value

        return False

    except LDAPException as e:
        logger.error(f"LDAP error logging user {user_name} in: {e}")
        return False
    except Exception as e:
        logger.error(f"Unexpected error logging user {user_name} in with LDAP: {e}")
        return False
    finally:
        if conn:
            conn.unbind()


def test_ldap_connection() -> bool:
    """
    Test LDAP connection and return True if successful.
    """
    conn = _bind_user(
        current_app.config.get('LDAP_WRITE_BIND_DN'),
        current_app.config.get('LDAP_WRITE_BIND_PASSWORD')
    )
    if conn:
        conn.unbind()
        return True
    return False
