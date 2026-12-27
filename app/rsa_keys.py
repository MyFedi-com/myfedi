"""RSA key pairs for ActivityPub actors. A module of its own, importing nothing of the app's, so that app.models can
make a domain's instance actor key without importing app.activitypub.signature, which imports app.models."""
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa


class RsaKeys:
    """Makes and reads the keys actors sign with. Stateless: call it on the class."""
    @classmethod
    def generate_keypair(cls) -> tuple[str, str]:
        """A new (private, public) pair in PEM. The private key is not encrypted, so store it where only the server
        reads.
        """
        private_key = rsa.generate_private_key(
            public_exponent=65537,
            key_size=2048,
        )
        private_key_serialized = private_key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        ).decode("ascii")
        public_key_serialized = (
            private_key.public_key()
            .public_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PublicFormat.SubjectPublicKeyInfo,
            )
            .decode("ascii")
        )
        return private_key_serialized, public_key_serialized

    @classmethod
    def public_key_for(cls, private_key: str) -> str:
        """The PEM public half of a PEM private key."""
        return serialization.load_pem_private_key(private_key.encode('ascii'), password=None).public_key().public_bytes(
            encoding=serialization.Encoding.PEM, format=serialization.PublicFormat.SubjectPublicKeyInfo).decode('ascii')
