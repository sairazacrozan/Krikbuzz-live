from datetime import datetime, timedelta, timezone
import json
import unittest

import jwt
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.config import settings
from app.core.security import ALGORITHM, hash_password, verify_password
from app.database import Base, get_db
from app.main import app
from app.models.user import User, UserRole


async def call_asgi(method: str, path: str, body: dict | None = None, headers: dict[str, str] | None = None):
    """Invoke the FastAPI ASGI app directly for isolated endpoint testing."""
    raw_headers = []
    payload_bytes = b""

    if body is not None:
        payload_bytes = json.dumps(body).encode("utf-8")
        raw_headers.append((b"content-type", b"application/json"))

    if headers:
        for key, value in headers.items():
            raw_headers.append((key.lower().encode("latin-1"), value.encode("latin-1")))

    if "?" in path:
        route_path, query = path.split("?", 1)
    else:
        route_path, query = path, ""

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method.upper(),
        "scheme": "http",
        "path": route_path,
        "raw_path": route_path.encode("ascii"),
        "query_string": query.encode("ascii"),
        "headers": raw_headers,
        "client": ("127.0.0.1", 12345),
        "server": ("testserver", 80),
    }

    sent_body = False

    async def receive():
        nonlocal sent_body
        if not sent_body:
            sent_body = True
            return {"type": "http.request", "body": payload_bytes, "more_body": False}
        return {"type": "http.disconnect"}

    status_code = None
    response_headers: dict[str, str] = {}
    chunks: list[bytes] = []

    async def send(message):
        nonlocal status_code
        if message["type"] == "http.response.start":
            status_code = message["status"]
            response_headers.update(
                {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in message.get("headers", [])}
            )
        elif message["type"] == "http.response.body":
            chunks.append(message.get("body", b""))

    await app(scope, receive, send)
    raw = b"".join(chunks)
    text = raw.decode("utf-8") if raw else ""
    if text and response_headers.get("content-type", "").startswith("application/json"):
        parsed = json.loads(text)
    else:
        parsed = text or None
    return status_code, response_headers, parsed


