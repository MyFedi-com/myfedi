"""LD-signature forgeries (upstream v1.9.4's tests, kept to what this branch's verifier does).

PyLD drops a statement whose subject or object IRI holds whitespace, and a property the context does not define, so a
forged document can hash to the same graph as a victim's genuine signed activity. `test_forged_graph_equals_signed_graph`
shows that; every forgery must be refused, which app.activitypub.signature.check_ld_coverage does: it refuses a document
with anything in it the signature does not cover. (Upstream rebuilds the document from the signed graph instead.)

Nothing here reaches the network: the contexts are served by a static document loader.
"""

import copy

import pytest
from flask import Flask
from pyld import jsonld

from app.activitypub.signature import (
    LDSignature,
    RsaKeys,
    VerificationError,
)

AS_URL = "https://www.w3.org/ns/activitystreams"
SEC_V1_URL = "https://w3id.org/security/v1"
AS = "https://www.w3.org/ns/activitystreams#"

# Minimal local stand-ins for the remote contexts, served by the static
# document loader below so the tests never touch the network.
AS_CONTEXT = {
    "@context": {
        "id": "@id",
        "type": "@type",
        "Create": AS + "Create",
        "Note": AS + "Note",
        "Delete": AS + "Delete",
        "Follow": AS + "Follow",
        "Like": AS + "Like",
        "Block": AS + "Block",
        "Undo": AS + "Undo",
        "Announce": AS + "Announce",
        "actor": {"@id": AS + "actor", "@type": "@id"},
        "object": {"@id": AS + "object", "@type": "@id"},
        "generator": AS + "generator",
        "instrument": AS + "instrument",
        "content": AS + "content",
        "summary": AS + "summary",
        "sensitive": AS + "sensitive",
        "inReplyTo": {"@id": AS + "inReplyTo", "@type": "@id"},
        "attributedTo": {"@id": AS + "attributedTo", "@type": "@id"},
        "published": AS + "published",
        "to": {"@id": AS + "to", "@type": "@id"},
        "cc": {"@id": AS + "cc", "@type": "@id"},
    }
}

SEC_CONTEXT = {
    "@context": {
        "sec": "https://w3id.org/security#",
        "signature": {"@id": "sec:signature", "@type": "@id"},
        "signatureValue": "sec:signatureValue",
        "creator": {"@id": "sec:creator", "@type": "@id"},
        "created": "sec:created",
        "expires": "sec:expires",
        "RsaSignature2017": "sec:RsaSignature2017",
    }
}

VICTIM = "https://victim.example/users/alice"
KEY_ID = VICTIM + "#main-key"
ACTIVITY_ID = VICTIM + "/statuses/1/activity"
OBJECT_ID = VICTIM + "/statuses/1"


def _static_document_loader(url, options):
    if url == AS_URL:
        document = AS_CONTEXT
    elif url == SEC_V1_URL:
        document = SEC_CONTEXT
    else:
        raise jsonld.JsonLdError("test loader", "loading document failed", "loading document failed")
    return {"contextUrl": None, "documentUrl": url, "document": document}


@pytest.fixture(autouse=True)
def hermetic_jsonld():
    """Serve contexts locally so canonicalisation never hits the network."""
    previous = jsonld.get_document_loader()
    jsonld.set_document_loader(_static_document_loader)
    yield
    jsonld.set_document_loader(previous)


@pytest.fixture(autouse=True)
def flask_app_context():
    """Bare app context for the current_app lookup in @context validation.

    is_invalid_get_request_uri is @cache.memoize'd, so the cache extension
    must be initialised too; SimpleCache keeps it in-memory and offline.
    """
    from app import cache

    app = Flask("signature-test")
    app.config["CACHE_TYPE"] = "SimpleCache"
    cache.init_app(app)
    with app.app_context():
        yield


@pytest.fixture(scope="module")
def keypair():
    """(private_pem, public_pem) of the victim."""
    return RsaKeys.generate_keypair()


