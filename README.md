# MyFedi

**Take your feed back.**

MyFedi is a fediverse server for communities, microblogs and video in one account, built on
[PieFed](https://codeberg.org/rimu/pyfedi) and written in Python with Flask. You're the member, not the product.

- **More than forums.** Three modes in one account: Community (Reddit-style threads), Microblog (a Mastodon-style
  timeline) and Tube (video, with smaller copies and HLS). Direct messages with pictures, polls, content warnings,
  followers-only posts and live feeds.
- **Members use their own apps.** Mastodon, Lemmy (Jerboa), PeerTube and Pixelfed apps talk to a MyFedi server
  directly, and gpodder clients sync podcasts.
- **Some posts never leave home.** A microblog post can be "Private: this server only", never sent to other servers
  and seen only by people signed in there. Local-only and private communities are never federated, and a domain can
  require login to read at all.
- **No ads, no trackers of ours.** No ad or analytics script in the templates or JavaScript, and no CDN or web-font
  loads.
- **No engagement algorithm.** Members pick the sort (Hot, Top, New, Active, Scaled and more), and Hot is one formula
  for everyone, not a per-person feed.
- **Many domains, one server.** Each hosted domain has its own name, branding, theme and settings, and inherits the
  default domain's wherever it leaves one blank.
- **A modern interface** beside the classic one, with themes each domain can copy and edit.
- **Payments** through Stripe, PayPal or your own BTCPay Server, for memberships and donations.
- **AGPL-3.0**, like PieFed.

## How it relates to PieFed

MyFedi is a fork of PieFed and federates with Lemmy, Mbin, Mastodon, PieFed and the rest of the fediverse. It tracks
PieFed's releases and merges each one after review. Every change ships with tests, and CI refuses a push that adds a
line or branch no test runs. [docs/CHANGES-since-v1.9.6.md](docs/CHANGES-since-v1.9.6.md) records everything the fork
changes, what each upstream merge brought and what it left out. PieFed's maintainers are not responsible for this
fork: please don't take MyFedi questions or bug reports to them.

## Running it

- [INSTALL.md](INSTALL.md) or [INSTALL-docker.md](INSTALL-docker.md) to set up a server.
- [docs/CHANGES-since-v1.9.6.md](docs/CHANGES-since-v1.9.6.md) §2 for upgrade notes: migrations, configuration and
  behaviour changes.

## For developers

- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md), [docs/KEY_TERMS.md](docs/KEY_TERMS.md) and `docs/developer_docs/`
  explain how the code fits together; [FEDERATION.md](FEDERATION.md) covers what goes over the wire.
- API documentation: with `SERVE_API_DOCS` set, a server describes its API at `/api/alpha/swagger`.
- `./scripts/run_tests.sh` runs the test suite in disposable containers ([tests/README.md](tests/README.md)).
- PieFed's [codebase screencast](https://join.piefed.social/2024/01/22/an-introduction-to-the-piefed-codebase/) and
  [entity relationship diagram](https://join.piefed.social/wp-content/uploads/2024/02/PieFed-entity-relationships.png)
  still describe the foundations.

## License

GNU Affero General Public License v3.0: see [LICENSE](LICENSE). MyFedi is a trade name of Signal First
Communications, LLC. PieFed is the work of its own authors.
