import os
import unittest

from cryptography.fernet import Fernet

os.environ["APP_ENV"] = "test"
os.environ["DATABASE_URL"] = "sqlite:///:memory:"
os.environ["DATA_ENCRYPTION_KEY"] = Fernet.generate_key().decode()
os.environ.pop("DB_SECRET_ID", None)

from app import app, google_callback_uri


class GoogleCallbackUriTests(unittest.TestCase):
    def setUp(self):
        self.app_env = app.config["APP_ENV"]
        self.site_url = app.config["SITE_URL"]

    def tearDown(self):
        app.config.update(APP_ENV=self.app_env, SITE_URL=self.site_url)

    def test_development_callback_uses_the_current_request_origin(self):
        app.config.update(APP_ENV="development", SITE_URL="http://localhost:5000")
        with app.test_request_context("/", base_url="http://127.0.0.1:5000/"):
            self.assertEqual(
                google_callback_uri(),
                "http://127.0.0.1:5000/auth/google/callback",
            )

    def test_production_callback_uses_the_configured_public_origin(self):
        app.config.update(APP_ENV="production", SITE_URL="https://example.com")
        with app.test_request_context("/", base_url="http://internal-service/"):
            self.assertEqual(
                google_callback_uri(),
                "https://example.com/auth/google/callback",
            )