def genuine_activity():
    """A genuine Create by the victim, shaped like a relayed Mastodon activity."""
    return {
        "@context": [AS_URL, SEC_V1_URL, {"sensitive": AS + "sensitive"}],   # as Mastodon names it
        "id": ACTIVITY_ID,
        "type": "Create",
        "actor": VICTIM,
        "published": "2026-11-21T06:50:38Z",
        "to": [AS + "Public"],
        "cc": [VICTIM + "/followers"],
        "object": {
            "id": OBJECT_ID,
            "type": "Note",
            "attributedTo": VICTIM,
            "content": "<p>genuine post by alice</p>",
            "summary": "CW: lab",
            "sensitive": True,
            "published": "2026-11-21T06:50:38Z",
        },
    }


def signed_activity(keypair):
    doc = genuine_activity()
    doc["signature"] = LDSignature.create_signature(doc, keypair[0], KEY_ID)
    return doc


def forged_space_id_activity(signed):
    """Forgery form 1 (report case std-B-O1-space / ext-D-create-space).

    The outer forged activity's ids end in a space, so PyLD silently drops
    every statement about it; the victim's genuine signed activity is nested
    under "generator" and is the only graph that survives canonicalisation.
    """
    genuine = {k: v for k, v in signed.items() if k not in ("@context", "signature")}
    return {
        "@context": [AS_URL, SEC_V1_URL, {"sensitive": AS + "sensitive"}],   # as Mastodon names it
        "id": VICTIM + "/statuses/999/activity ",  # trailing space
        "type": "Create",
        "actor": VICTIM,
        "published": "2026-11-21T07:00:00Z",
        "object": {
            "id": VICTIM + "/statuses/999 ",  # trailing space
            "type": "Note",
            "attributedTo": VICTIM,
            "content": "<p>FORGED: alice never wrote this</p>",
        },
        "generator": genuine,
        "signature": copy.deepcopy(signed["signature"]),
    }


def forged_schemeless_id_activity(signed):
    """Forgery form 1 with scheme-less ids instead of trailing spaces."""
    forged = forged_space_id_activity(signed)
    forged["id"] = forged["id"].strip().replace("https://", "")
    forged["object"]["id"] = forged["object"]["id"].strip().replace("https://", "")
    return forged


def forged_dropped_subtree_activity(signed):
    """Forgery form 2 (report cases ext-X-hide-cw-space / ext-X-hide-reply-space).

    The signed graph is kept identical, but in the raw JSON the object's
    summary/sensitive live only in a second description of the same node,
    nested under a statement whose object IRI is invalid (trailing space)
    and therefore dropped.  PieFed reads the first description of the
    object, so the content warning / sensitive flag (or inReplyTo) is lost.
    """
    return {
        "@context": [AS_URL, SEC_V1_URL, {"sensitive": AS + "sensitive"}],   # as Mastodon names it
        "id": ACTIVITY_ID,
        "type": "Create",
        "actor": VICTIM,
        "published": "2026-11-21T06:50:38Z",
        "to": [AS + "Public"],
        "cc": [VICTIM + "/followers"],
        "object": {
            "id": OBJECT_ID,
            "type": "Note",
            "attributedTo": VICTIM,
            "content": "<p>genuine post by alice</p>",
            "published": "2026-11-21T06:50:38Z",
            # summary / sensitive deliberately absent from this description ...
            "instrument": [
                {
                    "id": OBJECT_ID + "#hidden-o ",  # invalid IRI: statement dropped
                    "generator": {  # ... but this node survives canonicalisation
                        "id": OBJECT_ID,
                        "summary": "CW: lab",
                        "sensitive": True,
                    },
                }
            ],
        },
        "signature": copy.deepcopy(signed["signature"]),
    }


def verify(doc, public_pem):
    # verify_signature pops "signature" out of the dict it is given, so always hand it a copy
    return LDSignature.verify_signature(copy.deepcopy(doc), public_pem)


# ---------------------------------------------------------------------------
# LDSignature: controls (must pass before AND after a fix)
# ---------------------------------------------------------------------------

def test_ld_honest_activity_verifies(keypair):
    signed = signed_activity(keypair)
    assert verify(signed, keypair[1]) is None


