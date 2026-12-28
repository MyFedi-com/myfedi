"""Design-token sets with their versions and assets, and uploaded custom themes."""
from __future__ import annotations

from sqlalchemy import text, Index, func
from sqlalchemy.dialects.postgresql import JSONB

from app.clock import utcnow
from app.extensions import db


class TokenSet(db.Model):
    """A design token set of the modern UI: a domain's (owner_id its instance row), a local community's, a profile's or
    a user's own.

    `published` is the set as validated JSON (None while only a draft exists), and `version` rises with every change.
    Both the row and the version are in the stylesheet's URL (`cache_key`). `draft` is checked for types and bounds but
    not yet contrast. TokenSetVersion keeps the last published versions for rollback.
    """
    __tablename__ = 'token_set'
    __table_args__ = (db.UniqueConstraint('owner_kind', 'owner_id', name='uq_token_set_owner'),)
    id = db.Column(db.Integer, primary_key=True)
    owner_kind = db.Column(db.String(10), nullable=False)   # domain, community, profile, user (app.tokens.KINDS)
    owner_id = db.Column(db.Integer, nullable=False)
    published = db.Column(JSONB)
    version = db.Column(db.Integer, nullable=False, default=1, server_default='1')
    updated_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    draft = db.Column(JSONB)
    draft_updated_at = db.Column(db.DateTime)
    published_by_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='SET NULL'))

    @property
    def cache_key(self) -> str:
        """The `v` of the stylesheet's URL, cached for good. The id is in it because a set removed and made again is a new
        row that counts its versions from 1 again."""
        return f'{self.id}-{self.version}'


class TokenAsset(db.Model):
    """A font or image a token set's owner uploaded, checked and re-encoded by app.tokens.assets. Served only at
    /tokens/assets/<id>, with the owner's visibility, and removed with the owner."""
    __tablename__ = 'token_asset'
    __table_args__ = (db.Index('ix_token_asset_owner', 'owner_kind', 'owner_id'),)
    id = db.Column(db.Integer, primary_key=True)
    owner_kind = db.Column(db.String(10), nullable=False)
    owner_id = db.Column(db.Integer, nullable=False)
    kind = db.Column(db.String(8), nullable=False)   # font, image
    name = db.Column(db.String(100), nullable=False)
    path = db.Column(db.String(255), nullable=False)
    mime_type = db.Column(db.String(40), nullable=False)
    size = db.Column(db.Integer, nullable=False)
    digest = db.Column(db.String(64), nullable=False)
    width = db.Column(db.Integer)
    height = db.Column(db.Integer)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)


class MergedViewTheme(db.Model):
    """Which theme a merged community page shows: per domain (its instance row) and name (`plain_names.name_key`), a
    member community's, or none. No row: the representative's."""
    __tablename__ = 'merged_view_theme'
    __table_args__ = (db.UniqueConstraint('instance_id', 'name_key', name='uq_merged_view_theme'),)
    id = db.Column(db.Integer, primary_key=True)
    instance_id = db.Column(db.Integer, nullable=False)
    name_key = db.Column(db.String(255), nullable=False)
    community_id = db.Column(db.Integer, db.ForeignKey('community.id', ondelete='CASCADE'))
    shows_none = db.Column(db.Boolean, nullable=False, default=False, server_default='false')


class TokenSetVersion(db.Model):
    """A published version of a token set, kept for rollback (the last HISTORY_KEPT)."""
    __tablename__ = 'token_set_version'
    __table_args__ = (db.UniqueConstraint('token_set_id', 'version', name='uq_token_set_version'),)
    id = db.Column(db.Integer, primary_key=True)
    token_set_id = db.Column(db.Integer, db.ForeignKey('token_set.id', ondelete='CASCADE'), nullable=False)
    version = db.Column(db.Integer, nullable=False)
    data = db.Column(JSONB, nullable=False)
    published_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    published_by_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='SET NULL'))
    published_by = db.relationship('User', foreign_keys=[published_by_id])


class CustomTheme(db.Model):
    """A theme a domain's theme holders made by copying another: CSS plus uploaded files. Theme columns name it
    `custom:<id>` (app.custom_themes). It counts only on its own domain. The code_ columns hold the last render that
    failed in its code and was rendered again without it (app.theme_code.last_failure)."""
    __tablename__ = 'custom_theme'
    __table_args__ = (
        Index('ix_custom_theme_domain_name', 'site_domain_id', func.lower(text('name')), unique=True),
    )
    id = db.Column(db.Integer, primary_key=True)
    site_domain_id = db.Column(db.Integer, db.ForeignKey('site_domain.id', name='fk_custom_theme_site_domain_id',
                                                         ondelete='CASCADE'), nullable=False, index=True)
    name = db.Column(db.String(100), nullable=False)
    base_theme = db.Column(db.String(20), nullable=False)   # the shipped theme whose templates and scripts.js render
    css = db.Column(db.Text, nullable=False, default='', server_default='')
    retired = db.Column(db.Boolean, nullable=False, default=False, server_default='false')   # offered in no picker
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    updated_by = db.Column(db.Integer, db.ForeignKey('user.id', name='fk_custom_theme_updated_by', ondelete='SET NULL'))
    files = db.relationship('CustomThemeFile', backref='theme', cascade='all, delete-orphan', passive_deletes=True,
                            order_by='CustomThemeFile.filename')
    # Theme code: only holders of `manage theme code` set `script` and `templates`.
    script = db.Column(db.Text)   # the theme's scripts.js; None: its base theme's
    code_failed_template = db.Column(db.String(255))
    code_failure = db.Column(db.Text)
    code_failed_at = db.Column(db.DateTime)
    templates = db.relationship('CustomThemeTemplate', backref='theme', cascade='all, delete-orphan',
                                passive_deletes=True, order_by='CustomThemeTemplate.name')


class CustomThemeTemplate(db.Model):
    """A custom theme's override of the app template `name`, loaded from here by app.theme_code's loader."""
    __tablename__ = 'custom_theme_template'
    __table_args__ = (db.UniqueConstraint('custom_theme_id', 'name', name='uq_custom_theme_template_name'),)
    id = db.Column(db.Integer, primary_key=True)
    custom_theme_id = db.Column(db.Integer, db.ForeignKey('custom_theme.id', name='fk_custom_theme_template_theme_id',
                                                          ondelete='CASCADE'), nullable=False, index=True)
    name = db.Column(db.String(255), nullable=False)
    source = db.Column(db.Text, nullable=False, default='')
    updated_at = db.Column(db.DateTime, nullable=False, default=utcnow)


class CustomThemeFile(db.Model):
    """An image or font a custom theme's CSS names as `url(files/<filename>)`; stored at `path`."""
    __tablename__ = 'custom_theme_file'
    __table_args__ = (db.UniqueConstraint('custom_theme_id', 'filename', name='uq_custom_theme_file_name'),)
    id = db.Column(db.Integer, primary_key=True)
    custom_theme_id = db.Column(db.Integer, db.ForeignKey('custom_theme.id', name='fk_custom_theme_file_theme_id',
                                                          ondelete='CASCADE'), nullable=False, index=True)
    filename = db.Column(db.String(100), nullable=False)
    path = db.Column(db.String(255), nullable=False)
    mime_type = db.Column(db.String(64), nullable=False)
    size = db.Column(db.Integer, nullable=False)
