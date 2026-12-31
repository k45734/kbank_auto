"""Persist Playwright storage without damaging the previous login on failure."""

import base64
import hashlib
import json
import os
import tempfile
from pathlib import Path

from cryptography.hazmat.primitives.ciphers.aead import AESGCM


def save_storage_state(state, path):
    destination = Path(path)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=destination.parent,
            prefix=f".{destination.name}.",
            suffix=".tmp",
            delete=False,
        ) as stream:
            temporary = stream.name
            json.dump(state, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, destination)
    finally:
        if temporary and os.path.exists(temporary):
            os.unlink(temporary)


def derive_aes_key(key_str: str) -> bytes:
    try:
        raw = base64.b64decode(key_str, validate=True)
        if len(raw) == 32:
            return raw
    except Exception:
        pass
    return hashlib.sha256(key_str.encode("utf-8")).digest()


def encrypt_storage_state_b64(state_path: str, key_str: str) -> str:
    key = derive_aes_key(key_str)
    nonce = os.urandom(12)
    plaintext = Path(state_path).read_bytes()
    ciphertext = AESGCM(key).encrypt(nonce, plaintext, None)
    return base64.b64encode(nonce + ciphertext).decode("ascii")


def decrypt_storage_state_to_file(payload_b64: str, state_path: str, key_str: str) -> None:
    key = derive_aes_key(key_str)
    raw = base64.b64decode("".join(payload_b64.split()), validate=True)
    nonce, ciphertext = raw[:12], raw[12:]
    plaintext = AESGCM(key).decrypt(nonce, ciphertext, None)
    parsed = json.loads(plaintext.decode("utf-8"))
    save_storage_state(parsed, state_path)
