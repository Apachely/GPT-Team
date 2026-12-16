"""Security regression tests: anonymous access to privileged endpoints must be denied."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.pool import NullPool
from starlette.middleware.sessions import SessionMiddleware

from app.config import settings
from app.database import Base, get_db
from app.models import CustomerAccount, CustomerWallet
from app.routes import agent_portal
from app.routes.agent_portal import router as agent_router
from app.middleware.csrf import CSRFMiddleware

# Same-origin headers that satisfy CSRF so we exercise the auth layer, not CSRF.
SAME_ORIGIN = {"Origin": "http://testserver", "Referer": "http://testserver/"}


class CustomerAccountAuthTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        path = Path(self.tmp.name) / "security.db"
        self.engine = create_engine(f"sqlite:///{path}", poolclass=NullPool)
        Base.metadata.create_all(self.engine)

        def override_db():
            from sqlalchemy.orm import Session
            session = Session(self.engine)
            try:
                yield session
            finally:
                session.close()

        app = FastAPI()
        app.add_middleware(CSRFMiddleware)
        app.add_middleware(SessionMiddleware, secret_key="test-secret-key")
        app.include_router(agent_router)
        app.dependency_overrides[get_db] = override_db
        self.app = app
        self.client = TestClient(app)

    def tearDown(self):
        self.engine.dispose()
        self.tmp.cleanup()

    def test_anonymous_cannot_create_customer_account(self):
        response = self.client.post(
            "/agent/customer/accounts",
            json={"email": "attacker@example.test", "display_name": "x", "password": None},
            headers=SAME_ORIGIN,
        )
        # Must require a super-admin session, never create the row anonymously.
        self.assertIn(response.status_code, (401, 403), response.text)
        from sqlalchemy.orm import Session
        with Session(self.engine) as db:
            self.assertEqual(db.query(CustomerAccount).count(), 0)
            self.assertEqual(db.query(CustomerWallet).count(), 0)


class ApiDocsDisclosureTests(unittest.TestCase):
    def test_docs_disabled_by_default(self):
        # Production default must not expose the interactive schema.
        self.assertFalse(bool(settings.enable_api_docs))
        from app.main import app as main_app
        self.assertIsNone(main_app.docs_url)
        self.assertIsNone(main_app.redoc_url)
        self.assertIsNone(main_app.openapi_url)


if __name__ == "__main__":
    unittest.main()
