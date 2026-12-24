"""Shared fixtures. Test settings never read `.env` or development variables."""

import ipaddress
import os
import secrets
import socket

import pytest

from app.core.config import Environment, Settings

TEST_DATABASE = "serviqra_test"


@pytest.fixture(scope="session", autouse=True)
def no_outside_network():
    """Whatever the code tries, the tests reach nothing but this machine."""
    real_connect, real_connect_ex, real_lookup = (
        socket.socket.connect,
        socket.socket.connect_ex,
        socket.getaddrinfo,
    )

    def check(host):
        name = host.decode() if isinstance(host, bytes) else host
        if name in (None, "", "localhost") or ipaddress.ip_address(name).is_loopback:
            return
        raise ValueError

    def guarded(real, host_of):
        def call(*args, **kwargs):
            try:
                host = host_of(args)
                if host is not Ellipsis:
                    check(host)
            except ValueError:
                raise RuntimeError("a test tried to use the network") from None
            return real(*args, **kwargs)

        return call

    def peer(args):
        return args[1][0] if args[0].family != socket.AF_UNIX else ...

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(socket.socket, "connect", guarded(real_connect, peer))
        patch.setattr(socket.socket, "connect_ex", guarded(real_connect_ex, peer))
        patch.setattr(socket, "getaddrinfo", guarded(real_lookup, lambda args: args[0]))
        yield


def make_settings(**overrides) -> Settings:
    values = {
        "environment": Environment.TEST,
        "postgres_host": "127.0.0.1",
        "postgres_port": int(os.environ.get("TEST_POSTGRES_PORT", "5435")),
        "postgres_db": TEST_DATABASE,
        "postgres_user": os.environ.get("TEST_POSTGRES_USER", TEST_DATABASE),
        "postgres_password": os.environ.get("TEST_POSTGRES_PASSWORD", "unused-trust-auth"),
        "jwt_secret_key": secrets.token_urlsafe(48),
        "jwt_issuer": "serviqra",
        "jwt_audience": "serviqra-api",
        "access_token_expire_minutes": 5,
        "log_level": "INFO",
    }
    return Settings(_env_file=None, **(values | overrides))


@pytest.fixture(scope="session")
def settings() -> Settings:
    return make_settings()