def test_ld_tampered_content_is_rejected(keypair):
    signed = signed_activity(keypair)
    signed["object"]["content"] = "<p>tampered</p>"
    with pytest.raises(VerificationError):
        verify(signed, keypair[1])


def test_ld_wrong_key_is_rejected(keypair):
    signed = signed_activity(keypair)
    _, other_pub = RsaKeys.generate_keypair()
    with pytest.raises(VerificationError):
        verify(signed, other_pub)


def test_ld_caret_id_control_is_rejected(keypair):
    # '^' in an id is not whitespace: the statement survives, the hash
    # changes, so this forgery is already rejected today (lab control).
    signed = signed_activity(keypair)
    forged = forged_space_id_activity(signed)
    forged["id"] = forged["id"].replace(" ", "^")
    forged["object"]["id"] = forged["object"]["id"].replace(" ", "^")
    with pytest.raises(VerificationError):
        verify(forged, keypair[1])


def test_forged_graph_equals_signed_graph(keypair):
    # Documents the mechanism: the canonical hash of the forged document
    # is IDENTICAL to the victim's genuine signed activity, which is why
    # the victim's signature verifies the forgery on vulnerable code.
    signed = signed_activity(keypair)
    forged = forged_space_id_activity(signed)
    genuine_doc = {k: v for k, v in signed.items() if k != "signature"}
    forged_doc = {k: v for k, v in forged.items() if k != "signature"}
    assert LDSignature.normalized_hash(forged_doc) == LDSignature.normalized_hash(genuine_doc)


# ---------------------------------------------------------------------------
# LDSignature: the forgeries (must be REJECTED; on vulnerable code these
# tests FAIL because verify_signature accepts the forged documents)
# ---------------------------------------------------------------------------

def test_ld_forged_activity_with_whitespace_ids_is_rejected(keypair):
    signed = signed_activity(keypair)
    forged = forged_space_id_activity(signed)
    with pytest.raises(VerificationError):
        verify(forged, keypair[1])


def test_ld_forged_activity_with_schemeless_ids_is_rejected(keypair):
    signed = signed_activity(keypair)
    forged = forged_schemeless_id_activity(signed)
    with pytest.raises(VerificationError):
        verify(forged, keypair[1])


def test_ld_dropped_subtree_hides_cw_is_rejected(keypair):
    signed = signed_activity(keypair)
    forged = forged_dropped_subtree_activity(signed)
    with pytest.raises(VerificationError):
        verify(forged, keypair[1])


def test_ld_forged_activity_with_internal_space_id_is_rejected(keypair):
    # whitespace anywhere in an id (not just at the ends) makes PyLD silently
    # drop the statements; the fix removes all whitespace from ids, so this
    # forgery is rejected too
    signed = signed_activity(keypair)
    forged = forged_space_id_activity(signed)
    forged["id"] = VICTIM + "/statuses/9 99/activity"
    forged["object"]["id"] = VICTIM + "/statuses/9 99"
    with pytest.raises(VerificationError):
        verify(forged, keypair[1])


def test_ld_content_whitespace_is_preserved(keypair):
    # the fix must normalise only id/@id values, never content strings: an
    # honest document whose content has leading/trailing whitespace must
    # still verify against its signature
    doc = genuine_activity()
    doc["object"]["content"] = "  padded content  "
    doc["signature"] = LDSignature.create_signature(doc, keypair[0], KEY_ID)
    assert verify(doc, keypair[1]) is None


# ---------------------------------------------------------------------------
# LDSignature: expires (a genuine expiring signature: tests/test_ld_signature_mastodon.py)
# ---------------------------------------------------------------------------

def test_ld_expires_is_covered_by_the_signature_hash(keypair):
    # adding "expires" to a signature block that was signed WITHOUT it must
    # break the hash -- otherwise an attacker could extend any old signature
    doc = genuine_activity()
    doc["signature"] = LDSignature.create_signature(doc, keypair[0], KEY_ID)
    doc["signature"]["expires"] = "2030-01-01T00:00:00Z"
    with pytest.raises(VerificationError):
        verify(doc, keypair[1])
