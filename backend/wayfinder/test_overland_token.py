from django.contrib.auth.models import User
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import Client, TestCase, TransactionTestCase
from rest_framework.authtoken.models import Token

from .models import OverlandToken


class OverlandTokenTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="alice", password="password")
        self.web_token = Token.objects.create(user=self.user)
        self.client.force_login(self.user)

    def upload(self, key):
        return Client().post(
            "/wayfinder/overland/",
            {"locations": []},
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {key}",
        )

    def test_logout_deletes_web_token_but_preserves_overland_token(self):
        response = self.client.get("/wayfinder/token/")
        self.assertEqual(response.status_code, 200)
        mobile_key = response.json()["token"]
        self.assertNotEqual(mobile_key, self.web_token.key)
        self.assertIn("no-store", response.headers["Cache-Control"])

        self.assertEqual(self.upload(mobile_key).status_code, 200)
        self.assertEqual(self.upload(self.web_token.key).status_code, 401)
        self.assertEqual(self.client.post("/auth/logout/").status_code, 200)
        self.assertFalse(Token.objects.filter(user=self.user).exists())
        self.assertNotIn("_auth_user_id", self.client.session)
        self.assertEqual(self.upload(mobile_key).status_code, 200)
        self.assertEqual(OverlandToken.objects.get(user=self.user).key, mobile_key)

    def test_regeneration_revokes_only_the_mobile_token(self):
        mobile_key = self.client.get("/wayfinder/token/").json()["token"]
        self.assertEqual(self.client.get("/wayfinder/token/").json()["token"], mobile_key)
        response = self.client.get("/wayfinder/token/?recreate=true")
        self.assertEqual(response.status_code, 200)
        replacement = response.json()["token"]
        self.assertNotEqual(replacement, mobile_key)
        self.assertEqual(self.upload(mobile_key).status_code, 401)
        self.assertEqual(self.upload(replacement).status_code, 200)
        self.assertTrue(Token.objects.filter(key=self.web_token.key).exists())
        self.assertEqual(
            Client().get("/auth/user/", HTTP_AUTHORIZATION=f"Token {self.web_token.key}").status_code,
            200,
        )

    def test_mobile_token_cannot_authenticate_other_endpoints(self):
        mobile_key = self.client.get("/wayfinder/token/").json()["token"]
        client = Client()
        self.assertEqual(
            client.get("/auth/user/", HTTP_AUTHORIZATION=f"Token {mobile_key}").status_code,
            403,
        )
        self.assertEqual(
            client.get("/wayfinder/token/", HTTP_AUTHORIZATION=f"Bearer {mobile_key}").status_code,
            403,
        )

    def test_token_authenticated_logout_preserves_mobile_token(self):
        mobile_key = self.client.get("/wayfinder/token/").json()["token"]
        response = Client().post(
            "/auth/logout/", HTTP_AUTHORIZATION=f"Token {self.web_token.key}"
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(Token.objects.filter(user=self.user).exists())
        self.assertEqual(self.upload(mobile_key).status_code, 200)

    def test_other_user_cannot_revoke_mobile_token(self):
        mobile_key = self.client.get("/wayfinder/token/").json()["token"]
        other = User.objects.create_user(username="bob", password="password")
        self.client.force_login(other)
        other_key = self.client.get("/wayfinder/token/?recreate=true").json()["token"]
        self.assertNotEqual(other_key, mobile_key)
        self.assertEqual(self.upload(mobile_key).status_code, 200)

    def test_logout_without_web_token_still_preserves_mobile_token(self):
        mobile_key = self.client.get("/wayfinder/token/").json()["token"]
        self.web_token.delete()
        self.assertEqual(self.client.post("/auth/logout/").status_code, 200)
        self.assertEqual(self.upload(mobile_key).status_code, 200)


class OverlandTokenMigrationTests(TransactionTestCase):
    def test_existing_web_token_is_preserved_and_not_reused_for_overland(self):
        executor = MigrationExecutor(connection)
        executor.migrate([("wayfinder", "0010_add_partial_to_dailyactivitysummary")])
        self.addCleanup(
            lambda: MigrationExecutor(connection).migrate(
                [("wayfinder", "0011_overlandtoken")]
            )
        )
        old_apps = executor.loader.project_state(
            [("wayfinder", "0010_add_partial_to_dailyactivitysummary")]
        ).apps
        user = old_apps.get_model("auth", "User").objects.create(username="legacy")
        legacy_key = "a" * 40
        Token.objects.create(user_id=user.pk, key=legacy_key)

        MigrationExecutor(connection).migrate([("wayfinder", "0011_overlandtoken")])
        self.assertTrue(Token.objects.filter(user_id=user.pk, key=legacy_key).exists())
        self.assertFalse(OverlandToken.objects.filter(user_id=user.pk).exists())
        response = Client().post(
            "/wayfinder/overland/",
            {"locations": []},
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {legacy_key}",
        )
        self.assertEqual(response.status_code, 401)
        self.assertEqual(
            Client().get("/auth/user/", HTTP_AUTHORIZATION=f"Token {legacy_key}").status_code,
            200,
        )
