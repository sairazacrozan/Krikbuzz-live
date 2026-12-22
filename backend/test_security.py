
from app.core.security import (
    hash_password,
    verify_password,
    create_access_token,
    decode_access_token
)


password = "Cricket@123"

hashed = hash_password(password)

assert hashed != password

assert verify_password(password, hashed) is True

assert verify_password("wrongpassword", hashed) is False

assert hash_password(password) != hashed

print("Password hashing tests passed!")


token = create_access_token(user_id=1)

payload = decode_access_token(token)

assert payload is not None

assert payload["sub"] == "1"

assert decode_access_token("invalid-token") is None

print("JWT tests passed!")

print("All security tests passed!")
