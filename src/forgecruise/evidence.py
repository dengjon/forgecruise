"""Verify signed manifests offline. Acceptance also pins the local issuing key."""

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from forgecruise.canonical import canonical_bytes
from forgecruise.errors import EvidenceInvalidError


# Keep the v1 signing domain stable so existing evidence remains verifiable.
def item_body(candidate, clause, kind, digest):
    return canonical_bytes(["planferry/item/1", candidate, clause, kind, digest])


def manifest_body(bundle, digest):
    return canonical_bytes(["planferry/bundle/1", bundle.bundle_id, digest])


def verify_signature(bundle, trusted=None):
    try:
        public = bytes.fromhex(bundle.runtime_fingerprint["issuer"])
        if trusted is not None and public != trusted:
            raise InvalidSignature
        key = Ed25519PublicKey.from_public_bytes(public)
        key.verify(bytes.fromhex(bundle.seal), manifest_body(bundle, bundle.compute_digest()))
        for item in bundle.items:
            key.verify(
                bytes.fromhex(item.signature),
                item_body(bundle.candidate_id, item.clause_id, item.kind, item.object_digest),
            )
    except (KeyError, ValueError, InvalidSignature) as exc:
        raise EvidenceInvalidError("Untrusted or damaged evidence signature") from exc


class Issuer:
    def __init__(self, key):
        self.key = Ed25519PrivateKey.from_private_bytes(key)
        self.public = self.key.public_key().public_bytes_raw()

    def sign_item(self, *args):
        return self.key.sign(item_body(*args)).hex()

    def seal(self, bundle):
        digest = bundle.compute_digest()
        return bundle.model_copy(
            update={
                "bundle_digest": digest,
                "seal": self.key.sign(manifest_body(bundle, digest)).hex(),
            }
        )
