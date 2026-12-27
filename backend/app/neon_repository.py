"""Neon PostgreSQL persistence; Supabase remains the Auth and Storage provider.

Only this server has the database URL. SQL values are parameterized, table/column
identifiers come from fixed repository methods, and multi-row operations commit
or roll back together. The API remains responsible for care-circle authorization.
"""
from contextlib import contextmanager
from datetime import datetime, timezone, timedelta
from enum import Enum
from typing import Any
from uuid import UUID
import logging

import psycopg
from psycopg import sql
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool, PoolTimeout

from app.config import settings
from app.models import (
    Attempt, AuditEvent, Child, ConsentRecord, CurriculumWord, Message, Note,
    PlanTarget, ProgressSnapshot, Session, TherapyPlan, TonguePlacement, User, Role,
)
from app.repository import (
    Repository, SupabaseRepository, RepositoryError, RepositoryConflictError,
    RepositoryConsentError, RepositoryUnavailableError, RepositorySchemaError,
    DuplicateUserError, OrganizationNotFoundError,
)
from app.services.adaptive import select_tier
from app.services.mastery import average, update_mastery
from app.services.consent import recording_allowed

logger = logging.getLogger(__name__)


def _adapt(value):
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, dict):
        return Jsonb(value)
    return value


class NeonRepository(Repository):
    def __init__(self, database_url=None, *, gateway=None, pool_size=None):
        self.gateway = gateway if gateway is not None else SupabaseRepository()
        self.pool = ConnectionPool(
            conninfo=database_url or settings.database_url or "",
            min_size=0, max_size=pool_size or settings.database_pool_size,
            timeout=10, open=False,
            kwargs={"row_factory": dict_row, "prepare_threshold": None, "connect_timeout": 8},
        )
        self.pool.open(wait=False)

    def close(self):
        self.pool.close()

    @contextmanager
    def _connection(self):
        try:
            with self.pool.connection() as conn:
                yield conn
        except (psycopg.errors.UndefinedTable, psycopg.errors.UndefinedColumn,
                psycopg.errors.UndefinedFunction) as exc:
            raise RepositorySchemaError("A required PostgreSQL migration is missing") from exc
        except (psycopg.errors.UniqueViolation, psycopg.errors.SerializationFailure,
                psycopg.errors.DeadlockDetected) as exc:
            raise RepositoryConflictError("The database rejected a duplicate or concurrent write") from exc
        except (PoolTimeout, psycopg.OperationalError) as exc:
            raise RepositoryUnavailableError("PostgreSQL is temporarily unavailable") from exc
        except psycopg.Error as exc:
            raise RepositoryError("PostgreSQL operation failed") from exc

    @staticmethod
    def _insert(conn, table, obj, exclude=()):
        data = obj.model_dump(mode="python", exclude=set(exclude))
        fields = list(data)
        query = sql.SQL("INSERT INTO {} ({}) VALUES ({})").format(
            sql.Identifier("public", table), sql.SQL(",").join(map(sql.Identifier, fields)),
            sql.SQL(",").join(sql.Placeholder() for _ in fields),
        )
        conn.execute(query, [_adapt(data[field]) for field in fields])

    @staticmethod
    def _update(conn, table, obj, exclude=()):
        data = obj.model_dump(mode="python", exclude={"id", *exclude})
        fields = list(data)
        query = sql.SQL("UPDATE {} SET {} WHERE id = %s").format(
            sql.Identifier("public", table),
            sql.SQL(",").join(sql.SQL("{} = %s").format(sql.Identifier(f)) for f in fields),
        )
        result = conn.execute(query, [_adapt(data[field]) for field in fields] + [obj.id])
        if result.rowcount != 1:
            raise RepositoryConflictError("The record is no longer available")

    def _rows(self, model, table, where="", params=(), order=""):
        # where/order are private, fixed SQL fragments in methods below.
        query = sql.SQL("SELECT * FROM {}").format(sql.Identifier("public", table))
        if where:
            query += sql.SQL(" WHERE " + where)
        if order:
            query += sql.SQL(" ORDER BY " + order)
        with self._connection() as conn:
            return [model.model_validate(row) for row in conn.execute(query, params).fetchall()]

    def _single(self, model, table, record_id):
        rows = self._rows(model, table, "id = %s", (record_id,))
        return rows[0] if rows else None

    def _add(self, table, obj):
        with self._connection() as conn:
            self._insert(conn, table, obj)
        return obj

    def _edit(self, table, obj, exclude=()):
        with self._connection() as conn:
            self._update(conn, table, obj, exclude)
        return obj

    def _delete(self, table, record_id):
        with self._connection() as conn:
            conn.execute(sql.SQL("DELETE FROM {} WHERE id=%s").format(sql.Identifier("public", table)), (record_id,))

    def check_schema(self):
        expected = ("organizations","users","children","caregiver_child","therapy_plans","therapy_plan_targets",
                    "sessions","attempts","progress_snapshots","therapist_notes","messages","audit_logs",
                    "words","consents","tongue_placements","organization_members")
        with self._connection() as conn:
            actual = conn.execute("""SELECT table_name FROM information_schema.tables
                WHERE table_schema='public' AND table_name=ANY(%s)""",(list(expected),)).fetchall()
            if {row["table_name"] for row in actual} != set(expected):
                raise RepositorySchemaError("Required application tables are missing")
            conn.execute("SELECT sort_order FROM public.therapy_plan_targets LIMIT 0")
            if not conn.execute("SELECT 1 FROM public.words WHERE active LIMIT 1").fetchone():
                raise RepositorySchemaError("The practice curriculum is not initialized")

    def organization_exists(self, organization_id):
        with self._connection() as conn:
            return conn.execute("SELECT 1 FROM public.organizations WHERE id=%s", (organization_id,)).fetchone() is not None

    def _users(self, where="", params=()):
        query = """SELECT u.*, c.id AS child_id FROM public.users u
                   LEFT JOIN public.children c ON c.user_id = u.id"""
        if where:
            query += " WHERE " + where
        with self._connection() as conn:
            return [User.model_validate(row) for row in conn.execute(query, params).fetchall()]

    def users(self):
        return self._users()

    def users_for_organization(self, organization_id, role=None):
        if role is None:
            return self._users("u.organization_id=%s", (organization_id,))
        return self._users("u.organization_id=%s AND u.role=%s", (organization_id,role.value))

    def user_by_email(self, organization_id, email):
        rows = self._users("u.organization_id=%s AND lower(u.email)=lower(%s)", (organization_id, email.strip()))
        return rows[0] if rows else None

    def get_user(self, user_id):
        rows = self._users("u.id=%s", (user_id,))
        return rows[0] if rows else None

    def create_user(self, user, password):
        if not self.organization_exists(user.organization_id):
            raise OrganizationNotFoundError("The registration organization is not configured")
        if self._users("lower(u.email)=lower(%s) OR lower(u.username)=lower(%s)", (user.email, user.username)):
            raise DuplicateUserError("An account with that email or username already exists")
        auth = self.gateway._auth_request("POST", "admin/users", json={
            "email": user.email, "password": password, "email_confirm": True,
            "user_metadata": {"name": user.name, "role": user.role.value},
        })
        if not auth.get("id"):
            raise RepositoryError("Auth provider did not return a user ID")
        user.id = UUID(str(auth["id"]))
        try:
            with self._connection() as conn:
                self._insert(conn, "users", user, ("child_id",))
                conn.execute("INSERT INTO public.organization_members(organization_id,user_id) VALUES (%s,%s)",
                             (user.organization_id, user.id))
        except Exception as exc:
            # Separate services cannot share a transaction: compensate only after
            # checking whether the profile actually exists (commit may be uncertain).
            try:
                if self.get_user(user.id) is None:
                    self.gateway._auth_request("DELETE", f"admin/users/{user.id}")
            except Exception:
                logger.exception("Account provisioning requires reconciliation")
            if isinstance(exc, RepositoryConflictError):
                raise DuplicateUserError("An account with that email or username already exists") from exc
            raise
        return user

    def authenticate(self, identifier, password):
        rows = self._users("lower(u.email)=lower(%s) OR lower(u.username)=lower(%s)",
                           (identifier.strip(), identifier.strip()))
        if len(rows) != 1:
            return None
        user = rows[0]
        try:
            result = self.gateway._auth_request("POST", "token", json={"email": user.email, "password": password},
                                                 params={"grant_type": "password"})
        except RepositoryUnavailableError:
            raise
        except RepositoryError:
            return None
        if str(result.get("user", {}).get("id")) != str(user.id):
            return None
        return user

    def delete_user(self, user_id):
        self._delete("users", user_id)
        self.gateway._auth_request("DELETE", f"admin/users/{user_id}")

    def _children(self, where="", params=(), conn=None):
        query = """SELECT c.*, ARRAY(SELECT cc.caregiver_id FROM public.caregiver_child cc
                   WHERE cc.child_id=c.id ORDER BY cc.caregiver_id) AS caregiver_ids FROM public.children c"""
        if where:
            query += " WHERE " + where
        if conn is not None:
            return [Child.model_validate(row) for row in conn.execute(query, params).fetchall()]
        with self._connection() as connection:
            return self._children(where, params, connection)

    def children(self):
        return self._children()

    def children_for_organization(self, organization_id):
        return self._children("c.organization_id=%s", (organization_id,))

    def children_for_therapist(self, therapist_id):
        return self._children("c.therapist_id=%s", (therapist_id,))

    def children_for_caregiver(self, caregiver_id):
        return self._children("EXISTS(SELECT 1 FROM public.caregiver_child cc WHERE cc.child_id=c.id AND cc.caregiver_id=%s)", (caregiver_id,))

    def get_child(self, child_id):
        rows = self._children("c.id=%s", (child_id,))
        return rows[0] if rows else None

    @staticmethod
    def _replace_caregivers(conn, child):
        conn.execute("DELETE FROM public.caregiver_child WHERE child_id=%s", (child.id,))
        for caregiver_id in set(child.caregiver_ids):
            result = conn.execute("""INSERT INTO public.caregiver_child(child_id,caregiver_id)
                SELECT %s,id FROM public.users WHERE id=%s AND organization_id=%s AND role IN ('caregiver', 'therapist') AND id <> %s""",
                (child.id, caregiver_id, child.organization_id, child.therapist_id))
            if result.rowcount != 1:
                raise RepositoryConflictError("The caregiver is no longer available")

    def add_child(self, child):
        with self._connection() as conn:
            self._insert(conn, "children", child, ("caregiver_ids",))
            self._replace_caregivers(conn, child)
        return child

    def update_child(self, child):
        # Profile/relationship edits must never overwrite concurrently updated
        # clinical progress values from another request.
        with self._connection() as conn:
            current = conn.execute("SELECT mastery,adherence,last_practice FROM public.children WHERE id=%s FOR UPDATE",
                                   (child.id,)).fetchone()
            if current is None:
                raise RepositoryConflictError("Child no longer exists")
            self._update(conn, "children", child, ("caregiver_ids", "mastery", "adherence", "last_practice"))
            self._replace_caregivers(conn, child)
            child.mastery, child.adherence = float(current["mastery"]), float(current["adherence"])
            child.last_practice = current["last_practice"]
        return child

    def link_child_user(self, child_id, user_id):
        with self._connection() as conn:
            result = conn.execute("""UPDATE public.children c SET user_id=u.id FROM public.users u
                WHERE c.id=%s AND u.id=%s AND u.role='child' AND c.organization_id=u.organization_id""",
                (child_id, user_id))
            if result.rowcount != 1:
                raise RepositoryConflictError("Child account could not be linked")

    def delete_child(self, child_id):
        self._delete("children", child_id)

    def _plans(self, where="", params=(), conn=None):
        if conn is None:
            with self._connection() as connection:
                return self._plans(where, params, connection)
        query = "SELECT p.* FROM public.therapy_plans p"
        if where:
            query += " WHERE " + where
        rows = conn.execute(query, params).fetchall()
        if not rows:
            return []
        targets = conn.execute("""SELECT t.therapy_plan_id,t.target_sound,t.position,
            ARRAY(SELECT w.word FROM unnest(t.word_ids) WITH ORDINALITY AS x(id,ord)
                  JOIN public.words w ON w.id=x.id ORDER BY x.ord) AS words
            FROM public.therapy_plan_targets t WHERE t.therapy_plan_id=ANY(%s)
            ORDER BY t.sort_order,t.id""", ([row["id"] for row in rows],)).fetchall()
        grouped = {}
        for target in targets:
            grouped.setdefault(target["therapy_plan_id"], []).append(PlanTarget(
                sound=target["target_sound"], position=target["position"], words=target["words"]))
        return [TherapyPlan.model_validate({**row, "targets": grouped.get(row["id"], [])}) for row in rows]

    def plans(self):
        return self._plans()

    def get_plan(self, plan_id):
        rows = self._plans("p.id=%s", (plan_id,))
        return rows[0] if rows else None

    def plans_for_child(self, child_id):
        return self._plans("p.child_id=%s", (child_id,))

    def plans_for_therapist(self, therapist_id):
        return self._plans("p.therapist_id=%s", (therapist_id,))

    @staticmethod
    def _replace_targets(conn, plan):
        conn.execute("DELETE FROM public.therapy_plan_targets WHERE therapy_plan_id=%s", (plan.id,))
        for target_index, target in enumerate(plan.targets):
            rows = conn.execute("""SELECT id,word FROM public.words WHERE active AND target_sound=%s
                   AND word_position=%s AND lower(word)=ANY(%s)""",
                   (target.sound, target.position, [word.lower() for word in target.words])).fetchall()
            lookup = {row["word"].lower(): row["id"] for row in rows}
            if any(word.lower() not in lookup for word in target.words):
                raise RepositoryConflictError("A plan word is no longer available")
            conn.execute("""INSERT INTO public.therapy_plan_targets(therapy_plan_id,target_sound,position,word_ids,sort_order)
                VALUES (%s,%s,%s,%s,%s)""", (plan.id,target.sound,target.position,[lookup[word.lower()] for word in target.words],target_index))

    def add_plan(self, plan):
        with self._connection() as conn:
            conn.execute("SELECT id FROM public.children WHERE id=%s FOR UPDATE", (plan.child_id,))
            conn.execute("UPDATE public.therapy_plans SET active=false WHERE child_id=%s AND active", (plan.child_id,))
            self._insert(conn,"therapy_plans",plan,("targets",))
            self._replace_targets(conn,plan)
        return plan

    def update_plan(self, plan):
        with self._connection() as conn:
            conn.execute("SELECT id FROM public.children WHERE id=%s FOR UPDATE", (plan.child_id,))
            self._update(conn,"therapy_plans",plan,("targets",))
            self._replace_targets(conn,plan)
        return plan

    def deactivate_plan(self, plan_id):
        with self._connection() as conn:
            conn.execute("UPDATE public.therapy_plans SET active=false WHERE id=%s", (plan_id,))

    def attempts(self): return self._rows(Attempt,"attempts",order="created_at,id")
    def attempts_for_child(self, child_id): return self._rows(Attempt,"attempts","child_id=%s",(child_id,),"created_at,id")
    def get_attempt(self, attempt_id): return self._single(Attempt,"attempts",attempt_id)
    def sessions(self): return self._rows(Session,"sessions",order="started_at,id")
    def sessions_for_child(self, child_id): return self._rows(Session,"sessions","child_id=%s",(child_id,),"started_at,id")
    def get_session(self, session_id): return self._single(Session,"sessions",session_id)
    def progress_snapshots(self): return self._rows(ProgressSnapshot,"progress_snapshots",order="created_at,id")
    def snapshots_for_child(self, child_id): return self._rows(ProgressSnapshot,"progress_snapshots","child_id=%s",(child_id,),"created_at,id")
    def notes(self): return self._rows(Note,"therapist_notes",order="created_at,id")
    def get_note(self, note_id): return self._single(Note,"therapist_notes",note_id)
    def notes_for_child(self, child_id): return self._rows(Note,"therapist_notes","child_id=%s",(child_id,),"created_at,id")
    def messages(self): return self._rows(Message,"messages",order="created_at,id")
    def messages_for_child(self, child_id): return self._rows(Message,"messages","child_id=%s",(child_id,),"created_at,id")
    def curriculum(self): return self._rows(CurriculumWord,"words",order="target_sound,word_position,word")
    def audits(self): return self._rows(AuditEvent,"audit_logs",order="timestamp,id")
    def audits_for_organization(self, organization_id): return self._rows(AuditEvent,"audit_logs","organization_id=%s",(organization_id,),"timestamp,id")
    def tongue_placements(self): return self._rows(TonguePlacement,"tongue_placements",order="target_sound,title")
    def consents(self): return self._rows(ConsentRecord,"consents",order="created_at,id")
    def consents_for_child(self, child_id): return self._rows(ConsentRecord,"consents","child_id=%s",(child_id,),"created_at,id")

    def add_session(self, session): return self._add("sessions",session)
    def update_session(self, session): return self._edit("sessions",session)
    def add_attempt(self, attempt): return self._add("attempts",attempt)
    def add_progress_snapshot(self, snapshot): return self._add("progress_snapshots",snapshot)
    def add_note(self, note): return self._add("therapist_notes",note)
    def update_note(self, note): return self._edit("therapist_notes",note)
    def delete_note(self, note_id): return self._delete("therapist_notes",note_id)
    def add_message(self, message): return self._add("messages",message)
    def add_audit(self, audit): return self._add("audit_logs",audit)
    def add_tongue_placement(self, placement): return self._add("tongue_placements",placement)
    def update_tongue_placement(self, placement): return self._edit("tongue_placements",placement)

    def add_consent(self, consent):
        with self._connection() as conn:
            conn.execute("SELECT id FROM public.children WHERE id=%s FOR UPDATE", (consent.child_id,))
            self._insert(conn,"consents",consent)
        return consent

    def persist_attempt_transaction(self, attempt, child, plan, snapshot, audit):
        # Serializes progress updates per child: current database state, not the
        # stale API-side calculation, determines the next mastery and snapshots.
        with self._connection() as conn:
            locked = conn.execute("SELECT id FROM public.children WHERE id=%s AND active FOR UPDATE", (child.id,)).fetchone()
            if not locked:
                raise RepositoryConflictError("Child is no longer active")
            fresh = self._children("c.id=%s", (child.id,), conn)[0]
            actor = conn.execute("SELECT role,organization_id FROM public.users WHERE id=%s", (audit.actor_user_id,)).fetchone()
            linked = conn.execute("SELECT user_id FROM public.children WHERE id=%s", (child.id,)).fetchone()
            if not actor or actor["organization_id"] != fresh.organization_id or not (
                actor["role"] in {"caregiver", "therapist"} and audit.actor_user_id in fresh.caregiver_ids
                and fresh.therapist_id != audit.actor_user_id
                or actor["role"] == "child" and linked["user_id"] == audit.actor_user_id
            ):
                raise RepositoryConflictError("Care-circle access changed")
            session = conn.execute("SELECT * FROM public.sessions WHERE id=%s AND child_id=%s FOR UPDATE",
                                   (attempt.session_id,child.id)).fetchone()
            if not session or session["completed_at"] is not None:
                raise RepositoryConflictError("Practice session is no longer active")
            if conn.execute("SELECT 1 FROM public.attempts WHERE id=%s", (attempt.id,)).fetchone():
                raise RepositoryConflictError("This assessment has already been recorded")
            consent_rows = conn.execute("SELECT * FROM public.consents WHERE child_id=%s", (child.id,)).fetchall()
            if not recording_allowed([ConsentRecord.model_validate(row) for row in consent_rows]):
                raise RepositoryConsentError("Caregiver recording consent is required")
            active = self._plans("p.child_id=%s AND p.active", (child.id,), conn)
            if not active or active[0].id != plan.id:
                raise RepositoryConflictError("The active therapy plan changed; reload practice")
            current = active[0]
            if not any(t.sound==attempt.target_sound and t.position.casefold()==attempt.word_position.casefold()
                       and any(w.casefold()==attempt.word.casefold() for w in t.words) for t in current.targets):
                raise RepositoryConflictError("The assigned practice target changed")
            if conn.execute("""SELECT 1 FROM public.attempts WHERE session_id=%s AND lower(word)=lower(%s)
                AND target_sound=%s AND lower(word_position)=lower(%s) AND created_at >= %s""",
                (attempt.session_id,attempt.word,attempt.target_sound,attempt.word_position,attempt.created_at-timedelta(seconds=10))).fetchone():
                raise RepositoryConflictError("Duplicate attempt submission")
            self._insert(conn,"attempts",attempt)
            # Compute aggregate scores in PostgreSQL; retrieve only the five newest
            # scores and the last seven days of practice for adherence.
            avg = conn.execute("SELECT avg(score) AS value FROM public.attempts WHERE child_id=%s", (child.id,)).fetchone()["value"]
            recent = conn.execute("SELECT score FROM public.attempts WHERE child_id=%s ORDER BY created_at DESC,id DESC LIMIT 5", (child.id,)).fetchall()
            dates = conn.execute("""SELECT DISTINCT (created_at AT TIME ZONE 'UTC')::date AS day
                 FROM public.attempts WHERE child_id=%s AND created_at >= %s""",
                 (child.id,attempt.created_at-timedelta(days=7))).fetchall()
            today = datetime.now(timezone.utc).date()
            days = {r["day"] for r in dates if today-timedelta(days=6) <= r["day"] <= today}
            child.mastery = update_mastery(fresh.mastery,attempt.score)
            child.adherence = round(min(100.0,len(days)/current.cadence_per_week*100),2)
            child.last_practice = max(attempt.created_at, fresh.last_practice or attempt.created_at)
            plan.adaptive_recommended_tier = select_tier(child.mastery).recommended_tier
            plan.tier, plan.therapist_override_tier = current.tier,current.therapist_override_tier
            snapshot.mastery, snapshot.average_score = child.mastery,float(avg or 0)
            snapshot.recent_average = average([float(r["score"]) for r in recent])
            snapshot.current_tier, snapshot.recommended_tier = current.effective_tier,plan.adaptive_recommended_tier
            conn.execute("UPDATE public.children SET mastery=%s,adherence=%s,last_practice=%s WHERE id=%s",
                         (child.mastery,child.adherence,child.last_practice,child.id))
            conn.execute("UPDATE public.therapy_plans SET adaptive_recommended_tier=%s WHERE id=%s",
                         (plan.adaptive_recommended_tier.value,plan.id))
            self._insert(conn,"progress_snapshots",snapshot)
            self._insert(conn,"audit_logs",audit)
        return attempt

    def store_audio(self, object_name, audio_bytes, content_type):
        return self.gateway.store_audio(object_name,audio_bytes,content_type)

    def delete_audio(self, object_name):
        return self.gateway.delete_audio(object_name)

    def signed_audio_url(self, object_name):
        return self.gateway.signed_audio_url(object_name)

    def read_audio(self, object_name):
        return self.gateway.read_audio(object_name)
