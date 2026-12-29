from app.core.security import hash_password, verify_password


def test_passlib_argon2id_compatibility():
    # Generated with the original Passlib context using a synthetic password.
    legacy = "$argon2id$v=19$m=65536,t=3,p=4$6J2TUgohpHTu3fsf4/yf8w$ixYGAlzKu2Wym71K+vsc8JsdwV06vesMxTwrbj5+YzY"
    assert verify_password("pfmt-legacy-fixture", legacy)
    assert not verify_password("wrong", legacy)
    current = hash_password("pfmt-legacy-fixture")
    assert current.split("$")[:4] == legacy.split("$")[:4]
    assert verify_password("pfmt-legacy-fixture", current)
