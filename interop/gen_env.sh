#!/usr/bin/env bash
# Generates the stack's gitignored env files with fresh secrets: interop/.env.interop (shared), .env.pixelfed and
# .env.loops. run.sh runs it before every start. Safe to repeat: it keeps the secrets there are, since the stack's
# volumes were made with them, and adds only the ones an older file lacks.
set -euo pipefail
cd "$(dirname "$0")"
# python3, not openssl: the remote podman host interop/run_remote.sh uses has no openssl
# N random bytes, in hex.
hex() { python3 -c 'import secrets, sys; print(secrets.token_hex(int(sys.argv[1])))' "$1"; }
# N random bytes, in base64.
b64() { python3 -c 'import base64, secrets, sys; print(base64.b64encode(secrets.token_bytes(int(sys.argv[1]))).decode())' "$1"; }
if [ ! -f .env.interop ]; then
cat > .env.interop <<EOT
# PieFed
SERVER_NAME=piefed.test
SECRET_KEY=$(hex 32)
CACHE_TYPE=RedisCache
CACHE_REDIS_URL=redis://piefed-redis:6379/0
CELERY_BROKER_URL=redis://piefed-redis:6379/1
ENABLE_ALPHA_API=true
ALLOWED_PRIVATE_NETWORKS=10.90.0.0/16
# Mastodon
LOCAL_DOMAIN=mastodon.test
RAILS_ENV=production
DB_HOST=mastodon-db
DB_USER=mastodon
DB_PASS=mastodon
DB_NAME=mastodon
REDIS_HOST=mastodon-redis
SECRET_KEY_BASE=$(hex 64)
OTP_SECRET=$(hex 64)
ACTIVE_RECORD_ENCRYPTION_DETERMINISTIC_KEY=$(hex 16)
ACTIVE_RECORD_ENCRYPTION_KEY_DERIVATION_SALT=$(hex 16)
ACTIVE_RECORD_ENCRYPTION_PRIMARY_KEY=$(hex 16)
ALLOWED_PRIVATE_ADDRESSES=10.90.0.0/16
EOT
echo "gen_env: wrote interop/.env.interop (VAPID keys are added by run.sh up)"
fi
if ! grep -q '^PEERTUBE_SECRET=' .env.interop; then
    printf '# PeerTube\nPEERTUBE_SECRET=%s\n' "$(hex 32)" >> .env.interop
fi
if ! grep -q '^CP_ANALYTICS_SALT=' .env.interop; then
    printf '# Castopod\nCP_ANALYTICS_SALT=%s\n' "$(hex 32)" >> .env.interop
fi
# Pixelfed and Loops get env files of their own (Laravel's APP_KEY): both would read .env.interop's DB_HOST, Mastodon's
if [ ! -f .env.pixelfed ]; then
    printf 'APP_KEY=base64:%s\n' "$(b64 32)" > .env.pixelfed
fi
if [ ! -f .env.loops ]; then
    printf 'APP_KEY=base64:%s\n' "$(b64 32)" > .env.loops
fi
# Any 32 random bytes are a secp256k1 private key, short of a 2^-128 chance
if ! grep -q '^PDS_JWT_SECRET=' .env.interop; then
    printf '# Bluesky PDS\nPDS_JWT_SECRET=%s\nPDS_ADMIN_PASSWORD=%s\nPDS_PLC_ROTATION_KEY_K256_PRIVATE_KEY_HEX=%s\n' \
        "$(hex 32)" "$(hex 16)" "$(hex 32)" >> .env.interop
fi
# A Fernet key: 32 random bytes in urlsafe base64
if ! grep -q '^CONNECTIONS_SECRETS_KEY=' .env.interop; then
    printf 'CONNECTIONS_SECRETS_KEY=%s\n' "$(python3 -c 'import base64, secrets; print(base64.urlsafe_b64encode(secrets.token_bytes(32)).decode())')" >> .env.interop
fi
# test_loops waits for the first Follow, which Loops drops, to be sent again: 300 s by default
if ! grep -q '^LOOPS_FOLLOW_RESEND_SECONDS=' .env.interop; then
    printf '# Loops\nLOOPS_FOLLOW_RESEND_SECONDS=10\n' >> .env.interop
fi
