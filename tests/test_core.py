"""SQLite-isolated application and deterministic SGRE regression tests."""
import os
import re
import tempfile
import unittest
from io import BytesIO
from pathlib import Path
import json
from datetime import datetime, timedelta
import sqlite3
import sys
from unittest.mock import patch

TEST_DB=Path(tempfile.gettempdir())/f"skillgraph-test-{os.getpid()}.db"
os.environ["SKILLGRAPH_DB_MODE"]="sqlite"
os.environ["SKILLGRAPH_SQLITE_PATH"]=str(TEST_DB)
os.environ["SKILLGRAPH_SECRET"]="test-only-secret-key-never-use-in-production"

import app as skillgraph
from sgre import evaluate
from career_mlp import feature_names, profile_vector

class FakeCursor:
    def __init__(self): self.statement=""; self.params=(); self.result=None
    def execute(self,statement,params=()):
        self.statement=statement;self.params=params
        self.result={"id":41} if "RETURNING id" in statement else None
    def fetchone(self): return self.result
    def fetchall(self): return []

class FakeConnection:
    def __init__(self): self.last_cursor=FakeCursor()
    def cursor(self): return self.last_cursor
    def commit(self): pass
    def close(self): pass

class RecordingCursor:
    def __init__(self, owner): self.owner=owner; self.result=None
    def execute(self, statement, params=()):
        self.owner.statements.append(statement)
        self.result={"id":41} if "RETURNING id" in statement else None
    def fetchone(self): return self.result
    def fetchall(self): return []

class RecordingConnection:
    def __init__(self): self.statements=[]
    def cursor(self): return RecordingCursor(self)
    def commit(self): pass
    def close(self): pass

class SQLiteMigrationTarget:
    """SQLite-backed stand-in that exercises importer ordering/guards, not PG itself."""
    def __init__(self, connection): self.connection=connection
    def execute(self, statement, params=()):
        if statement.lstrip().upper().startswith("SELECT SETVAL("):
            return self.connection.execute("SELECT 1 AS ok")
        return self.connection.execute(statement,params)
    def commit(self): self.connection.commit()
    def close(self): self.connection.close()

class SkillGraphCoreTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        skillgraph.app.config.update(TESTING=True)

    @classmethod
    def tearDownClass(cls):
        for path in (TEST_DB,Path(str(TEST_DB)+"-wal"),Path(str(TEST_DB)+"-shm")):
            try: path.unlink()
            except FileNotFoundError: pass

    def setUp(self):
        self.client=skillgraph.app.test_client()

    def csrf(self, response):
        match=re.search(rb'name="csrf_token" value="([^"]+)"',response.data)
        self.assertIsNotNone(match,"POST form must render a CSRF token")
        return match.group(1).decode()

    def register_on(self, client, email, name="Test Student", password="test-password-123"):
        page=client.get("/register"); emails=[]
        def capture(to_email, subject, body, html=None):
            emails.append(body); return True,"Email sent."
        with patch.object(skillgraph,"send_email",side_effect=capture):
            result=client.post("/register",data={"csrf_token":self.csrf(page),"name":name,"email":email,"password":password})
        self.assertEqual(result.status_code,302)
        match=re.search(r"/verify-email/([A-Za-z0-9_-]+)",emails[0]); self.assertIsNotNone(match)
        verified=client.get("/verify-email/"+match.group(1)); self.assertEqual(verified.status_code,302)
        login_page=client.get("/login")
        signed=client.post("/login",data={"csrf_token":self.csrf(login_page),"email":email,"password":password})
        self.assertEqual(signed.status_code,302)
        return email

    def register(self, suffix="one"):
        return self.register_on(self.client,f"{suffix}@example.test")

    def test_database_health_and_explicit_postgres_requirement(self):
        response=self.client.get("/healthz")
        self.assertEqual(response.status_code,200)
        self.assertEqual(response.get_json(),{"status":"ok","database":"sqlite"})
        previous=(skillgraph.DB_MODE,skillgraph.DATABASE_URL)
        try:
            skillgraph.DB_MODE="postgres"; skillgraph.DATABASE_URL=""
            with self.assertRaisesRegex(RuntimeError,"SQLite fallback is disabled"):
                skillgraph.db()
        finally:
            skillgraph.DB_MODE,skillgraph.DATABASE_URL=previous

    def test_postgres_adapter_translates_schema_and_ids(self):
        raw=FakeConnection(); adapter=skillgraph.PostgresConnection(raw)
        adapter.execute("CREATE TABLE users(id INTEGER PRIMARY KEY AUTOINCREMENT, email TEXT)")
        self.assertIn("BIGSERIAL PRIMARY KEY",raw.last_cursor.statement)
        adapter.execute("ALTER TABLE documents ADD COLUMN checksum TEXT")
        self.assertIn("ADD COLUMN IF NOT EXISTS checksum",raw.last_cursor.statement)
        inserted=adapter.execute("INSERT INTO users(name) VALUES(?)",("Student",))
        self.assertIn("VALUES(%s) RETURNING id",raw.last_cursor.statement)
        self.assertEqual(inserted.lastrowid,41)

    def test_postgres_schema_translation_covers_all_tables(self):
        raw=RecordingConnection()
        previous=(skillgraph.DB_MODE,skillgraph.DATABASE_URL)
        try:
            skillgraph.DB_MODE="postgres"; skillgraph.DATABASE_URL="postgresql://test.invalid/skillgraph"
            with patch("psycopg.connect",return_value=raw), patch.dict(os.environ,{"SKILLGRAPH_ADMIN_EMAIL":"","SKILLGRAPH_ADMIN_PASSWORD":""}):
                skillgraph.init_db()
        finally:
            skillgraph.DB_MODE,skillgraph.DATABASE_URL=previous
        creates=[statement.upper() for statement in raw.statements if statement.upper().startswith("CREATE TABLE")]
        self.assertGreaterEqual(len(creates),14)
        self.assertTrue(any("USERS" in statement and "BIGSERIAL PRIMARY KEY" in statement for statement in creates))
        self.assertTrue(any("PROFILES" in statement and "BIGINT PRIMARY KEY" in statement for statement in creates))
        self.assertTrue(all("AUTOINCREMENT" not in statement for statement in creates))
        self.assertTrue(any("ADD COLUMN IF NOT EXISTS" in statement.upper() for statement in raw.statements))

    def test_sqlite_schema_is_repeatable_and_preserves_existing_rows(self):
        with tempfile.TemporaryDirectory(prefix="skillgraph-schema-") as folder:
            path=Path(folder)/"schema.db"; previous=skillgraph.DB
            try:
                skillgraph.DB=path; skillgraph.init_db()
                c=sqlite3.connect(path); c.execute("INSERT INTO users(name,email,password,created_at) VALUES(?,?,?,?)",("Schema Student","schema@example.test","hash","now")); c.commit(); c.close()
                skillgraph.init_db()
                c=sqlite3.connect(path)
                self.assertEqual(c.execute("SELECT name FROM users WHERE email='schema@example.test'").fetchone()[0],"Schema Student")
                tables={row[0] for row in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                c.close()
                self.assertTrue({"users","profiles","documents","analysis_history","progress"}.issubset(tables))
            finally: skillgraph.DB=previous

    def test_sqlite_to_postgres_migration_order_and_nonempty_guard(self):
        import migrate_sqlite_to_postgres as migration
        with tempfile.TemporaryDirectory(prefix="skillgraph-migrate-") as folder:
            root=Path(folder); source=root/"source.db"; target=root/"target.db"
            old_db,old_url,old_mode=skillgraph.DB,skillgraph.DATABASE_URL,skillgraph.DB_MODE
            try:
                skillgraph.DB_MODE="sqlite"; skillgraph.DB=source; skillgraph.init_db()
                c=sqlite3.connect(source)
                c.execute("INSERT INTO users(id,name,email,password,created_at) VALUES(5,'Migrated Student','migrated@example.test','hash','now')")
                c.execute("INSERT INTO profiles(user_id,updated_at,target_role) VALUES(5,'now','Python Developer')")
                c.execute("INSERT INTO skills(id,user_id,name,level) VALUES(9,5,'Python',70)"); c.commit(); c.close()
                skillgraph.DB=target; skillgraph.init_db(); skillgraph.DATABASE_URL="postgresql://test.invalid/skillgraph"
                def target_connection():
                    connection=sqlite3.connect(target); connection.row_factory=sqlite3.Row
                    connection.execute("PRAGMA foreign_keys=ON")
                    return SQLiteMigrationTarget(connection)
                with patch.object(migration.app,"db",side_effect=target_connection), patch.object(sys,"argv",["migrate_sqlite_to_postgres.py",str(source)]):
                    migration.main()
                    with self.assertRaises(SystemExit): migration.main()
                c=sqlite3.connect(target)
                self.assertEqual(c.execute("SELECT id,email FROM users").fetchone(),(5,"migrated@example.test"))
                self.assertEqual(c.execute("SELECT user_id,name,level FROM skills").fetchone(),(5,"Python",70))
                c.close()
            finally:
                skillgraph.DB,skillgraph.DATABASE_URL,skillgraph.DB_MODE=old_db,old_url,old_mode

    def test_register_login_profile_and_csrf(self):
        page=self.client.get("/register")
        rejected=self.client.post("/register",data={"name":"X","email":"x@x.test","password":"password123"})
        self.assertEqual(rejected.status_code,400)
        email=self.register("student")
        profile=self.client.get("/profile")
        self.assertEqual(profile.status_code,200)
        saved=self.client.post("/profile",data={"csrf_token":self.csrf(profile),"college":"Example Engineering College","branch":"CSE","year":"3","cgpa":"8.1","target_role":"Data Analyst","career_interest":"Analytics"})
        self.assertEqual(saved.status_code,302)
        self.assertEqual(self.client.get("/api/profile").get_json()["target_role"],"Data Analyst")
        c=skillgraph.db()
        user=c.execute("SELECT * FROM users WHERE email=?",(email,)).fetchone()
        self.assertIsNotNone(user)
        self.assertNotEqual(user["password"],"test-password-123")
        self.assertIsNotNone(c.execute("SELECT user_id FROM profiles WHERE user_id=?",(user["id"],)).fetchone())
        c.close()

        other=skillgraph.app.test_client()
        login_page=other.get("/login")
        signed=other.post("/login",data={"csrf_token":self.csrf(login_page),"email":email,"password":"test-password-123"})
        self.assertEqual(signed.status_code,302)
        self.assertEqual(other.get("/dashboard").status_code,200)
        dash=self.client.get("/dashboard")
        logout=self.client.post("/logout",data={"csrf_token":self.csrf(dash)})
        self.assertEqual(logout.status_code,302)
        self.assertEqual(self.client.get("/profile").status_code,302)

    def test_authenticated_navigation_and_all_read_pages(self):
        self.register("nav")
        paths=["/onboarding","/dashboard","/profile","/analysis","/roadmap","/career-explorer","/simulation",
               "/documents","/progress","/goals","/resources","/notifications","/activity",
               "/forgot-password","/report.csv","/api/analysis","/api/profile","/career/Python%20Developer"]
        for path in paths:
            with self.subTest(path=path):
                response=self.client.get(path)
                self.assertEqual(response.status_code,200)
        report=self.client.get("/report.csv")
        self.assertTrue(report.mimetype.startswith("text/csv"))
        self.assertIn(b"SkillGraph AI Career Report",report.data)
        c=skillgraph.db(); c.execute("UPDATE users SET name=? WHERE email=?",("=1+2","nav@example.test")); c.commit(); c.close()
        self.assertIn(b"'=1+2",self.client.get("/report.csv").data)
        dashboard=self.client.get("/dashboard")
        self.assertIn(b"Readiness Indicator",dashboard.data)
        self.assertIn(b"60% target threshold",dashboard.data)
        for label in (b"Dashboard",b"Profile",b"Analysis",b"Roadmap",b"Careers",b"Simulation",b"Documents",b"Progress",b"Goals"):
            self.assertIn(label,dashboard.data)
        self.assertEqual(self.client.get("/admin").status_code,403)

    def test_landing_counts_and_mobile_navigation_are_consistent(self):
        landing=self.client.get("/")
        self.assertEqual(landing.status_code,200)
        self.assertIn(str(len(skillgraph.ROLES)).encode(),landing.data)
        self.assertNotIn(b'class="score-ring">82%',landing.data)
        css=(Path(skillgraph.BASE)/"static"/"style.css").read_text(encoding="utf-8")
        self.assertIn("@media(max-width:1000px){.topbar",css)
        self.assertIn(".topbar nav{display:flex",css)

    def test_profile_forms_save_education_skill_project_and_internship(self):
        self.register("profileforms")
        page=self.client.get("/profile"); token=self.csrf(page)
        posts=[("/profile/education",{"degree":"B.Tech","institution":"Example College","year":"2026","score":"8.4"}),
               ("/profile/skill",{"name":"Python","level":"72"}),
               ("/profile/project",{"title":"Student Portal","description":"Built a portal","tech_stack":"Flask, PostgreSQL","status":"Completed"}),
               ("/profile/internship",{"company":"Example Labs","role":"Software Intern","duration":"6 weeks","description":"Built features"})]
        for path,fields in posts:
            with self.subTest(path=path):
                result=self.client.post(path,data={"csrf_token":token,**fields})
                self.assertEqual(result.status_code,302)
        c=skillgraph.db(); uid=c.execute("SELECT id FROM users WHERE email=?",("profileforms@example.test",)).fetchone()["id"]
        self.assertEqual(c.execute("SELECT COUNT(*) n FROM education WHERE user_id=?",(uid,)).fetchone()["n"],1)
        self.assertEqual(c.execute("SELECT COUNT(*) n FROM skills WHERE user_id=?",(uid,)).fetchone()["n"],1)
        self.assertEqual(c.execute("SELECT COUNT(*) n FROM projects WHERE user_id=?",(uid,)).fetchone()["n"],1)
        self.assertEqual(c.execute("SELECT COUNT(*) n FROM internships WHERE user_id=?",(uid,)).fetchone()["n"],1)
        skill_id=c.execute("SELECT id FROM skills WHERE user_id=?",(uid,)).fetchone()["id"]
        c.close()
        deleted=self.client.post(f"/delete/skills/{skill_id}",data={"csrf_token":token})
        self.assertEqual(deleted.status_code,302)
        c=skillgraph.db(); self.assertEqual(c.execute("SELECT COUNT(*) n FROM skills WHERE user_id=?",(uid,)).fetchone()["n"],0); c.close()

    def test_registration_requires_verification_and_blocks_login_and_legacy_session(self):
        page=self.client.get("/register"); token=self.csrf(page); messages=[]
        with patch.object(skillgraph,"send_email",side_effect=lambda to,subject,body,html=None:(messages.append(body) or True,"Email sent.")):
            created=self.client.post("/register",data={"csrf_token":token,"name":"Secure Student","email":"secure@example.test","password":"secure-password-123"})
        self.assertEqual(created.status_code,302)
        self.assertIn("verification-pending",created.location)
        cookies=created.headers.getlist("Set-Cookie")
        self.assertTrue(any("HttpOnly" in cookie and "SameSite=Lax" in cookie for cookie in cookies))
        self.assertIn(b"secure@example.test",self.client.get("/verification-pending").data)
        self.assertIn(b"15 minutes",self.client.get("/verification-pending").data)
        c=skillgraph.db(); user=c.execute("SELECT id,email_verified,password FROM users WHERE email=?",("secure@example.test",)).fetchone()
        self.assertEqual(user["email_verified"],0); self.assertNotEqual(user["password"],"secure-password-123")
        token_row=c.execute("SELECT token,expires_at FROM email_tokens WHERE user_id=? AND token_type='verify'",(user["id"],)).fetchone()
        self.assertNotRegex(messages[0],token_row["token"])
        self.assertAlmostEqual((datetime.fromisoformat(token_row["expires_at"])-datetime.now()).total_seconds(),900,delta=5)
        c.close()
        login_page=self.client.get("/login")
        blocked=self.client.post("/login",data={"csrf_token":self.csrf(login_page),"email":"secure@example.test","password":"secure-password-123"})
        self.assertIn("verification-pending",blocked.location)
        c=skillgraph.db(); self.assertEqual(c.execute("SELECT email_verified FROM users WHERE email=?",("secure@example.test",)).fetchone()["email_verified"],0); c.close()
        with self.client.session_transaction() as sess: sess["user_id"]=user["id"]
        protected=self.client.get("/dashboard")
        self.assertIn("verification-pending",protected.location)
        raw=re.search(r"/verify-email/([A-Za-z0-9_-]+)",messages[0]).group(1)
        verified=self.client.get("/verify-email/"+raw)
        self.assertIn("/login",verified.location)
        replay=self.client.get("/verify-email/"+raw)
        self.assertIn("/login",replay.location)
        login_page=self.client.get("/login")
        signed=self.client.post("/login",data={"csrf_token":self.csrf(login_page),"email":"secure@example.test","password":"secure-password-123"})
        self.assertEqual(signed.status_code,302)
        self.assertEqual(self.client.get("/profile").status_code,200)
        self.assertEqual(self.client.post("/logout").status_code,400)

    def test_verification_resend_invalidates_old_link_and_expired_link_is_rejected(self):
        page=self.client.get("/register"); first=[]
        with patch.object(skillgraph,"send_email",side_effect=lambda to,subject,body,html=None:(first.append(body) or True,"Email sent.")):
            self.client.post("/register",data={"csrf_token":self.csrf(page),"name":"Resend Student","email":"resend@example.test","password":"secure-password-123"})
        old=re.search(r"/verify-email/([A-Za-z0-9_-]+)",first[0]).group(1)
        pending=self.client.get("/verification-pending"); fresh=[]
        with patch.object(skillgraph,"send_email",side_effect=lambda to,subject,body,html=None:(fresh.append(body) or True,"Email sent.")):
            resent=self.client.post("/resend-verification",data={"csrf_token":self.csrf(pending),"email":"resend@example.test"})
        self.assertEqual(resent.status_code,302)
        new=re.search(r"/verify-email/([A-Za-z0-9_-]+)",fresh[0]).group(1)
        self.assertNotEqual(old,new)
        self.assertIn("verification-pending",self.client.get("/verify-email/"+old).location)
        self.assertIn("/login",self.client.get("/verify-email/"+new).location)
        c=skillgraph.db(); self.assertEqual(c.execute("SELECT email_verified FROM users WHERE email=?",("resend@example.test",)).fetchone()["email_verified"],1); c.close()

        page=self.client.get("/register"); expired_mail=[]
        with patch.object(skillgraph,"send_email",side_effect=lambda to,subject,body,html=None:(expired_mail.append(body) or True,"Email sent.")):
            self.client.post("/register",data={"csrf_token":self.csrf(page),"name":"Expired Student","email":"expired@example.test","password":"secure-password-123"})
        expired_token=re.search(r"/verify-email/([A-Za-z0-9_-]+)",expired_mail[0]).group(1)
        c=skillgraph.db(); c.execute("UPDATE email_tokens SET expires_at=? WHERE token_type='verify' AND user_id=(SELECT id FROM users WHERE email=?)",((datetime.now()-timedelta(minutes=1)).isoformat(),"expired@example.test")); c.commit(); c.close()
        expired=self.client.get("/verify-email/"+expired_token)
        self.assertIn("verification-pending",expired.location)
        c=skillgraph.db(); self.assertEqual(c.execute("SELECT email_verified FROM users WHERE email=?",("expired@example.test",)).fetchone()["email_verified"],0); c.close()

    def test_email_delivery_failure_keeps_account_and_duplicate_is_rejected(self):
        page=self.client.get("/register")
        with patch.object(skillgraph,"send_email",return_value=(False,"SMTP unavailable")):
            created=self.client.post("/register",data={"csrf_token":self.csrf(page),"name":"Mail Failure","email":"mailfailure@example.test","password":"secure-password-123"})
        self.assertIn("verification-pending",created.location)
        c=skillgraph.db(); user=c.execute("SELECT id,email_verified FROM users WHERE email=?",("mailfailure@example.test",)).fetchone()
        self.assertIsNotNone(user); self.assertEqual(user["email_verified"],0)
        self.assertEqual(c.execute("SELECT COUNT(*) n FROM email_tokens WHERE user_id=? AND token_type='verify'",(user["id"],)).fetchone()["n"],1); c.close()
        dup_page=self.client.get("/register")
        duplicate=self.client.post("/register",data={"csrf_token":self.csrf(dup_page),"name":"Mail Failure","email":"mailfailure@example.test","password":"secure-password-123"})
        self.assertIn("/register",duplicate.location)
        self.assertIn(b"Email already registered",self.client.get("/register").data)
        pending=self.client.get("/verification-pending"); known_token=self.csrf(pending)
        with patch.object(skillgraph,"send_email",return_value=(False,"SMTP unavailable")):
            known=self.client.post("/resend-verification",data={"csrf_token":known_token,"email":"mailfailure@example.test"})
        known_message=self.client.get(known.location).data
        unknown_page=self.client.get("/verification-pending"); unknown_token=self.csrf(unknown_page)
        unknown=self.client.post("/resend-verification",data={"csrf_token":unknown_token,"email":"missing-account@example.test"})
        unknown_message=self.client.get(unknown.location).data
        generic=b"If that address has an unverified account, a new verification email has been sent."
        self.assertIn(generic,known_message); self.assertIn(generic,unknown_message)

    def test_existing_verified_admin_can_still_sign_in(self):
        c=skillgraph.db(); cur=c.execute("INSERT INTO users(name,email,password,role,created_at,email_verified,verified_at) VALUES(?,?,?,?,?,?,?)",(
            "Existing Admin","legacy-admin@example.test",skillgraph.hash_password("admin-password-123"),"admin",datetime.now().isoformat(),1,datetime.now().isoformat()))
        uid=cur.lastrowid; c.execute("INSERT INTO profiles(user_id,updated_at) VALUES(?,?)",(uid,datetime.now().isoformat())); c.commit(); c.close()
        page=self.client.get("/login")
        result=self.client.post("/login",data={"csrf_token":self.csrf(page),"email":"legacy-admin@example.test","password":"admin-password-123"})
        self.assertEqual(result.status_code,302); self.assertIn("/admin",result.location); self.assertEqual(self.client.get("/admin").status_code,200)

    def test_password_recovery_csrf_and_generic_response(self):
        self.register("resetflow")
        page=self.client.get("/forgot-password"); token=self.csrf(page)
        self.assertEqual(self.client.post("/forgot-password",data={"email":"resetflow@example.test"}).status_code,400)
        known=self.client.post("/forgot-password",data={"csrf_token":token,"email":"resetflow@example.test"})
        self.assertEqual(known.status_code,302)
        known_page=self.client.get("/login")
        self.assertIn(b"If the account exists, a password reset email has been sent.",known_page.data)
        c=skillgraph.db(); reset_token=c.execute("SELECT token FROM email_tokens WHERE user_id=(SELECT id FROM users WHERE email=?) AND token_type='reset' ORDER BY id DESC LIMIT 1",("resetflow@example.test",)).fetchone()["token"]; c.close()
        reset_page=self.client.get(f"/reset-password/{reset_token}")
        reset=self.client.post(f"/reset-password/{reset_token}",data={"csrf_token":self.csrf(reset_page),"password":"new-secure-password-456"})
        self.assertEqual(reset.status_code,302)
        retry=skillgraph.app.test_client(); login_page=retry.get("/login")
        self.assertEqual(retry.post("/login",data={"csrf_token":self.csrf(login_page),"email":"resetflow@example.test","password":"new-secure-password-456"}).status_code,302)
        unknown_page=self.client.get("/forgot-password"); unknown_token=self.csrf(unknown_page)
        unknown=self.client.post("/forgot-password",data={"csrf_token":unknown_token,"email":"missing@example.test"})
        self.assertEqual(unknown.status_code,302)
        self.assertIn(b"If the account exists, a password reset email has been sent.",self.client.get("/login").data)

    def test_career_selection_compares_role_and_persists_target(self):
        self.register("career")
        comparison=self.client.get("/career/Data%20Analyst")
        self.assertEqual(comparison.status_code,200)
        self.assertIn(b"Data Analyst",comparison.data)
        selected=self.client.post("/career/Data%20Analyst/select",data={"csrf_token":self.csrf(comparison)})
        self.assertEqual(selected.status_code,302)
        self.assertEqual(self.client.get("/api/profile").get_json()["target_role"],"Data Analyst")

    def test_progress_updates_are_owned_persistent_and_idempotent(self):
        self.register("progress")
        page=self.client.get("/progress")
        token=self.csrf(page)
        form={"csrf_token":token,"item":"Python","category":"Skill","status":"In Progress","percent":"35"}
        self.assertEqual(self.client.post("/progress",data=form).status_code,200)
        form["percent"]="55"
        self.assertEqual(self.client.post("/progress",data=form).status_code,200)
        c=skillgraph.db(); uid=c.execute("SELECT id FROM users WHERE email=?",("progress@example.test",)).fetchone()["id"]
        row=c.execute("SELECT * FROM progress WHERE user_id=? AND item='Python'",(uid,)).fetchone()
        self.assertEqual(row["percent"],55)
        self.assertEqual(c.execute("SELECT COUNT(*) AS n FROM progress WHERE user_id=? AND item='Python'",(uid,)).fetchone()["n"],1)
        c.close()
        update=self.client.post(f"/progress/{row['id']}",data={"csrf_token":token,"status":"Completed","percent":"80"})
        self.assertEqual(update.status_code,302)
        c=skillgraph.db(); row=c.execute("SELECT status,percent FROM progress WHERE id=?",(row["id"],)).fetchone(); c.close()
        self.assertEqual((row["status"],row["percent"]),("Completed",100))
        roadmap=self.client.get("/roadmap")
        self.assertEqual(roadmap.status_code,200)
        self.assertIn(b"Completed",roadmap.data)

    def test_career_explorer_renders_configurable_catalogue(self):
        self.register("explorer")
        response=self.client.get("/career-explorer")
        self.assertEqual(response.status_code,200)
        self.assertIn(b"Data Analyst",response.data)
        self.assertIn(b"not a live job-market feed",response.data)

    def test_goals_create_update_and_enforce_ownership(self):
        self.register("goal")
        page=self.client.get("/goals"); token=self.csrf(page)
        created=self.client.post("/goals",data={"csrf_token":token,"title":"Build Python portfolio","description":"Complete two projects"})
        self.assertEqual(created.status_code,200)
        c=skillgraph.db(); uid=c.execute("SELECT id FROM users WHERE email=?",("goal@example.test",)).fetchone()["id"]
        goal=c.execute("SELECT * FROM goals WHERE user_id=?",(uid,)).fetchone(); c.close()
        updated=self.client.post(f"/goals/{goal['id']}",data={"csrf_token":token,"title":"Build data portfolio","description":"Complete three projects","status":"In Progress"})
        self.assertEqual(updated.status_code,302)
        stranger=skillgraph.app.test_client()
        self.register_on(stranger,"other-goal@example.test","Other","test-password-456")
        self.assertEqual(stranger.post(f"/goals/{goal['id']}",data={"csrf_token":self.csrf(stranger.get('/goals')),"title":"Hijack","status":"Completed"}).status_code,404)
        c=skillgraph.db(); row=c.execute("SELECT title,status FROM goals WHERE id=?",(goal["id"],)).fetchone(); c.close()
        self.assertEqual((row["title"],row["status"]),("Build data portfolio","In Progress"))

    def test_document_upload_validates_type_and_blocks_duplicate_content(self):
        self.register("upload")
        page=self.client.get("/documents"); token=self.csrf(page)
        with patch.object(skillgraph,"extract_document_text",return_value=("Certificate of Training Python","unit test text")):
            result=self.client.post("/documents",data={"csrf_token":token,"doc_type":"Certificate","file":(BytesIO(b"%PDF-1.4\nsame-file-content"),"first.pdf")},content_type="multipart/form-data")
            self.assertEqual(result.status_code,302)
            repeated=self.client.post("/documents",data={"csrf_token":token,"doc_type":"Certificate","file":(BytesIO(b"%PDF-1.4\nsame-file-content"),"renamed.pdf")},content_type="multipart/form-data")
            self.assertEqual(repeated.status_code,302)
            invalid=self.client.post("/documents",data={"csrf_token":token,"doc_type":"Other","file":(BytesIO(b"bad"),"payload.exe")},content_type="multipart/form-data")
            self.assertEqual(invalid.status_code,302)
            disguised=self.client.post("/documents",data={"csrf_token":token,"doc_type":"Certificate","file":(BytesIO(b"not a PDF"),"fake.pdf")},content_type="multipart/form-data")
            self.assertEqual(disguised.status_code,302)
        c=skillgraph.db(); doc=c.execute("SELECT * FROM documents WHERE original_name='first.pdf'").fetchone(); c.close()
        self.assertIsNotNone(doc)
        file_response=self.client.get("/uploads/"+doc["stored_name"])
        self.assertEqual(file_response.status_code,200); file_response.close()
        with patch.object(skillgraph,"extract_document_text",return_value=("Certificate of Training Python","unit test text")):
            retry=self.client.post(f"/documents/{doc['id']}/reanalyze",data={"csrf_token":token})
        self.assertEqual(retry.status_code,302)
        fields=json.loads(doc["extracted_data"])
        selection={"csrf_token":token,"field":[str(index) for index in range(len(fields))]}
        selection.update({f"value_{index}":field["value"] for index,field in enumerate(fields)})
        confirmed=self.client.post(f"/documents/{doc['id']}/confirm",data=selection)
        self.assertEqual(confirmed.status_code,302)
        c=skillgraph.db(); uid=c.execute("SELECT id FROM users WHERE email=?",("upload@example.test",)).fetchone()["id"]
        self.assertEqual(c.execute("SELECT COUNT(*) AS n FROM documents WHERE user_id=?",(uid,)).fetchone()["n"],1);c.close()
        self.assertIn(b"Certificate of Training Python",self.client.get("/documents").data)
        for path in skillgraph.UPLOAD_DIR.glob("*first.pdf"):
            try:path.unlink()
            except OSError:pass

    def test_upload_is_private_to_document_owner(self):
        self.register("owner")
        filename="test-private-document.pdf"
        saved=skillgraph.UPLOAD_DIR/filename
        saved.write_bytes(b"test")
        try:
            c=skillgraph.db()
            uid=c.execute("SELECT id FROM users WHERE email=?",("owner@example.test",)).fetchone()["id"]
            c.execute("INSERT INTO documents(user_id,original_name,stored_name,doc_type,extracted_text,extracted_skills,uploaded_at,size) VALUES(?,?,?,?,?,?,?,?)",
                      (uid,"private.pdf",filename,"Other","","[]","2026-10-10",4)); c.commit(); c.close()
            owned_response=self.client.get("/uploads/"+filename)
            self.assertEqual(owned_response.status_code,200)
            owned_response.close()
            outsider=skillgraph.app.test_client()
            outsider_email="outsider@example.test"
            self.register_on(outsider,outsider_email,"Outsider","test-password-456")
            self.assertEqual(outsider.get("/uploads/"+filename).status_code,404)
        finally:
            try: saved.unlink()
            except FileNotFoundError: pass

    def test_analysis_history_and_progress_are_persisted(self):
        self.register("history")
        response=self.client.get("/analysis")
        self.assertEqual(response.status_code,200)
        self.assertIn(b"60% skill match",response.data)
        c=skillgraph.db()
        uid=c.execute("SELECT id FROM users WHERE email=?",("history@example.test",)).fetchone()["id"]
        self.assertEqual(c.execute("SELECT COUNT(*) AS n FROM analysis_history WHERE user_id=?",(uid,)).fetchone()["n"],1)
        c.close()
        self.assertIn(b"Recent Analysis History",self.client.get("/dashboard").data)

    def test_document_classification_and_field_extraction(self):
        text="""Certificate of Training\nPresented to\nNARLAKONDA PRUDVI SAI YADAV\nfor successfully completing the 6-week\nIBM SkillsBuild Data Analytics with AI Internship Program\n17 August 2026 to 30 September 2026\nUnique ID: IBMACBHDAI1646\nPython Data Analytics"""
        self.assertEqual(skillgraph.classify_document(text),"Certificate")
        fields=skillgraph.extract_structured(text,"Certificate")
        values={item["key"]:item["value"] for item in fields}
        self.assertEqual(values["recipient_name"],"NARLAKONDA PRUDVI SAI YADAV")
        self.assertIn("credential_id",values)
        self.assertIn("skills",values)

    def test_embedded_scanned_pdf_and_image_ocr_paths(self):
        tesseract=Path(r"C:\Program Files\Tesseract-OCR\tesseract.exe")
        if not (skillgraph.PdfReader and skillgraph.Image and skillgraph.pytesseract and skillgraph.fitz and tesseract.is_file()):
            self.skipTest("PDF/image OCR dependencies or Tesseract are not installed")
        from PIL import Image, ImageDraw, ImageFont
        with tempfile.TemporaryDirectory(prefix="skillgraph-ocr-") as folder, patch.dict(os.environ,{"TESSERACT_CMD":str(tesseract)}):
            skillgraph.tesseract_status.cache_clear()
            root=Path(folder)
            text_pdf=root/"embedded.pdf"
            doc=skillgraph.fitz.open(); page=doc.new_page(); page.insert_text((50,80),"Selectable text PDF SkillGraph verification"); doc.save(text_pdf); doc.close()
            text,method=skillgraph.extract_document_text(text_pdf)
            self.assertIn("Selectable text PDF",text)
            self.assertIn("embedded text",method)

            font_path=Path(os.environ.get("WINDIR",r"C:\Windows"))/"Fonts"/"arial.ttf"
            try: font=ImageFont.truetype(str(font_path),96)
            except OSError: font=ImageFont.load_default()
            image=Image.new("RGB",(2200,700),"white"); draw=ImageDraw.Draw(image)
            draw.text((100,140),"SKILLGRAPH OCR VERIFIED",font=font,fill="black")
            draw.text((100,330),"CERTIFICATE TEXT 2026",font=font,fill="black")
            png=root/"scan.png"; jpg=root/"scan.jpg"
            image.save(png); image.save(jpg,quality=95)
            for path in (png,jpg):
                with self.subTest(image=path.suffix):
                    found,method=skillgraph.extract_document_text(path)
                    self.assertIn("SKILLGRAPH",found.upper())
                    self.assertIn("Tesseract OCR",method)

            scanned_pdf=root/"scanned.pdf"
            doc=skillgraph.fitz.open(); page=doc.new_page(width=612,height=792); page.insert_image(page.rect,filename=str(png)); doc.save(scanned_pdf); doc.close()
            found,method=skillgraph.extract_document_text(scanned_pdf)
            self.assertIn("SKILLGRAPH",found.upper())
            self.assertIn("Tesseract OCR",method)
        skillgraph.tesseract_status.cache_clear()

    def test_sgre_scores_are_bounded_explainable_and_deterministic(self):
        first=evaluate("Python Developer",skillgraph.ROLES,{"Python":80,"SQL":50},8.5,1,1,2)
        second=evaluate("Python Developer",skillgraph.ROLES,{"Python":80,"SQL":50},8.5,1,1,2)
        self.assertEqual(first,second)
        self.assertTrue(0<=first["match"]<=100)
        self.assertTrue(0<=first["readiness"]<=100)
        self.assertIn("sum(role skill weight",first["formula"]["skill_match"])
        self.assertTrue(all("reason" in gap for gap in first["gaps"]))
        self.assertEqual(len(first["recommendations"]),len({r["title"] for r in first["recommendations"]}))

    def test_saved_learning_progress_changes_gap_priority_without_claiming_skill_growth(self):
        base=evaluate("Python Developer",skillgraph.ROLES,{})
        active_skill=base["gaps"][-1]["skill"]
        updated=evaluate("Python Developer",skillgraph.ROLES,{},progress_items=[{"item":active_skill,"status":"In Progress","percent":40}])
        tracked=next(item for item in updated["gaps"] if item["skill"]==active_skill)
        original=next(item for item in base["gaps"] if item["skill"]==active_skill)
        self.assertEqual(tracked["level"],original["level"])
        self.assertEqual((tracked["learning_status"],tracked["learning_percent"]),("In Progress",40))
        self.assertGreater(tracked["priority"],original["priority"])

    def test_career_simulation_is_hypothetical_and_does_not_write_profile(self):
        self.register("simulation")
        before=skillgraph.db()
        uid=before.execute("SELECT id FROM users WHERE email=?",("simulation@example.test",)).fetchone()["id"]
        old_profile=before.execute("SELECT target_role,cgpa FROM profiles WHERE user_id=?",(uid,)).fetchone()
        old_skills=before.execute("SELECT COUNT(*) n FROM skills WHERE user_id=?",(uid,)).fetchone()["n"]
        before.close()
        response=self.client.get("/simulation")
        self.assertEqual(response.status_code,200)
        token=self.csrf(response)
        simulated=self.client.post("/simulation",data={"csrf_token":token,"role":"Python Developer","skill_0":"90","projects":"5","internships":"2","certificates":"3"})
        self.assertEqual(simulated.status_code,200)
        self.assertIn(b"HYPOTHETICAL ONLY",simulated.data)
        after=skillgraph.db()
        self.assertEqual(after.execute("SELECT COUNT(*) n FROM skills WHERE user_id=?",(uid,)).fetchone()["n"],old_skills)
        profile=after.execute("SELECT target_role,cgpa FROM profiles WHERE user_id=?",(uid,)).fetchone()
        self.assertEqual(tuple(profile),tuple(old_profile));after.close()

    def test_mlp_feature_vector_is_stable_and_uses_normalized_skill_names(self):
        names=feature_names(skillgraph.ROLES)
        vector=profile_vector(skillgraph.ROLES,{"python":75},8.2,2,1,3)
        self.assertEqual(len(names),len(vector))
        self.assertEqual(vector[names.index("cgpa")],8.2)
        self.assertEqual(vector[names.index("skill::Python")],75)

if __name__=="__main__": unittest.main(verbosity=2)
