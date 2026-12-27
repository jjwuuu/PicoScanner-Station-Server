import importlib
import io
import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from openpyxl import load_workbook


class StationServerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp_directory = tempfile.TemporaryDirectory(prefix="station-server-tests-")
        cls.database_path = str(Path(cls.temp_directory.name) / "test.db")
        cls.original_environment = {
            key: os.environ.get(key)
            for key in (
                "STATION_DB_PATH",
                "STATION_API_KEY",
                "STATION_PERSON_REF_SECRET",
                "STATION_BOOTSTRAP_ADMIN_CARD_ID",
                "STATION_BOOTSTRAP_ADMIN_USERNAME",
                "STATION_BOOTSTRAP_ADMIN_PASSWORD",
                "STATION_BOOTSTRAP_ADMIN_NAME",
                "STATION_TIMEZONE",
                "STATION_OPENING_HOUR",
                "STATION_CLOSING_HOUR",
            )
        }
        os.environ.update(
            {
                "STATION_DB_PATH": cls.database_path,
                "STATION_API_KEY": "test-station-key",
                "STATION_PERSON_REF_SECRET": "test-person-reference-secret",
                "STATION_BOOTSTRAP_ADMIN_CARD_ID": "admin-card",
                "STATION_BOOTSTRAP_ADMIN_USERNAME": "admin",
                "STATION_BOOTSTRAP_ADMIN_PASSWORD": "AdminPass123",
                "STATION_BOOTSTRAP_ADMIN_NAME": "Test Admin",
                "STATION_TIMEZONE": "UTC",
                "STATION_OPENING_HOUR": "0",
                "STATION_CLOSING_HOUR": "24",
            }
        )
        cls.server = importlib.import_module("app")

    @classmethod
    def tearDownClass(cls):
        cls.temp_directory.cleanup()
        for key, value in cls.original_environment.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def setUp(self):
        with self.server.db_lock:
            conn = self.server.db_connect()
            for table in (
                "certify_permissions",
                "user_accounts",
                "certifications",
                "bronco_certifications",
                "canvas_sync_tasks",
                "active_sessions",
                "active_people",
                "kit_checkouts",
                "kits",
                "pending_card_dismissals",
                "warning_dismissals",
                "swipe_events",
                "audit_log",
                "cards",
                "people",
                "stations",
            ):
                conn.execute(f"DELETE FROM {table}")
            conn.commit()
            conn.close()

        with self.server.session_lock:
            self.server.session_tokens.clear()
            self.server.login_attempts.clear()
            self.server.security_audit_cooldowns.clear()
        self.server.cert_modes.clear()
        self.server.kit_swipe_modes.clear()
        self.server.seed_stations()
        self.server.seed_kits()
        self.server.bootstrap_admin()
        self.client = self.server.app.test_client()
        self.admin_token = self.login("admin", "AdminPass123")

    def login(self, username, password):
        response = self.client.post(
            "/api/access",
            json={"login": username, "password": password},
        )
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        return response.get_json()["access_token"]

    @staticmethod
    def auth(token):
        return {"X-Access-Token": token}

    @staticmethod
    def station_auth():
        return {"X-Station-Key": "test-station-key"}

    def create_card(
        self,
        card_id,
        bronco_id,
        name,
        email,
        designation="User",
        login_role="",
        password="",
    ):
        body = {
            "card_id": card_id,
            "bronco_id": bronco_id,
            "name": name,
            "email": email,
            "designation": designation,
            "active": True,
            "notes": "",
        }
        if login_role:
            body.update(
                {
                    "login_role": login_role,
                    "login_password": password,
                    "login_active": True,
                }
            )
        response = self.client.post(
            "/api/cards",
            headers=self.auth(self.admin_token),
            json=body,
        )
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        return response.get_json()

    def swipe(self, card_id, station_id, event_id, **extra):
        return self.client.post(
            "/swipe",
            headers=self.station_auth(),
            json={
                "card_id": card_id,
                "station_id": station_id,
                "event_id": event_id,
                **extra,
            },
        )

    def test_health_and_station_key_are_enforced(self):
        health = self.client.get("/health")
        self.assertEqual(health.status_code, 200)
        self.assertEqual(health.get_json()["database"], "ok")
        self.assertTrue(health.get_json()["station_api_key_configured"])

        response = self.client.post(
            "/swipe",
            json={"card_id": "unknown", "station_id": "front-door"},
        )
        self.assertEqual(response.status_code, 401)

    def test_opening_hours_allow_authorized_roles_after_hours(self):
        self.create_card("regular-card", "B110", "Regular User", "regular@cpp.edu")
        self.create_card(
            "staff-card",
            "B111",
            "Staff User",
            "staff@cpp.edu",
            designation="Staff",
            login_role="staff",
            password="StaffPass123",
        )
        self.create_card(
            "volunteer-card",
            "B112",
            "Volunteer User",
            "volunteer@cpp.edu",
            designation="Volunteer",
            login_role="volunteer",
            password="VolunteerPass123",
        )

        with patch.object(self.server, "space_is_open", return_value=False):
            regular = self.swipe("regular-card", "front-door", "after-hours-user")
            staff = self.swipe("staff-card", "front-door", "after-hours-staff")
            volunteer = self.swipe(
                "volunteer-card", "front-door", "after-hours-volunteer"
            )

        self.assertFalse(regular.get_json()["allowed"])
        self.assertEqual(regular.get_json()["warning"], "outside_open_hours")
        self.assertTrue(staff.get_json()["allowed"])
        self.assertTrue(volunteer.get_json()["allowed"])

    def test_login_rate_limits_block_username_rotation_and_throttle_audit(self):
        responses = []
        with patch.object(self.server, "LOGIN_IP_ATTEMPT_LIMIT", 3):
            for index in range(3):
                responses.append(
                    self.client.post(
                        "/api/access",
                        json={"login": f"unknown-{index}", "password": "wrong"},
                        environ_base={"REMOTE_ADDR": "10.20.30.40"},
                    )
                )
            blocked = self.client.post(
                "/api/access",
                json={"login": "another-name", "password": "wrong"},
                environ_base={"REMOTE_ADDR": "10.20.30.40"},
            )

        self.assertEqual(responses[-1].status_code, 429)
        self.assertEqual(blocked.status_code, 429)
        self.assertIn("Retry-After", blocked.headers)
        self.assertGreater(blocked.get_json()["retry_after_seconds"], 0)

        conn = sqlite3.connect(self.database_path)
        try:
            failed_logs = conn.execute(
                "SELECT COUNT(*) FROM audit_log WHERE action = 'login_failed'"
            ).fetchone()[0]
            limited_logs = conn.execute(
                "SELECT COUNT(*) FROM audit_log WHERE action = 'login_rate_limited'"
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(failed_logs, 1)
        self.assertEqual(limited_logs, 1)

    def test_login_rate_limits_block_distributed_account_attack(self):
        with patch.object(self.server, "LOGIN_ACCOUNT_ATTEMPT_LIMIT", 3):
            responses = [
                self.client.post(
                    "/api/access",
                    json={"login": "admin", "password": "wrong"},
                    environ_base={"REMOTE_ADDR": f"10.30.0.{index}"},
                )
                for index in range(1, 4)
            ]
            blocked = self.client.post(
                "/api/access",
                json={"login": "admin", "password": "AdminPass123"},
                environ_base={"REMOTE_ADDR": "10.30.0.99"},
            )

        self.assertEqual(responses[-1].status_code, 429)
        self.assertEqual(blocked.status_code, 429)

    def test_login_sessions_origins_and_payloads_are_hardened(self):
        self.create_card(
            "secure-staff-card",
            "B113",
            "Secure Staff",
            "securestaff@cpp.edu",
            designation="Staff",
            login_role="staff",
            password="StaffPass123",
        )
        tokens = [self.login("securestaff", "StaffPass123") for _ in range(4)]
        self.assertEqual(
            self.client.get("/api/admin", headers=self.auth(tokens[0])).status_code,
            403,
        )
        self.assertEqual(
            self.client.get("/api/admin", headers=self.auth(tokens[-1])).status_code,
            200,
        )

        cross_origin = self.client.post(
            "/api/logout",
            headers={**self.auth(tokens[-1]), "Origin": "https://attacker.invalid"},
        )
        self.assertEqual(cross_origin.status_code, 403)

        oversized = self.client.post(
            "/api/access",
            data="x" * (self.server.MAX_LOGIN_BODY_BYTES + 1),
            content_type="application/json",
        )
        self.assertEqual(oversized.status_code, 413)

        secure_headers = self.client.get(
            "/dashboard",
            headers={"X-Forwarded-Proto": "https"},
        ).headers
        self.assertEqual(secure_headers["Cross-Origin-Opener-Policy"], "same-origin")
        self.assertIn("max-age=", secure_headers["Strict-Transport-Security"])

    def test_swipe_metadata_is_locked_and_event_id_is_idempotent(self):
        payload = {
            "station_name": "Forged Station",
            "station_kind": "station",
        }
        first = self.swipe("unknown", "front-door", "same-event", **payload)
        duplicate = self.swipe("unknown", "front-door", "same-event", **payload)

        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.get_json()["station_name"], "Front Door")
        self.assertEqual(first.get_json()["station_kind"], "door")
        self.assertFalse(first.get_json()["allowed"])
        self.assertTrue(duplicate.get_json()["duplicate"])
        self.assertFalse(duplicate.get_json()["allowed"])

        conn = sqlite3.connect(self.database_path)
        try:
            count = conn.execute(
                "SELECT COUNT(*) FROM swipe_events WHERE event_id = 'same-event'"
            ).fetchone()[0]
            station = conn.execute(
                "SELECT name, kind FROM stations WHERE id = 'front-door'"
            ).fetchone()
        finally:
            conn.close()
        self.assertEqual(count, 1)
        self.assertEqual(station, ("Front Door", "door"))

    def test_public_dashboard_and_exports_hide_identity(self):
        self.create_card("user-card", "B100", "Visible User", "user@cpp.edu")
        self.assertEqual(
            self.swipe("user-card", "front-door", "public-enter").get_json()["action"],
            "enter",
        )
        conn = sqlite3.connect(self.database_path)
        try:
            conn.execute(
                """
                INSERT INTO active_sessions (card_id, station_id, station_name, started_at)
                VALUES ('user-card', 'soldering', 'Soldering', ?)
                """,
                (self.server.now_iso(),),
            )
            conn.commit()
        finally:
            conn.close()

        dashboard = self.client.get("/api/dashboard").get_json()
        self.assertEqual(dashboard["total_active"], 1)
        self.assertEqual(dashboard["active_people"], [])
        self.assertEqual(dashboard["active_sessions"], [])
        self.assertEqual(dashboard["recent_swipes"], [])
        self.assertTrue(all(not row["active_cards"] for row in dashboard["stations"]))

        status = self.client.get("/status").get_json()
        self.assertTrue(all(not row["active_cards"] for row in status))
        station_csv = self.client.get("/station_status.csv").get_data(as_text=True)
        self.assertNotIn("Visible User", station_csv)
        self.assertEqual(self.client.get("/active.csv").status_code, 403)

    def test_card_and_certification_permissions_are_server_enforced(self):
        self.create_card(
            "staff-card",
            "B200",
            "Staff User",
            "staffer@cpp.edu",
            designation="Staff",
            login_role="staff",
            password="StaffPass123",
        )
        self.create_card(
            "volunteer-card",
            "B300",
            "Volunteer User",
            "helper@cpp.edu",
            designation="Volunteer",
            login_role="volunteer",
            password="VolunteerPass123",
        )
        self.create_card("trainee-card", "B400", "Trainee", "trainee@cpp.edu")
        volunteer_token = self.login("helper", "VolunteerPass123")

        create_staff = self.client.post(
            "/api/cards",
            headers=self.auth(volunteer_token),
            json={
                "card_id": "blocked-card",
                "bronco_id": "B500",
                "name": "Blocked",
                "email": "blocked@cpp.edu",
                "designation": "Staff",
                "active": True,
                "notes": "",
            },
        )
        self.assertEqual(create_staff.status_code, 403)

        create_user = self.client.post(
            "/api/cards",
            headers=self.auth(volunteer_token),
            json={
                "card_id": "blocked-user-card",
                "bronco_id": "B501",
                "name": "Blocked User",
                "email": "blocked-user@cpp.edu",
                "designation": "User",
                "active": True,
                "notes": "",
            },
        )
        self.assertEqual(create_user.status_code, 403)
        self.assertEqual(
            self.client.get(
                "/api/pending-cards",
                headers=self.auth(volunteer_token),
            ).status_code,
            403,
        )

        edit_staff = self.client.post(
            "/api/cards",
            headers=self.auth(volunteer_token),
            json={
                "card_id": "staff-card",
                "name": "Changed",
                "email": "staffer@cpp.edu",
                "designation": "Staff",
                "active": True,
                "notes": "",
            },
        )
        self.assertEqual(edit_staff.status_code, 403)

        denied_cert = self.client.post(
            "/api/certifications",
            headers=self.auth(volunteer_token),
            json={
                "card_id": "trainee-card",
                "station_id": "soldering",
                "active": True,
                "notes": "",
            },
        )
        self.assertEqual(denied_cert.status_code, 403)

        grant = self.client.post(
            "/api/certify-permissions",
            headers=self.auth(self.admin_token),
            json={"card_id": "volunteer-card", "station_ids": ["soldering"]},
        )
        self.assertEqual(grant.status_code, 200)
        allowed_cert = self.client.post(
            "/api/certifications",
            headers=self.auth(volunteer_token),
            json={
                "card_id": "trainee-card",
                "station_id": "soldering",
                "active": True,
                "notes": "trained",
            },
        )
        self.assertEqual(allowed_cert.status_code, 200)

    def test_account_self_lockout_duplicate_bid_and_login_aliases_are_blocked(self):
        self.create_card("user-card", "B510", "Original Name", "user@cpp.edu")
        self.create_card(
            "staff-card",
            "B520",
            "Staff Login",
            "stafflogin@cpp.edu",
            designation="Staff",
            login_role="staff",
            password="StaffPass123",
        )

        self.assertEqual(
            self.client.post(
                "/api/access",
                json={"login": "stafflogin@cpp.edu", "password": "StaffPass123"},
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(
                "/api/access",
                json={"login": "staff-card", "password": "StaffPass123"},
            ).status_code,
            403,
        )
        self.login("stafflogin", "StaffPass123")

        no_password = self.client.post(
            "/api/cards",
            headers=self.auth(self.admin_token),
            json={
                "card_id": "user-card",
                "bronco_id": "B510",
                "name": "Changed Before Rollback",
                "email": "user@cpp.edu",
                "designation": "User",
                "active": True,
                "notes": "",
                "login_role": "volunteer",
                "login_password": "",
                "login_active": True,
            },
        )
        self.assertEqual(no_password.status_code, 400)

        duplicate_bid = self.client.post(
            "/api/cards",
            headers=self.auth(self.admin_token),
            json={
                "card_id": "duplicate-card",
                "bronco_id": "b510",
                "name": "Duplicate",
                "email": "duplicate@cpp.edu",
                "designation": "User",
                "active": True,
                "notes": "",
            },
        )
        self.assertEqual(duplicate_bid.status_code, 409)

        self_lockout = self.client.post(
            "/api/cards",
            headers=self.auth(self.admin_token),
            json={
                "card_id": "admin-card",
                "bronco_id": "ADMIN-BID",
                "name": "Test Admin",
                "email": "admin@cpp.edu",
                "designation": "Staff",
                "active": True,
                "notes": "",
                "login_role": "staff",
                "login_password": "",
                "login_active": True,
            },
        )
        self.assertEqual(self_lockout.status_code, 409)

        update = self.client.post(
            "/api/cards",
            headers=self.auth(self.admin_token),
            json={
                "card_id": "user-card",
                "bronco_id": "B510",
                "name": "Updated Name",
                "email": "updated@cpp.edu",
                "designation": "User",
                "active": True,
                "notes": "updated",
            },
        )
        self.assertEqual(update.status_code, 200)
        conn = sqlite3.connect(self.database_path)
        try:
            person = conn.execute(
                "SELECT name, email FROM people WHERE bronco_id = 'B510'"
            ).fetchone()
            admin_role = conn.execute(
                "SELECT role FROM user_accounts WHERE card_id = 'admin-card'"
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(person, ("Updated Name", "updated@cpp.edu"))
        self.assertEqual(admin_role, "Admin")

    def test_expired_override_does_not_bypass_certification(self):
        self.create_card("uncertified", "B530", "Uncertified", "uncertified@cpp.edu")
        invalid_duration = self.client.post(
            "/api/stations",
            headers=self.auth(self.admin_token),
            json={
                "station_id": "soldering",
                "cert_override_active": True,
                "cert_override_duration_minutes": 0,
            },
        )
        self.assertEqual(invalid_duration.status_code, 400)

        conn = sqlite3.connect(self.database_path)
        try:
            conn.execute(
                """
                UPDATE stations
                SET cert_override_active = 1,
                    cert_override_expires_at = '2000-01-01T00:00:00+00:00',
                    cert_override_by = 'admin-card'
                WHERE id = 'soldering'
                """
            )
            conn.commit()
        finally:
            conn.close()

        denied = self.swipe("uncertified", "soldering", "expired-override")
        self.assertFalse(denied.get_json()["allowed"])
        self.assertEqual(denied.get_json()["warning"], "not_certified")

        pure_usage = self.client.post(
            "/api/stations",
            headers=self.auth(self.admin_token),
            json={"station_id": "soldering", "requires_certification": False},
        )
        self.assertEqual(pure_usage.status_code, 200)
        allowed = self.swipe("uncertified", "soldering", "pure-usage")
        self.assertTrue(allowed.get_json()["allowed"])
        self.assertNotEqual(allowed.get_json()["warning"], "cert_override_active")

    def test_exports_are_protected_and_formula_safe(self):
        self.create_card("formula-card", "B540", "=2+2", "formula@cpp.edu")
        self.create_card(
            "export-staff-card",
            "B541",
            "Export Staff",
            "exportstaff@cpp.edu",
            designation="Staff",
            login_role="staff",
            password="StaffPass123",
        )
        self.swipe("formula-card", "front-door", "formula-enter")
        with self.server.db_lock:
            conn = self.server.db_connect()
            self.server.log_event(
                conn,
                "formula-card",
                "soldering",
                "Soldering",
                "station",
                "station_out",
                duration_seconds=7200,
                event_id="fall-station-session",
                event_time="2026-09-01T10:00:00+00:00",
            )
            conn.commit()
            conn.close()
        staff_token = self.login("exportstaff", "StaffPass123")

        swipes = self.client.get(
            "/swipes.csv", headers=self.auth(self.admin_token)
        )
        self.assertEqual(swipes.status_code, 200)
        self.assertIn("attachment", swipes.headers["Content-Disposition"])
        self.assertIn("'=2+2", swipes.get_data(as_text=True))
        self.assertEqual(self.client.get("/audit.csv").status_code, 403)
        self.assertEqual(
            self.client.get(
                "/audit.csv", headers=self.auth(self.admin_token)
            ).status_code,
            200,
        )

        self.assertEqual(self.client.get("/cards.csv").status_code, 403)
        staff_cards = self.client.get(
            "/cards.csv", headers=self.auth(staff_token)
        )
        self.assertEqual(staff_cards.status_code, 403)
        admin_cards = self.client.get(
            "/cards.csv", headers=self.auth(self.admin_token)
        )
        self.assertEqual(admin_cards.status_code, 200)
        self.assertIn("bronco_id", admin_cards.get_data(as_text=True).splitlines()[0])
        self.assertIn("login_role", admin_cards.get_data(as_text=True).splitlines()[0])

        analytics = self.client.get(
            "/api/analytics?days=30", headers=self.auth(self.admin_token)
        )
        self.assertEqual(analytics.status_code, 200)
        analytics_data = analytics.get_json()["analytics"]
        self.assertIn("station_usage", analytics_data)
        self.assertEqual(len(analytics_data["hourly_activity"]), 24)
        self.assertEqual(len(analytics_data["weekday_activity"]), 7)
        self.assertGreaterEqual(analytics_data["summary"]["visitor_entries"], 1)
        self.assertNotIn("after_hours_people", analytics_data)
        self.assertEqual(
            self.client.get(
                "/api/analytics?days=30", headers=self.auth(staff_token)
            ).status_code,
            403,
        )

        workbook = self.client.get(
            "/master-export.xlsx", headers=self.auth(self.admin_token)
        )
        self.assertEqual(workbook.status_code, 200)
        self.assertTrue(workbook.data.startswith(b"PK"))
        self.assertIn(".xlsx", workbook.headers["Content-Disposition"])
        loaded_workbook = load_workbook(io.BytesIO(workbook.data), read_only=True)
        self.assertEqual(loaded_workbook.sheetnames[0], "Overview")
        for sheet_name in (
            "Term Summary",
            "Station by Term",
            "Certs by Term",
            "Academic Calendar",
        ):
            self.assertIn(sheet_name, loaded_workbook.sheetnames)
        swipe_headers = next(
            loaded_workbook["Swipe Log"].iter_rows(max_row=1, values_only=True)
        )
        self.assertIn("term", swipe_headers)
        self.assertIn("week_start", swipe_headers)
        term_summary_rows = list(
            loaded_workbook["Term Summary"].iter_rows(values_only=True)
        )
        term_headers = term_summary_rows[0]
        self.assertIn("certifications_granted", term_headers)
        self.assertIn("certified_people", term_headers)
        self.assertIn("Fall 2026", [row[0] for row in term_summary_rows[1:]])
        fall_row = next(row for row in term_summary_rows[1:] if row[0] == "Fall 2026")
        self.assertGreaterEqual(fall_row[4], 2)
        calendar_headers = next(
            loaded_workbook["Academic Calendar"].iter_rows(max_row=1, values_only=True)
        )
        self.assertNotIn("source", calendar_headers)
        cert_headers = next(
            loaded_workbook["Certifications"].iter_rows(max_row=1, values_only=True)
        )
        self.assertNotIn("academic_session", cert_headers)
        self.assertNotIn("period_status", cert_headers)
        self.assertIn("certification_date", cert_headers)
        self.assertEqual(
            self.client.get(
                "/master-export.xlsx", headers=self.auth(staff_token)
            ).status_code,
            403,
        )

        invalid_reader = self.client.post(
            "/api/test-swipe",
            headers=self.auth(self.admin_token),
            json={"card_id": "formula-card", "station_id": "not-configured"},
        )
        self.assertEqual(invalid_reader.status_code, 404)
        conn = sqlite3.connect(self.database_path)
        try:
            station_count = conn.execute(
                "SELECT COUNT(*) FROM stations WHERE id = 'not-configured'"
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(station_count, 0)

    def test_admin_double_swipe_grants_certification(self):
        self.create_card("trainee-card", "B600", "Trainee", "trainee@cpp.edu")

        pending = self.swipe("admin-card", "soldering", "cert-pending").get_json()
        armed = self.swipe("admin-card", "soldering", "cert-armed").get_json()
        granted = self.swipe("trainee-card", "soldering", "cert-granted").get_json()

        self.assertTrue(pending["allowed"])
        self.assertEqual(pending["action"], "station_in")
        self.assertEqual(pending["led_signal"], "cert_mode_pending")
        self.assertEqual(armed["led_signal"], "cert_mode_armed")
        self.assertEqual(granted["led_signal"], "cert_success")
        self.assertEqual(granted["warning"], "cert_granted_via_swipe")
        conn = sqlite3.connect(self.database_path)
        try:
            certification = conn.execute(
                """
                SELECT active, granted_via, granted_by
                FROM certifications
                WHERE card_id = 'trainee-card' AND station_id = 'soldering'
                """
            ).fetchone()
            grantor_session_count = conn.execute(
                """
                SELECT COUNT(*) FROM active_sessions
                WHERE card_id = 'admin-card' AND station_id = 'soldering'
                """
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(certification, (1, "swipe", "admin-card"))
        self.assertEqual(grantor_session_count, 1)

        checked_out = self.swipe(
            "admin-card",
            "soldering",
            "cert-grantor-out",
        ).get_json()
        self.assertEqual(checked_out["action"], "station_out")

    def test_authorized_staff_can_swipe_into_station(self):
        self.create_card(
            "trainer-card",
            "B610",
            "Staff Trainer",
            "trainer@cpp.edu",
            designation="Staff",
            login_role="staff",
            password="StaffPass123",
        )
        with self.server.db_lock:
            conn = self.server.db_connect()
            conn.execute(
                """
                INSERT INTO certify_permissions (card_id, station_id, updated_at)
                VALUES ('trainer-card', 'soldering', ?)
                """,
                (self.server.now_iso(),),
            )
            conn.commit()
            conn.close()

        checked_in = self.swipe(
            "trainer-card",
            "soldering",
            "trainer-in",
        ).get_json()
        self.assertTrue(checked_in["allowed"])
        self.assertEqual(checked_in["action"], "station_in")
        self.assertEqual(checked_in["led_signal"], "cert_mode_pending")

        mode = self.server.cert_modes["soldering"]
        mode["first_swipe_expires_at"] = 0
        checked_out = self.swipe(
            "trainer-card",
            "soldering",
            "trainer-out",
        ).get_json()
        self.assertEqual(checked_out["action"], "station_out")

    def test_staff_can_manually_checkout_person_and_close_station_sessions(self):
        self.create_card("checkout-card", "B620", "Checkout User", "checkout@cpp.edu")
        self.create_card(
            "checkout-staff-card",
            "B621",
            "Checkout Staff",
            "checkoutstaff@cpp.edu",
            designation="Staff",
            login_role="staff",
            password="StaffPass123",
        )
        staff_token = self.login("checkoutstaff", "StaffPass123")
        entered_at = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(minutes=30)
        session_started_at = entered_at + timedelta(minutes=5)
        exited_at = entered_at + timedelta(minutes=20)

        with self.server.db_lock:
            conn = self.server.db_connect()
            conn.execute(
                """
                INSERT INTO active_people (card_id, entered_at, entry_door_id, entry_door_name)
                VALUES (?, ?, 'front-door', 'Front Door')
                """,
                ("checkout-card", entered_at.isoformat()),
            )
            conn.execute(
                """
                INSERT INTO active_sessions (card_id, station_id, station_name, started_at)
                VALUES (?, 'soldering', 'Soldering', ?)
                """,
                ("checkout-card", session_started_at.isoformat()),
            )
            conn.commit()
            conn.close()

        response = self.client.post(
            "/api/active-people/checkout-card/checkout",
            headers=self.auth(staff_token),
            json={"exited_at": exited_at.isoformat()},
        )
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        self.assertEqual(response.get_json()["closed_station_sessions"], 1)

        conn = sqlite3.connect(self.database_path)
        try:
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM active_people WHERE card_id = 'checkout-card'"
                ).fetchone()[0],
                0,
            )
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM active_sessions WHERE card_id = 'checkout-card'"
                ).fetchone()[0],
                0,
            )
            events = conn.execute(
                """
                SELECT action, duration_seconds, timestamp
                FROM swipe_events
                WHERE card_id = 'checkout-card'
                ORDER BY id
                """
            ).fetchall()
            audit_action = conn.execute(
                """
                SELECT action FROM audit_log
                WHERE target_id = 'checkout-card'
                ORDER BY id DESC LIMIT 1
                """
            ).fetchone()[0]
        finally:
            conn.close()

        self.assertEqual(
            events,
            [
                ("station_auto_out", 900, exited_at.isoformat()),
                ("manual_exit", 1200, exited_at.isoformat()),
            ],
        )
        self.assertEqual(audit_action, "person_manually_checked_out")

    def test_dashboard_data_includes_people_inside(self):
        self.create_card("inside-card", "B622", "Inside User", "inside@cpp.edu")
        with self.server.db_lock:
            conn = self.server.db_connect()
            conn.execute(
                """
                INSERT INTO active_people (card_id, entered_at, entry_door_id, entry_door_name)
                VALUES (?, ?, 'front-door', 'Front Door')
                """,
                ("inside-card", datetime.now(timezone.utc).replace(microsecond=0).isoformat()),
            )
            conn.commit()
            conn.close()

        response = self.client.get("/api/dashboard", headers=self.auth(self.admin_token))
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        people = response.get_json()["active_people"]
        self.assertEqual(len(people), 1)
        self.assertEqual(people[0]["card_id"], "inside-card")

    def test_staff_can_bulk_checkout_people_and_close_their_station_sessions(self):
        self.create_card("bulk-one", "B624", "Bulk One", "bulkone@cpp.edu")
        self.create_card("bulk-two", "B625", "Bulk Two", "bulktwo@cpp.edu")
        self.create_card(
            "bulk-staff",
            "B626",
            "Bulk Staff",
            "bulkstaff@cpp.edu",
            designation="Staff",
            login_role="staff",
            password="StaffPass123",
        )
        staff_token = self.login("bulkstaff", "StaffPass123")
        entered_at = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(minutes=20)
        exited_at = entered_at + timedelta(minutes=10)

        with self.server.db_lock:
            conn = self.server.db_connect()
            for card_id in ("bulk-one", "bulk-two"):
                conn.execute(
                    """
                    INSERT INTO active_people (card_id, entered_at, entry_door_id, entry_door_name)
                    VALUES (?, ?, 'front-door', 'Front Door')
                    """,
                    (card_id, entered_at.isoformat()),
                )
                conn.execute(
                    """
                    INSERT INTO active_sessions (card_id, station_id, station_name, started_at)
                    VALUES (?, 'soldering', 'Soldering', ?)
                    """,
                    (card_id, entered_at.isoformat()),
                )
            conn.commit()
            conn.close()

        response = self.client.post(
            "/api/active-people/checkout-bulk",
            headers=self.auth(staff_token),
            json={"card_ids": ["bulk-one", "bulk-two"], "exited_at": exited_at.isoformat()},
        )
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        self.assertEqual(response.get_json()["checked_out_count"], 2)

        conn = sqlite3.connect(self.database_path)
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM active_people").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM active_sessions").fetchone()[0], 0)
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM audit_log WHERE action = 'people_bulk_checked_out'"
                ).fetchone()[0],
                1,
            )
        finally:
            conn.close()

    def test_admin_can_end_one_active_station_session(self):
        self.create_card("session-card", "B623", "Session User", "session@cpp.edu")
        started_at = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(minutes=10)
        ended_at = started_at + timedelta(minutes=8)
        with self.server.db_lock:
            conn = self.server.db_connect()
            cursor = conn.execute(
                """
                INSERT INTO active_sessions (card_id, station_id, station_name, started_at)
                VALUES (?, 'soldering', 'Soldering', ?)
                """,
                ("session-card", started_at.isoformat()),
            )
            session_id = cursor.lastrowid
            conn.commit()
            conn.close()

        response = self.client.post(
            f"/api/active-sessions/{session_id}/checkout",
            headers=self.auth(self.admin_token),
            json={"exited_at": ended_at.isoformat()},
        )
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        self.assertEqual(response.get_json()["event"]["action"], "station_manual_out")
        self.assertEqual(response.get_json()["event"]["duration_seconds"], 480)

        conn = sqlite3.connect(self.database_path)
        try:
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM active_sessions WHERE id = ?", (session_id,)).fetchone()[0],
                0,
            )
            self.assertEqual(
                conn.execute(
                    "SELECT action FROM audit_log WHERE target_id = ? ORDER BY id DESC LIMIT 1",
                    (str(session_id),),
                ).fetchone()[0],
                "station_session_manually_checked_out",
            )
        finally:
            conn.close()

    def test_admin_can_bulk_end_station_sessions(self):
        self.create_card("bulk-session-one", "B627", "Station One", "stationone@cpp.edu")
        self.create_card("bulk-session-two", "B628", "Station Two", "stationtwo@cpp.edu")
        started_at = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(minutes=10)
        ended_at = started_at + timedelta(minutes=7)
        with self.server.db_lock:
            conn = self.server.db_connect()
            session_ids = []
            for card_id in ("bulk-session-one", "bulk-session-two"):
                cursor = conn.execute(
                    """
                    INSERT INTO active_sessions (card_id, station_id, station_name, started_at)
                    VALUES (?, 'laser-cutting', 'Laser Cutting', ?)
                    """,
                    (card_id, started_at.isoformat()),
                )
                session_ids.append(cursor.lastrowid)
            conn.commit()
            conn.close()

        response = self.client.post(
            "/api/active-sessions/checkout-bulk",
            headers=self.auth(self.admin_token),
            json={"session_ids": session_ids, "exited_at": ended_at.isoformat()},
        )
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        self.assertEqual(response.get_json()["checked_out_count"], 2)

        conn = sqlite3.connect(self.database_path)
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM active_sessions").fetchone()[0], 0)
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM audit_log WHERE action = 'station_sessions_bulk_checked_out'"
                ).fetchone()[0],
                1,
            )
        finally:
            conn.close()

    def test_kit_card_then_user_card_checks_out_and_returns_kit(self):
        self.create_card("kit-user-card", "B629", "Kit User", "kituser@cpp.edu")
        with self.server.db_lock:
            conn = self.server.db_connect()
            conn.execute(
                "UPDATE kits SET card_id = ?, updated_at = ? WHERE id = 'marker-kit'",
                ("marker-kit-card", self.server.now_iso()),
            )
            conn.commit()
            conn.close()

        selected = self.swipe("marker-kit-card", "kit-checkout", "kit-select").get_json()
        self.assertTrue(selected["allowed"])
        self.assertEqual(selected["action"], "kit_pending_user")

        checkout = self.swipe("kit-user-card", "kit-checkout", "kit-user").get_json()
        self.assertTrue(checkout["allowed"])
        self.assertEqual(checkout["action"], "kit_checkout")

        selected_again = self.swipe("marker-kit-card", "kit-checkout", "kit-return-select").get_json()
        self.assertEqual(selected_again["action"], "kit_pending_user")
        returned = self.swipe("kit-user-card", "kit-checkout", "kit-return-user").get_json()
        self.assertTrue(returned["allowed"])
        self.assertEqual(returned["action"], "kit_return")

        conn = sqlite3.connect(self.database_path)
        try:
            checkout_row = conn.execute(
                "SELECT returned_at FROM kit_checkouts WHERE kit_id = 'marker-kit'"
            ).fetchone()
        finally:
            conn.close()
        self.assertTrue(checkout_row[0])

    def test_admin_can_delete_a_swipe_event(self):
        swipe = self.swipe("unknown-delete-card", "front-door", "delete-swipe-event")
        self.assertEqual(swipe.status_code, 200, swipe.get_data(as_text=True))
        with self.server.db_lock:
            conn = self.server.db_connect()
            swipe_event_id = conn.execute(
                "SELECT id FROM swipe_events WHERE event_id = 'delete-swipe-event'"
            ).fetchone()[0]
            conn.close()

        deleted = self.client.delete(
            f"/api/swipes/{swipe_event_id}",
            headers=self.auth(self.admin_token),
        )
        self.assertEqual(deleted.status_code, 200, deleted.get_data(as_text=True))

        conn = sqlite3.connect(self.database_path)
        try:
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM swipe_events WHERE id = ?", (swipe_event_id,)).fetchone()[0],
                0,
            )
            self.assertEqual(
                conn.execute(
                    "SELECT action FROM audit_log WHERE target_id = ? ORDER BY id DESC LIMIT 1",
                    (str(swipe_event_id),),
                ).fetchone()[0],
                "swipe_event_deleted",
            )
        finally:
            conn.close()

    def test_admin_can_edit_a_swipe_event(self):
        self.swipe("duplicate-event-card", "front-door", "same-event")
        swipe = self.swipe("edit-swipe-card", "front-door", "edit-swipe-event")
        self.assertEqual(swipe.status_code, 200, swipe.get_data(as_text=True))
        with self.server.db_lock:
            conn = self.server.db_connect()
            swipe_event_id = conn.execute(
                "SELECT id FROM swipe_events WHERE event_id = 'edit-swipe-event'"
            ).fetchone()[0]
            conn.close()

        edited = self.client.patch(
            f"/api/swipes/{swipe_event_id}",
            headers=self.auth(self.admin_token),
            json={
                "card_id": "edited-card",
                "station_id": "back-door",
                "station_name": "Back Door",
                "station_kind": "door",
                "timestamp": "2026-08-14T12:30:00+00:00",
                "action": "manual_edit",
                "allowed": False,
                "duration_seconds": 30,
                "active_users": 2,
                "warning": "manual_review",
                "details": "corrected by admin",
                "event_id": "edited-swipe-event",
            },
        )
        self.assertEqual(edited.status_code, 200, edited.get_data(as_text=True))

        conn = sqlite3.connect(self.database_path)
        try:
            row = conn.execute(
                """
                SELECT card_id, station_id, station_name, station_kind, action,
                       allowed, duration_seconds, active_users, warning, details,
                       event_id
                FROM swipe_events
                WHERE id = ?
                """,
                (swipe_event_id,),
            ).fetchone()
            self.assertEqual(row[0], "edited-card")
            self.assertEqual(row[1], "back-door")
            self.assertEqual(row[2], "Back Door")
            self.assertEqual(row[3], "door")
            self.assertEqual(row[4], "manual_edit")
            self.assertEqual(row[5], 0)
            self.assertEqual(row[6], 30)
            self.assertEqual(row[7], 2)
            self.assertEqual(row[8], "manual_review")
            self.assertEqual(row[9], "corrected by admin")
            self.assertEqual(row[10], "edited-swipe-event")
            self.assertEqual(
                conn.execute(
                    "SELECT action FROM audit_log WHERE target_id = ? ORDER BY id DESC LIMIT 1",
                    (str(swipe_event_id),),
                ).fetchone()[0],
                "swipe_event_edited",
            )
        finally:
            conn.close()

        with self.server.db_lock:
            conn = self.server.db_connect()
            self.server.log_event(
                conn,
                "duration-card",
                "laser-cutting",
                "Laser Cutting",
                "station",
                "station_in",
                event_time="2026-08-14T12:00:00+00:00",
            )
            self.server.log_event(
                conn,
                "duration-card",
                "laser-cutting",
                "Laser Cutting",
                "station",
                "station_out",
                duration_seconds=60,
                event_id="duration-out",
                event_time="2026-08-14T12:01:00+00:00",
            )
            duration_event_id = conn.execute(
                "SELECT id FROM swipe_events WHERE event_id = 'duration-out'"
            ).fetchone()[0]
            conn.commit()
            conn.close()

        recalculated = self.client.patch(
            f"/api/swipes/{duration_event_id}",
            headers=self.auth(self.admin_token),
            json={
                "card_id": "duration-card",
                "station_id": "laser-cutting",
                "station_name": "Laser Cutting",
                "station_kind": "station",
                "timestamp": "2026-08-14T12:10:00+00:00",
                "action": "station_out",
                "allowed": True,
                "duration_seconds": 60,
                "recalculate_duration": True,
                "active_users": 0,
                "warning": "",
                "details": "",
                "event_id": "duration-out",
            },
        )
        self.assertEqual(recalculated.status_code, 200, recalculated.get_data(as_text=True))
        conn = sqlite3.connect(self.database_path)
        try:
            self.assertEqual(
                conn.execute(
                    "SELECT duration_seconds FROM swipe_events WHERE id = ?",
                    (duration_event_id,),
                ).fetchone()[0],
                600,
            )
        finally:
            conn.close()

        duplicate = self.client.patch(
            f"/api/swipes/{swipe_event_id}",
            headers=self.auth(self.admin_token),
            json={
                "card_id": "edited-card",
                "station_id": "back-door",
                "station_name": "Back Door",
                "station_kind": "door",
                "timestamp": "2026-08-14T12:30:00+00:00",
                "action": "manual_edit",
                "allowed": True,
                "duration_seconds": "",
                "active_users": 0,
                "warning": "",
                "details": "",
                "event_id": "same-event",
            },
        )
        self.assertEqual(duplicate.status_code, 400)

    def test_staff_can_clear_live_warnings_without_deleting_swipe_history(self):
        self.create_card(
            "warning-staff-card",
            "B622",
            "Warning Staff",
            "warningstaff@cpp.edu",
            designation="Staff",
            login_role="staff",
            password="StaffPass123",
        )
        staff_token = self.login("warningstaff", "StaffPass123")
        warning_swipe = self.swipe("unknown-warning-card", "front-door", "warning-1")
        self.assertFalse(warning_swipe.get_json()["allowed"])

        before = self.client.get(
            "/api/dashboard", headers=self.auth(staff_token)
        ).get_json()
        self.assertEqual(len(before["warnings"]), 1)

        cleared = self.client.post(
            "/api/warnings/clear", headers=self.auth(staff_token), json={}
        )
        self.assertEqual(cleared.status_code, 200, cleared.get_data(as_text=True))
        self.assertEqual(cleared.get_json()["dismissed_count"], 1)

        after = self.client.get(
            "/api/dashboard", headers=self.auth(staff_token)
        ).get_json()
        self.assertEqual(after["warnings"], [])

        conn = sqlite3.connect(self.database_path)
        try:
            swipe_count = conn.execute(
                "SELECT COUNT(*) FROM swipe_events WHERE card_id = 'unknown-warning-card'"
            ).fetchone()[0]
            audit_action = conn.execute(
                "SELECT action FROM audit_log ORDER BY id DESC LIMIT 1"
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(swipe_count, 1)
        self.assertEqual(audit_action, "warnings_cleared")

    def test_station_usage_sorts_active_counts_then_default_display_order(self):
        with self.server.db_lock:
            conn = self.server.db_connect()
            conn.executemany(
                """
                INSERT INTO active_sessions (card_id, station_id, station_name, started_at)
                VALUES (?, ?, ?, ?)
                """,
                [
                    ("usage-1", "soldering", "Soldering", self.server.now_iso()),
                    ("usage-2", "soldering", "Soldering", self.server.now_iso()),
                    ("usage-3", "embroidery", "Embroidery", self.server.now_iso()),
                ],
            )
            rows = self.server.station_status_rows(conn)
            conn.close()

        self.assertEqual(
            [row["station_id"] for row in rows[:3]],
            ["soldering", "embroidery", "3d-printing"],
        )

    def test_canvas_tsv_import_and_card_assignment(self):
        headings = [
            "Email",
            "Student",
            "bid",
            *[column[0] for column in self.server.CERTIFICATION_IMPORT_COLUMNS],
        ]
        values = [
            "canvas@cpp.edu",
            "Last, First",
            "B700",
            "1",
            "",
            "",
            "1",
            "",
            "",
            "",
            "",
            "",
        ]
        tsv = "\t".join(headings) + "\n" + "\t".join(values) + "\n"
        imported = self.client.post(
            "/api/import/canvas",
            headers=self.auth(self.admin_token),
            json={"csv": tsv},
        )
        self.assertEqual(imported.status_code, 200, imported.get_data(as_text=True))
        imported_person = imported.get_json()["people"][0]
        self.assertEqual(imported_person["name"], "First Last")

        assigned = self.client.post(
            "/api/cards",
            headers=self.auth(self.admin_token),
            json={
                "card_id": "canvas-card",
                "person_ref": imported_person["person_ref"],
                "name": "",
                "email": "",
                "designation": "User",
                "active": True,
                "notes": "",
            },
        )
        self.assertEqual(assigned.status_code, 200, assigned.get_data(as_text=True))
        self.assertEqual(assigned.get_json()["people"], [])
        self.assertEqual(
            next(
                row["designation"]
                for row in assigned.get_json()["cards"]
                if row["card_id"] == "canvas-card"
            ),
            "User",
        )
        station_ids = {
            row["station_id"]
            for row in assigned.get_json()["certifications"]
            if row["card_id"] == "canvas-card" and row["active"]
        }
        self.assertEqual(station_ids, {"stickers", "3d-printing"})

    def test_staff_can_complete_canvas_sync_tasks_without_bronco_id(self):
        self.create_card(
            "canvas-staff-card",
            "B710",
            "Canvas Staff",
            "canvas.staff@cpp.edu",
            designation="Staff",
            login_role="Staff",
            password="StaffPass123",
        )
        self.create_card("canvas-user-card", "B711", "Canvas User", "canvas.user@cpp.edu")
        staff_token = self.login("canvas.staff", "StaffPass123")

        granted = self.client.post(
            "/api/certifications",
            headers=self.auth(self.admin_token),
            json={
                "card_id": "canvas-user-card",
                "station_id": "soldering",
                "active": True,
                "notes": "",
            },
        )
        self.assertEqual(granted.status_code, 200, granted.get_data(as_text=True))

        staff_data = self.client.get("/api/admin", headers=self.auth(staff_token))
        self.assertEqual(staff_data.status_code, 200, staff_data.get_data(as_text=True))
        task = staff_data.get_json()["canvas_sync_tasks"][0]
        self.assertIn("person_ref", task)
        self.assertNotIn("bronco_id", task)

        completed = self.client.post(
            "/api/canvas-sync-tasks/complete",
            headers=self.auth(staff_token),
            json={"person_ref": task["person_ref"], "station_id": task["station_id"]},
        )
        self.assertEqual(completed.status_code, 200, completed.get_data(as_text=True))
        self.assertEqual(completed.get_json()["canvas_sync_tasks"], [])

    def test_staff_can_designate_imported_person_as_staff_when_assigning_card(self):
        headings = [
            "Email",
            "Student",
            "bid",
            "Sticker Making - In Person (1253702)",
            "Button Making - In Person (1253671)",
            "Leather Work In-person Certification (1253687)",
            "3D Printing - In Person Component (1253668)",
            "Sewing Training - In Person (1253700)",
            "Soldering & Power Supply - In Person (1253701)",
            "Embroidery Training- In Person (1253680)",
            "Vinyl Cutting - In Person (1253709)",
            "Letterpress - In Person Component (1253691)",
        ]
        values = [
            "newstaff@cpp.edu",
            "Staff, New",
            "B701",
            "",
            "",
            "",
            "",
            "",
            "",
            "",
            "",
            "",
        ]
        imported = self.client.post(
            "/api/import/canvas",
            headers=self.auth(self.admin_token),
            json={"csv": "\t".join(headings) + "\n" + "\t".join(values) + "\n"},
        )
        self.assertEqual(imported.status_code, 200, imported.get_data(as_text=True))
        imported_person = imported.get_json()["people"][0]

        staff_card = self.create_card(
            "enrolling-staff-card",
            "B702",
            "Enrolling Staff",
            "enroller@cpp.edu",
            designation="Staff",
            login_role="staff",
            password="StaffPass123",
        )
        self.assertTrue(staff_card["ok"])
        staff_token = self.login("enroller", "StaffPass123")

        assigned = self.client.post(
            "/api/cards",
            headers=self.auth(staff_token),
            json={
                "card_id": "new-staff-card",
                "person_ref": imported_person["person_ref"],
                "name": "",
                "email": "",
                "designation": "Staff",
                "active": True,
                "notes": "",
            },
        )
        self.assertEqual(assigned.status_code, 200, assigned.get_data(as_text=True))
        card = next(
            row for row in assigned.get_json()["cards"]
            if row["card_id"] == "new-staff-card"
        )
        self.assertEqual(card["designation"], "Staff")

        with self.server.db_lock:
            conn = self.server.db_connect()
            person = self.server.person_row(conn, "B701")
            conn.close()
        self.assertEqual(person["designation"], "Staff")

    def test_deleted_unknown_card_only_reappears_after_a_new_swipe(self):
        self.swipe("pending-card", "front-door", "pending-before")
        pending = self.client.get(
            "/api/pending-cards", headers=self.auth(self.admin_token)
        ).get_json()
        self.assertEqual(pending["pending_count"], 1)

        self.create_card("pending-card", "B800", "Pending User", "pending@cpp.edu")
        deleted = self.client.delete(
            "/api/cards/pending-card", headers=self.auth(self.admin_token)
        )
        self.assertEqual(deleted.status_code, 200)
        after_delete = self.client.get(
            "/api/pending-cards", headers=self.auth(self.admin_token)
        ).get_json()
        self.assertEqual(after_delete["pending_count"], 0)

        self.swipe("pending-card", "front-door", "pending-after")
        after_new_swipe = self.client.get(
            "/api/pending-cards", headers=self.auth(self.admin_token)
        ).get_json()
        self.assertEqual(after_new_swipe["pending_count"], 1)

    def daytime_schedule(self):
        """Open 10 AM-3 PM every day, in the server's (UTC) time zone."""
        return patch.object(
            self.server,
            "load_space_schedule",
            return_value={
                "open_time": "10:00",
                "close_time": "15:00",
                "open_days": list(range(7)),
            },
        )

    def put_inside(self, card_id, entered_at, station_id=""):
        with self.server.db_lock:
            conn = self.server.db_connect()
            conn.execute(
                "INSERT INTO active_people VALUES (?, ?, 'front-door', 'Front Door')",
                (card_id, entered_at.isoformat()),
            )
            self.server.log_event(
                conn, card_id, "front-door", "Front Door", "door", "enter",
                event_time=entered_at.isoformat(),
            )
            if station_id:
                conn.execute(
                    """
                    INSERT INTO active_sessions
                        (card_id, station_id, station_name, started_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    (card_id, station_id, station_id, entered_at.isoformat()),
                )
            conn.commit()
            conn.close()

    def sweep(self, as_of):
        with self.server.db_lock:
            conn = self.server.db_connect()
            closed = self.server.close_forgotten_visits(conn, as_of)
            conn.commit()
            conn.close()
        return closed

    def events(self, card_id):
        conn = self.server.db_connect()
        rows = conn.execute(
            "SELECT * FROM swipe_events WHERE card_id = ? ORDER BY timestamp, id",
            (card_id,),
        ).fetchall()
        conn.close()
        return [dict(row) for row in rows]

    def test_forgotten_visits_close_after_grace_and_skip_usage_totals(self):
        self.create_card("forgot", "B900", "Forgot User", "forgot@cpp.edu")
        entered = datetime(2026, 11, 2, 11, 0, tzinfo=timezone.utc)
        with self.daytime_schedule():
            self.put_inside("forgot", entered, "soldering")
            self.assertEqual(self.sweep(entered.replace(hour=15, minute=29)), 0)
            self.assertEqual(self.sweep(entered.replace(hour=15, minute=30)), 2)
            self.assertEqual(self.sweep(entered.replace(hour=16)), 0)

        closed = [row for row in self.events("forgot") if row["action"] != "enter"]
        self.assertEqual(
            {row["action"] for row in closed}, {"auto_exit", "station_auto_out"}
        )
        for row in closed:
            self.assertEqual(row["warning"], "forgot_swipe_out")
            self.assertIsNone(row["duration_seconds"])
            self.assertEqual(row["timestamp"], "2026-11-02T15:30:00+00:00")

        conn = self.server.db_connect()
        summary = self.server.analytics_snapshot(conn, days=0)["summary"]
        conn.close()
        self.assertEqual(summary["completed_sessions"], 0)

        dashboard = self.client.get(
            "/api/dashboard", headers=self.auth(self.admin_token)
        ).get_json()
        self.assertEqual(dashboard["last_swipe_at"], entered.isoformat())

    def test_after_hours_roles_get_maximum_visit_length(self):
        self.create_card(
            "late-staff", "B901", "Late Staff", "late@cpp.edu", designation="Staff"
        )
        entered = datetime(2026, 11, 2, 11, 0, tzinfo=timezone.utc)
        with self.daytime_schedule():
            self.put_inside("late-staff", entered)
            self.assertEqual(self.sweep(entered.replace(hour=22)), 0)
            self.assertEqual(self.sweep(entered.replace(hour=23)), 1)

    def test_swipe_after_forgotten_visit_counts_as_new_entry(self):
        self.create_card("returning", "B902", "Returning User", "returning@cpp.edu")
        self.put_inside(
            "returning", datetime.now(timezone.utc) - timedelta(days=3)
        )
        result = self.swipe("returning", "front-door", "return-visit").get_json()
        self.assertEqual(result["action"], "enter")
        self.assertEqual(result["active_users"], 1)

    def test_queued_swipe_keeps_its_original_time(self):
        self.create_card("queued", "B903", "Queued User", "queued@cpp.edu")
        entered = self.swipe(
            "queued", "front-door", "queued-in", queued_seconds=3600
        ).get_json()
        age = datetime.now(timezone.utc) - datetime.fromisoformat(entered["timestamp"])
        self.assertAlmostEqual(age.total_seconds(), 3600, delta=10)
        left = self.swipe("queued", "front-door", "queued-out").get_json()
        self.assertEqual(left["action"], "exit")
        self.assertAlmostEqual(left["duration_seconds"], 3600, delta=10)
        for bad in (-1, "soon", True, 10**9):
            self.assertEqual(
                self.swipe(
                    "queued", "front-door", "bad", queued_seconds=bad
                ).status_code,
                400,
            )

    def test_late_swipe_out_replaces_automatic_checkout(self):
        self.create_card("late-exit", "B904", "Late Exit", "late-exit@cpp.edu")
        now = datetime.now(timezone.utc).replace(microsecond=0)
        self.put_inside("late-exit", now - timedelta(hours=14))
        self.assertEqual(self.sweep(now), 1)
        result = self.swipe(
            "late-exit", "front-door", "late-out", queued_seconds=13 * 3600
        ).get_json()
        self.assertEqual(result["action"], "exit")
        self.assertAlmostEqual(result["duration_seconds"], 3600, delta=10)
        self.assertEqual(
            [row["action"] for row in self.events("late-exit")], ["enter", "exit"]
        )
        conn = self.server.db_connect()
        self.assertEqual(self.server.building_active_count(conn), 0)
        conn.close()


if __name__ == "__main__":
    unittest.main()
