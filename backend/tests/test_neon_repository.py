"""Integration tests run only with a dedicated local/disposable PostgreSQL test database."""
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone
from pathlib import Path
from uuid import UUID, uuid4
import os

import pytest

from app.models import (Attempt, AuditEvent, Child, ConsentRecord, Message,
                        Note, PlanTarget, ProgressSnapshot, Role, Session, TherapyPlan, Tier, User)
from app.repository import DuplicateUserError, RepositoryConflictError, RepositoryConsentError
from app.services.mastery import update_mastery

TEST_URL = os.getenv("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not TEST_URL, reason="Set TEST_DATABASE_URL to a disposable *_test PostgreSQL database")
ORG = UUID("11111111-1111-1111-1111-111111111111")


class FakeAuthStorage:
    """No network or real identities; external provider boundary simulated."""
    def __init__(self):
        self.accounts = {}
        self.audio = {}

    def _auth_request(self, method, path, *, json=None, params=None):
        if path == "admin/users":
            uid = str(uuid4())
            self.accounts[json["email"]] = (uid, json["password"])
            return {"id": uid}
        if path == "token":
            uid,pwd = self.accounts[json["email"]]
            if pwd != json["password"]:
                from app.repository import RepositoryError
                raise RepositoryError("Invalid credentials")
            return {"user": {"id":uid}}
        if method == "DELETE":
            self.accounts = {key:value for key,value in self.accounts.items() if value[0] != path.split("/")[-1]}
            return {}
        raise AssertionError("Unexpected Auth operation")

    def store_audio(self,name,data,content_type): self.audio[name]=data; return name
    def delete_audio(self,name): self.audio.pop(name,None)
    def read_audio(self,name): return (self.audio[name], "audio/webm") if name in self.audio else None
    def signed_audio_url(self,name): return "https://storage.example.test/" + name


@pytest.fixture(scope="module")
def neon():
    import psycopg
    from app.neon_repository import NeonRepository
    with psycopg.connect(TEST_URL,autocommit=True) as conn:
        if not conn.info.dbname.endswith("_test"):
            pytest.fail("TEST_DATABASE_URL must point to a disposable database ending in _test")
        for _ in range(2):
            for path in sorted((Path(__file__).resolve().parents[2]/"neon"/"migrations").glob("*.sql")):
                conn.execute(path.read_text(),prepare=False)
    repo = NeonRepository(TEST_URL,gateway=FakeAuthStorage(),pool_size=4)
    yield repo
    repo.close()


def setup_child(repo):
    def user(role):
        name = uuid4().hex
        return repo.create_user(User(name=role.value,email=f"{name}@example.test",username=name,role=role,organization_id=ORG),"test-password")
    therapist = user(Role.therapist)
    caregiver = user(Role.caregiver)
    child_user = user(Role.child)
    child = repo.add_child(Child(name="Integration fixture",age=7,organization_id=ORG,therapist_id=therapist.id,caregiver_ids=[caregiver.id]))
    repo.link_child_user(child.id,child_user.id)
    plan = repo.add_plan(TherapyPlan(child_id=child.id,therapist_id=therapist.id,targets=[PlanTarget(sound="/s/",words=["sun","sock"]),PlanTarget(sound="/r/",words=["red"])],tier=Tier.whole_word,review_date=date.today()))
    session = repo.add_session(Session(child_id=child.id))
    repo.add_consent(ConsentRecord(child_id=child.id,organization_id=ORG,granted_by=caregiver.id,consent_type="speech_recording",granted=True))
    return therapist,caregiver,child_user,child,plan,session


def test_migrations_and_repository_crud(neon):
    neon.check_schema()
    assert neon.organization_exists(ORG)
    assert len(neon.curriculum()) >= 30
    assert len({(w.word,w.target_sound,w.word_position) for w in neon.curriculum()}) == len(neon.curriculum())
    therapist,caregiver,child_user,child,plan,session = setup_child(neon)
    assert neon.authenticate(caregiver.username,"test-password").id == caregiver.id
    assert neon.authenticate(caregiver.username,"wrong-password") is None
    with pytest.raises(DuplicateUserError):
        neon.create_user(User(name="Duplicate",email=caregiver.email.upper(),role=Role.caregiver,organization_id=ORG),"test-password")
    assert neon.get_user(child_user.id).child_id == child.id
    assert neon.get_child(child.id).caregiver_ids == [caregiver.id]
    assert any(c.id == child.id for c in neon.children_for_caregiver(caregiver.id))
    assert any(u.id == caregiver.id for u in neon.users_for_organization(ORG,Role.caregiver))
    assert neon.get_plan(plan.id).targets[0].words == ["sun","sock"]
    assert neon.get_plan(plan.id).targets[1].sound == "/r/"
    assert neon.get_session(session.id).child_id == child.id
    message = neon.add_message(Message(child_id=child.id,sender_user_id=therapist.id,recipient_user_id=caregiver.id,body="Synthetic integration message"))
    assert neon.messages_for_child(child.id)[0].id == message.id
    note=neon.add_note(Note(child_id=child.id,therapist_id=therapist.id,note="Synthetic integration note"))
    note.note="Updated note"
    neon.update_note(note)
    assert neon.notes_for_child(child.id)[0].note == "Updated note"
    neon.delete_note(note.id)
    assert neon.notes_for_child(child.id) == []
    replacement=neon.add_plan(plan.model_copy(update={"id":uuid4()}))
    assert sum(p.active for p in neon.plans_for_child(child.id)) == 1
    assert neon.get_plan(replacement.id).active
    assert not neon.get_plan(plan.id).active


def test_attempt_concurrency_idempotency_and_consent(neon):
    therapist,caregiver,child_user,child,plan,session = setup_child(neon)
    def submit(word,score,id=None):
        attempt = Attempt(id=id or uuid4(),child_id=child.id,session_id=session.id,word=word,target_sound="/s/",score=score,transcription_status="complete",scoring_status="complete")
        snapshot = ProgressSnapshot(child_id=child.id,mastery=0,average_score=0,recent_average=0,current_tier=Tier.whole_word,recommended_tier=Tier.whole_word)
        audit = AuditEvent(organization_id=ORG,actor_user_id=child_user.id,action="Recorded speech attempt",resource_type="attempt",resource_id=attempt.id)
        return neon.persist_attempt_transaction(attempt,child.model_copy(deep=True),plan.model_copy(deep=True),snapshot,audit)
    with ThreadPoolExecutor(max_workers=2) as executor:
        first=executor.submit(submit,"sun",60)
        second=executor.submit(submit,"sock",80)
        a,b=first.result(),second.result()
    assert len(neon.attempts_for_child(child.id)) == 2
    assert neon.get_child(child.id).mastery in (update_mastery(update_mastery(0,60),80), update_mastery(update_mastery(0,80),60))
    snapshots = neon.snapshots_for_child(child.id)
    assert len(snapshots) == 2
    assert sorted(s.average_score for s in snapshots)[-1] >= 70
    assert any(s.average_score == 70 and s.recent_average == 70 for s in snapshots)
    with pytest.raises(RepositoryConflictError): submit("sun",60,a.id)
    assert len(neon.attempts_for_child(child.id)) == 2
    neon.add_consent(ConsentRecord(child_id=child.id,organization_id=ORG,granted_by=caregiver.id,consent_type="speech_recording",granted=False))
    with pytest.raises(RepositoryConsentError): submit("sun",95)
    assert len(neon.attempts_for_child(child.id)) == 2


def test_therapist_can_be_linked_as_caregiver_in_neon(neon):
    from app.repository import RepositoryConflictError
    therapist, caregiver, _, child, _, _ = setup_child(neon)
    identifier = uuid4().hex
    linked = neon.create_user(User(name="Dual workspace", email=f"{identifier}@example.test", username=identifier, role=Role.therapist, organization_id=ORG), "test-password")
    child.caregiver_ids.append(linked.id)
    neon.update_child(child)
    assert neon.user_by_email(ORG, linked.email.upper()).id == linked.id
    assert neon.user_by_email(uuid4(), linked.email) is None
    assert linked.id in neon.get_child(child.id).caregiver_ids
    assert any(item.id == child.id for item in neon.children_for_caregiver(linked.id))
    assert neon.get_user(linked.id).role == Role.therapist
    child.caregiver_ids.append(therapist.id)
    with pytest.raises(RepositoryConflictError):
        neon.update_child(child)
    assert therapist.id not in neon.get_child(child.id).caregiver_ids
    child.caregiver_ids = [caregiver.id]
    neon.update_child(child)
    assert child.id not in [item.id for item in neon.children_for_caregiver(linked.id)]

def test_dual_workspace_practice_and_audio_via_neon(neon, monkeypatch):
    from fastapi.testclient import TestClient
    from app import auth, main
    from app.config import settings
    from app.local_auth import create_access_token
    therapist, caregiver, _, child, _, session = setup_child(neon)
    key = uuid4().hex
    dual = neon.create_user(User(name="Linked therapist",email=f"{key}@example.test",username=key,role=Role.therapist,organization_id=ORG),"test-password")
    child.caregiver_ids.append(dual.id)
    neon.update_child(child)
    monkeypatch.setattr(main, "repository", neon)
    monkeypatch.setattr(auth, "repository", neon)
    monkeypatch.setattr(settings, "demo_mode", False)
    monkeypatch.setattr(main, "_rate_limit_buckets", {})
    monkeypatch.setattr(main, "hosted_whisper_provider", None)
    async def speech(_audio): return "sun"
    monkeypatch.setattr(main.whisper_provider, "transcribe", speech)
    client = TestClient(main.app)
    headers = {"Authorization":f"Bearer {create_access_token(dual)}"}
    data = {"child_id":str(child.id),"session_id":str(session.id),"word":"sun","target_sound":"/s/"}
    files = {"audio":("practice.webm",b"synthetic","audio/webm")}
    assert client.post("/api/attempts/score-preview",data=data,files=files,headers=headers).status_code == 403
    switched = client.post("/api/auth/workspace",json={"role":"caregiver"},headers=headers)
    assert switched.status_code == 200, switched.text
    active = {"Authorization":f"Bearer {switched.json()['access_token']}"}
    scoring = client.post("/api/attempts/score-preview", data=data, files=files, headers=active)
    assert scoring.status_code == 200, scoring.text
    submitted = client.post("/api/attempts", json={**data,"scoring_token":scoring.json()["scoringToken"]}, headers=active)
    assert submitted.status_code == 200, submitted.text
    assert submitted.json()["mastery"] > 0
    attempt_id = submitted.json()["attempt"]["id"]
    recording = f"/api/attempts/{attempt_id}/audio"
    assert client.get(recording,headers=active).content == b"synthetic"
    assert client.get(recording,headers={"Authorization":f"Bearer {create_access_token(therapist)}"}).content == b"synthetic"
    child = neon.get_child(child.id)
    child.caregiver_ids = [caregiver.id]
    neon.update_child(child)
    assert client.get(recording,headers=active).status_code == 403