class AuthAuditTests(unittest.IsolatedAsyncioTestCase):
    """Isolated API tests using an in-memory SQLite database (no production DB writes)."""

    def setUp(self):
        self.engine = create_engine(
            "sqlite:///:memory:",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(bind=self.engine)
        self.TestingSessionLocal = sessionmaker(
            bind=self.engine,
            autoflush=False,
            expire_on_commit=False,
        )

        def override_get_db():
            db = self.TestingSessionLocal()
            try:
                yield db
            finally:
                db.close()

        app.dependency_overrides[get_db] = override_get_db

    def tearDown(self):
        app.dependency_overrides.clear()
        Base.metadata.drop_all(bind=self.engine)
        self.engine.dispose()

    async def test_health_endpoint(self):
        status_code, _, data = await call_asgi("GET", "/api/health")
        self.assertEqual(status_code, 200)
        self.assertEqual(data, {"status": "ok"})

    async def test_signup_normalization_role_and_duplicate_prevention(self):
        status_code, _, data = await call_asgi(
            "POST",
            "/api/auth/signup",
            body={
                "name": "  Virat Kohli  ",
                "email": "  Virat.Fan@Example.COM ",
                "password": "StrongPassword@123",
                "role": "admin",
            },
        )
        self.assertEqual(status_code, 201)
        self.assertIn("token", data)
        self.assertIn("user", data)
        self.assertEqual(data["user"]["name"], "Virat Kohli")
        self.assertEqual(data["user"]["email"], "virat.fan@example.com")
        self.assertEqual(data["user"]["role"], "fan")
        self.assertNotIn("password", data["user"])
        self.assertNotIn("password_hash", data["user"])

        dup_status, _, dup_data = await call_asgi(
            "POST",
            "/api/auth/signup",
            body={
                "name": "Duplicate User",
                "email": "VIRAT.FAN@example.com",
                "password": "AnotherPassword@123",
            },
        )
        self.assertEqual(dup_status, 409)
        self.assertEqual(dup_data["detail"], "Email already registered")

    async def test_signup_rejects_blank_password_and_short_trimmed_name(self):
        blank_pw_status, _, _ = await call_asgi(
            "POST",
            "/api/auth/signup",
            body={
                "name": "Valid Name",
                "email": "blankpw@example.com",
                "password": "        ",
            },
        )
        self.assertEqual(blank_pw_status, 422)

        short_name_status, _, _ = await call_asgi(
            "POST",
            "/api/auth/signup",
            body={
                "name": " a ",
                "email": "shortname@example.com",
                "password": "ValidPassword@123",
            },
        )
        self.assertEqual(short_name_status, 422)

    async def test_login_and_malformed_hash_handling(self):
        await call_asgi(
            "POST",
            "/api/auth/signup",
            body={
                "name": "Rohit Fan",
                "email": "rohit@example.com",
                "password": "Hitman@Password1",
            },
        )

        ok_status, _, ok_data = await call_asgi(
            "POST",
            "/api/auth/login",
            body={
                "email": "  ROHIT@Example.com ",
                "password": "Hitman@Password1",
            },
        )
        self.assertEqual(ok_status, 200)
        self.assertIn("token", ok_data)
        self.assertEqual(ok_data["user"]["email"], "rohit@example.com")
        self.assertNotIn("password_hash", ok_data["user"])

        bad_pw_status, _, _ = await call_asgi(
            "POST",
            "/api/auth/login",
            body={
                "email": "rohit@example.com",
                "password": "WrongPassword",
            },
        )
        self.assertEqual(bad_pw_status, 401)

        with self.TestingSessionLocal() as db:
            corrupt_user = User(
                name="Corrupt Hash User",
                email="corrupt@example.com",
                password_hash="not-a-valid-argon2-hash",
                role=UserRole.FAN,
            )
            db.add(corrupt_user)
            db.commit()

        self.assertFalse(verify_password("anything", "not-a-valid-argon2-hash"))
        corrupt_status, _, _ = await call_asgi(
            "POST",
            "/api/auth/login",
            body={"email": "corrupt@example.com", "password": "anything"},
        )
        self.assertEqual(corrupt_status, 401)

    async def test_protected_me_and_role_enforcement(self):
        no_auth_status, _, _ = await call_asgi("GET", "/api/auth/me")
        self.assertEqual(no_auth_status, 401)

        _, _, fan_signup = await call_asgi(
            "POST",
            "/api/auth/signup",
            body={
                "name": "Fan User",
                "email": "fan@example.com",
                "password": "FanPassword@123",
            },
        )
        fan_token = fan_signup["token"]

        me_status, _, me_data = await call_asgi(
            "GET",
            "/api/auth/me",
            headers={"Authorization": f"Bearer {fan_token}"},
        )
        self.assertEqual(me_status, 200)
        self.assertEqual(me_data["email"], "fan@example.com")
        self.assertEqual(me_data["role"], "fan")

        fan_admin_status, _, fan_admin_data = await call_asgi(
            "GET",
            "/api/auth/admin-check",
            headers={"Authorization": f"Bearer {fan_token}"},
        )
        self.assertEqual(fan_admin_status, 403)
        self.assertEqual(fan_admin_data["detail"], "Administrator access required")

        with self.TestingSessionLocal() as db:
            admin_user = User(
                name="Admin User",
                email="admin@example.com",
                password_hash=hash_password("AdminPassword@123"),
                role=UserRole.ADMIN,
            )
            db.add(admin_user)
            db.commit()

        _, _, admin_login = await call_asgi(
            "POST",
            "/api/auth/login",
            body={"email": "admin@example.com", "password": "AdminPassword@123"},
        )
        admin_token = admin_login["token"]

        admin_status, _, admin_data = await call_asgi(
            "GET",
            "/api/auth/admin-check",
            headers={"Authorization": f"Bearer {admin_token}"},
        )
        self.assertEqual(admin_status, 200)
        self.assertEqual(
            admin_data,
            {"message": "Administrator access granted", "role": "admin"},
        )

    async def test_expired_and_invalid_jwts(self):
        now = datetime.now(timezone.utc)
        expired_token = jwt.encode(
            {
                "sub": "1",
                "iat": now - timedelta(hours=2),
                "exp": now - timedelta(hours=1),
            },
            settings.JWT_SECRET_KEY,
            algorithm=ALGORITHM,
        )
        expired_status, _, _ = await call_asgi(
            "GET",
            "/api/auth/me",
            headers={"Authorization": f"Bearer {expired_token}"},
        )
        self.assertEqual(expired_status, 401)

        non_digit_sub_token = jwt.encode(
            {"sub": "1_0", "iat": now, "exp": now + timedelta(minutes=10)},
            settings.JWT_SECRET_KEY,
            algorithm=ALGORITHM,
        )
        bad_sub_status, _, _ = await call_asgi(
            "GET",
            "/api/auth/me",
            headers={"Authorization": f"Bearer {non_digit_sub_token}"},
        )
        self.assertEqual(bad_sub_status, 401)

        unicode_digit_sub_token = jwt.encode(
            {"sub": "\u0661", "iat": now, "exp": now + timedelta(minutes=10)},
            settings.JWT_SECRET_KEY,
            algorithm=ALGORITHM,
        )
        unicode_sub_status, _, _ = await call_asgi(
            "GET",
            "/api/auth/me",
            headers={"Authorization": f"Bearer {unicode_digit_sub_token}"},
        )
        self.assertEqual(unicode_sub_status, 401)

    async def test_cors_loopback_preflight(self):
        status_code, headers, _ = await call_asgi(
            "OPTIONS",
            "/api/auth/login",
            headers={
                "Origin": "http://127.0.0.1:5173",
                "Access-Control-Request-Method": "POST",
            },
        )
        self.assertEqual(status_code, 200)
        self.assertEqual(headers.get("access-control-allow-origin"), "http://127.0.0.1:5173")


if __name__ == "__main__":
    unittest.main()
