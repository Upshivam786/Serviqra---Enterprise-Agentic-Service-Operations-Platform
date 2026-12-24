"""Where LangGraph keeps the finished steps of a run: PostgreSQL, encrypted (design, section 4)."""

import secrets
from collections.abc import Iterator
from contextlib import contextmanager

import psycopg
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from langgraph.checkpoint.postgres import PostgresSaver
from langgraph.checkpoint.serde.encrypted import EncryptedSerializer
from psycopg.rows import dict_row
from sqlalchemy import Engine

_CIPHER = "aes-256-gcm"
_NONCE_BYTES = 12


class CheckpointError(Exception):
    """A saved step cannot be read, for example because JWT_SECRET_KEY was changed."""


class _Cipher:
    def __init__(self, key: bytes) -> None:
        self._aes = AESGCM(key)

    def encrypt(self, plaintext: bytes) -> tuple[str, bytes]:
        nonce = secrets.token_bytes(_NONCE_BYTES)
        return _CIPHER, nonce + self._aes.encrypt(nonce, plaintext, None)

    def decrypt(self, ciphername: str, ciphertext: bytes) -> bytes:
        if ciphername != _CIPHER:
            raise CheckpointError
        try:
            return self._aes.decrypt(ciphertext[:_NONCE_BYTES], ciphertext[_NONCE_BYTES:], None)
        except (InvalidTag, ValueError):
            raise CheckpointError from None


@contextmanager
def open_saver(engine: Engine, key: bytes) -> Iterator[PostgresSaver]:
    """With a connection of its own, which never holds a transaction open."""
    url = engine.url
    with psycopg.connect(
        host=url.host,
        port=url.port,
        dbname=url.database,
        user=url.username,
        password=url.password,
        connect_timeout=5,
        autocommit=True,
        prepare_threshold=0,
        row_factory=dict_row,
        options="-c timezone=utc",
    ) as connection:
        yield PostgresSaver(connection, serde=EncryptedSerializer(_Cipher(key)))
