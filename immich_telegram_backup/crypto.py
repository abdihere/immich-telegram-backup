"""Encryption of files, dumps and the index.

A stream is MAGIC, a random 16-byte stream ID, then segments of up to SEGMENT bytes of
plaintext. Each segment is a random 12-byte nonce followed by its AES-256-GCM ciphertext and
tag. The associated data of each segment is the stream ID, the segment number (8 bytes, big
endian) and one byte that is 1 for the last segment, so segments cannot be reordered, moved
between streams, or dropped from the end. An empty plaintext is one empty last segment.

The key is scrypt(passphrase, salt, n=2**17, r=8, p=1), 32 bytes. The salt is stored in the
index, and in the clear at the start of every uploaded index.
"""
import hashlib
import os

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from . import BackupError

MAGIC = b"IMTGENC1"
SEGMENT = 1024 * 1024
OVERHEAD = 12 + 16  # per segment


class Key:
    def __init__(self, passphrase, salt):
        self.salt = salt
        self.aes = AESGCM(hashlib.scrypt(
            passphrase.encode(), salt=salt, n=2**17, r=8, p=1, maxmem=256 * 2**20, dklen=32))

    def seal(self, data):
        """Encrypt a small value (no stream framing)."""
        nonce = os.urandom(12)
        return nonce + self.aes.encrypt(nonce, data, None)

    def open(self, data):
        try:
            return self.aes.decrypt(data[:12], data[12:], None)
        except InvalidTag:
            raise BackupError("decryption failed: wrong BACKUP_PASSPHRASE or damaged data") from None


def _aad(stream_id, n, last):
    return stream_id + n.to_bytes(8, "big") + (b"\1" if last else b"\0")


def encrypt_stream(key, src, dst, length):
    """Encrypt `length` bytes read from file object src into file object dst.
    Returns the SHA-256 of the plaintext."""
    stream_id = os.urandom(16)
    dst.write(MAGIC + stream_id)
    digest, n, left = hashlib.sha256(), 0, length
    while True:
        data = src.read(min(SEGMENT, left))
        if len(data) != min(SEGMENT, left):
            raise BackupError("file got shorter while it was being read")
        left -= len(data)
        digest.update(data)
        nonce = os.urandom(12)
        dst.write(nonce + key.aes.encrypt(nonce, data, _aad(stream_id, n, left == 0)))
        n += 1
        if left == 0:
            return digest.hexdigest()


def decrypt_stream(key, src, dst):
    """Decrypt file object src into file object dst. Returns the SHA-256 of the plaintext."""
    head = src.read(len(MAGIC) + 16)
    if head[:len(MAGIC)] != MAGIC or len(head) != len(MAGIC) + 16:
        raise BackupError("not an encrypted backup file")
    stream_id, digest, n = head[len(MAGIC):], hashlib.sha256(), 0
    block = src.read(SEGMENT + OVERHEAD)
    while True:
        if len(block) < OVERHEAD:
            raise BackupError("truncated encrypted backup file")
        following = src.read(SEGMENT + OVERHEAD) if len(block) == SEGMENT + OVERHEAD else b""
        last = not following
        try:
            data = key.aes.decrypt(block[:12], block[12:], _aad(stream_id, n, last))
        except InvalidTag:
            raise BackupError("decryption failed: wrong BACKUP_PASSPHRASE or damaged data") from None
        digest.update(data)
        dst.write(data)
        if last:
            return digest.hexdigest()
        block, n = following, n + 1


def encrypted_size(length):
    segments = max(1, -(-length // SEGMENT))
    return len(MAGIC) + 16 + length + segments * OVERHEAD
