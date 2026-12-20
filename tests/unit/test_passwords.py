from app.security.passwords import hash_password, needs_rehash, verify_password

PASSWORD = "correct horse battery staple"


def test_hash_is_argon2id_salted_and_not_plaintext():
    first, second = hash_password(PASSWORD), hash_password(PASSWORD)
    assert first.startswith("$argon2id$")
    assert PASSWORD not in first
    assert first != second


def test_verify_accepts_only_the_right_password():
    password_hash = hash_password(PASSWORD)
    assert verify_password(PASSWORD, password_hash)
    assert not verify_password(PASSWORD + "x", password_hash)


def test_verify_rejects_a_malformed_hash():
    assert not verify_password(PASSWORD, PASSWORD)


def test_weaker_parameters_need_a_rehash():
    weak = "$argon2id$v=19$m=8,t=1,p=1$c29tZXNhbHQ$" + "A" * 43
    assert needs_rehash(weak)
    assert not needs_rehash(hash_password(PASSWORD))
