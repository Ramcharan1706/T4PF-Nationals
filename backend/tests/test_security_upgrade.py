from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

from app import auth, main
from app.config import settings
from app.local_auth import create_access_token, create_realtime_ticket, decode_access_token, decode_scoring_token
from app.models import ConsentRecord, Role, User
from app.providers.pronunciation import LocalPronunciationScorer
from app.repository import InMemoryRepository
from app.services.consent import recording_allowed


@pytest.fixture()
def live_fixture(monkeypatch):
    repo = InMemoryRepository()
    monkeypatch.setattr(main, "repository", repo)
    monkeypatch.setattr(auth, "repository", repo)
    monkeypatch.setattr(settings, "demo_mode", False)
    caregiver = next(user for user in repo.users() if user.role == Role.caregiver)
    child_user = next(user for user in repo.users() if user.role == Role.child)
    therapist = next(user for user in repo.users() if user.role == Role.therapist)
    clients = {role: {"Authorization": f"Bearer {create_access_token(user)}"} for role,user in
               (("caregiver",caregiver),("child",child_user),("therapist",therapist))}
    return TestClient(main.app), repo, caregiver, child_user, clients


def test_token_purpose_is_enforced():
    user = User(name="Test",email="test@example.test",role=Role.caregiver,organization_id=uuid4())
    assert decode_access_token(create_access_token(user)) == user.id
    with pytest.raises(ValueError):
        decode_access_token(create_realtime_ticket(user))


def test_consent_latest_revocation_and_expiration():
    now = datetime.now(timezone.utc)
    args = dict(child_id=uuid4(),organization_id=uuid4(),granted_by=uuid4(),consent_type="speech_recording")
    grant = ConsentRecord(**args,granted=True,created_at=now-timedelta(seconds=1))
    revoke = ConsentRecord(**args,granted=False,created_at=now)
    expired = ConsentRecord(**args,granted=True,expires_at=now-timedelta(seconds=1))
    assert not recording_allowed([])
    assert recording_allowed([grant],now)
    assert not recording_allowed([grant,revoke],now)
    assert not recording_allowed([expired],now)


def test_consent_and_untrusted_transcript_are_enforced(live_fixture, monkeypatch):
    client, repo, caregiver, child_user, headers = live_fixture
    child_id = str(child_user.child_id)
    session = client.post(f"/api/sessions?child_id={child_id}",headers=headers["child"]).json()["id"]
    data = {"child_id":child_id,"session_id":session,"word":"sun","target_sound":"/s/","client_transcription":"sun"}
    endpoint = f"/api/children/{child_id}/consent"
    files = {"audio":("practice.webm",b"fake","audio/webm")}
    assert client.post("/api/attempts/score-preview",data=data,files=files,headers=headers["child"]).status_code == 403
    assert client.post(endpoint,data={"consent_type":"speech_recording","granted":"true"},headers=headers["therapist"]).status_code == 403
    assert client.post(endpoint,data={"consent_type":"speech_recording","granted":"true"},headers=headers["caregiver"]).status_code == 201
    async def fail(_audio): raise RuntimeError("Speech provider unavailable")
    monkeypatch.setattr(main,"hosted_whisper_provider",None)
    monkeypatch.setattr(main.whisper_provider,"transcribe",fail)
    assert client.post("/api/attempts/score-preview",data=data,files=files,headers=headers["child"]).status_code == 503
    async def success(_audio): return "sun"
    monkeypatch.setattr(main.whisper_provider,"transcribe",success)
    response = client.post("/api/attempts/score-preview",data=data,files=files,headers=headers["child"])
    assert response.status_code == 200, response.text
    assessment = response.json()
    assert assessment["clinicalStatus"] == "practice/transcription-heuristic"
    token = assessment["scoringToken"]
    assert decode_scoring_token(token)["sub"] == str(child_user.id)
    payload = {"child_id":child_id,"session_id":session,"word":"sun","target_sound":"/s/","scoring_token":token}
    assert client.post("/api/attempts",json=payload,headers=headers["caregiver"]).status_code == 422
    accepted = client.post("/api/attempts",json=payload,headers=headers["child"])
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["attempt"]["id"] == decode_scoring_token(token)["jti"]
    assert client.post("/api/attempts",json=payload,headers=headers["child"]).status_code == 409
    assert client.post(endpoint,data={"consent_type":"speech_recording","granted":"false"},headers=headers["caregiver"]).status_code == 201
    assert client.get(f"/api/children/{child_id}/recording-consent",headers=headers["child"]).json() == {"granted":False}
    assert client.post("/api/attempts/score-preview",data=data,files=files,headers=headers["child"]).status_code == 403


def test_pronunciation_heuristic_does_not_claim_phoneme_measurement():
    scorer = LocalPronunciationScorer()
    one = scorer.score(word="sun",target_sound="/s/",audio_bytes=b"a",transcription="sun")
    two = scorer.score(word="sun",target_sound="/s/",audio_bytes=b"much-longer",transcription="sun")
    assert one.overall_score == two.overall_score == 100
    assert one.phonemes == []
    assert scorer.score(word="sun",target_sound="/s/",audio_bytes=b"a",transcription="").overall_score == 0


def test_therapist_registration_needs_invite_in_production(live_fixture,monkeypatch):
    client, *_ = live_fixture
    monkeypatch.setattr(settings,"environment","production")
    monkeypatch.setattr(settings,"therapist_invite_code","clinic-invitation")
    payload = {"name":"Test Therapist","email":"invited@example.test","password":"LongPassword123","role":"therapist"}
    assert client.post("/api/auth/register",json=payload).status_code == 403
    assert client.post("/api/auth/register",json={**payload,"therapist_invite_code":"wrong"}).status_code == 403
    assert client.post("/api/auth/register",json={**payload,"therapist_invite_code":"clinic-invitation"}).status_code == 201
