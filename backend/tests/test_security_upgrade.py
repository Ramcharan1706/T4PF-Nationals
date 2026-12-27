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
    monkeypatch.setattr(main, "_rate_limit_buckets", {})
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
    attempt_id = accepted.json()["attempt"]["id"]
    recorded = client.get(f"/api/attempts/{attempt_id}/audio", headers=headers["therapist"])
    assert recorded.status_code == 200
    assert recorded.content == b"fake"
    assert recorded.headers["content-type"] == "audio/webm"
    assert recorded.headers["cache-control"] == "private, no-store"
    listed = client.get(f"/api/children/{child_id}/attempts", headers=headers["therapist"]).json()
    item = next(a for a in listed if a["id"] == attempt_id)
    assert item["audio_available"] and item["audio_path"] is None
    outsider = repo.create_user(User(name="Unlinked", email="unlinked@example.test", username="unlinked", role=Role.caregiver, organization_id=caregiver.organization_id), "test-password")
    assert client.get(f"/api/attempts/{attempt_id}/audio", headers={"Authorization":f"Bearer {create_access_token(outsider)}"}).status_code == 403
    assert client.post(endpoint,data={"consent_type":"speech_recording","granted":"false"},headers=headers["caregiver"]).status_code == 201
    assert client.get(f"/api/children/{child_id}/recording-consent",headers=headers["child"]).json() == {"granted":False}
    assert client.get(f"/api/attempts/{attempt_id}/audio",headers=headers["therapist"]).status_code == 403
    listed = client.get(f"/api/children/{child_id}/attempts", headers=headers["therapist"]).json()
    assert not next(a for a in listed if a["id"] == attempt_id)["audio_available"]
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
    monkeypatch.setattr(settings,"therapist_invite_required",True)
    monkeypatch.setattr(settings,"therapist_invite_code","clinic-invitation")
    payload = {"name":"Test Therapist","email":"invited@example.test","password":"LongPassword123","role":"therapist"}
    assert client.post("/api/auth/register",json=payload).status_code == 403
    assert client.post("/api/auth/register",json={**payload,"therapist_invite_code":"wrong"}).status_code == 403
    assert client.post("/api/auth/register",json={**payload,"therapist_invite_code":"clinic-invitation"}).status_code == 201


def test_optional_invite_and_automatic_usernames(live_fixture, monkeypatch):
    client, repo, *_ = live_fixture
    monkeypatch.setattr(settings, "environment", "production")
    monkeypatch.setattr(settings, "therapist_invite_required", False)
    monkeypatch.setattr(settings, "therapist_invite_code", "old-code-stays-private")
    options = client.get("/api/auth/registration-options")
    assert options.json() == {"therapist_invite_required": False}
    assert "old-code-stays-private" not in options.text
    payload = {"name": "Test Therapist", "password": "LongPassword123", "role": "therapist"}
    first = client.post("/api/auth/register", json={**payload, "email":"same-prefix@clinic-a.example"})
    second = client.post("/api/auth/register", json={**payload, "email":"same-prefix@clinic-b.example"})
    assert first.status_code == second.status_code == 201, (first.text, second.text)
    one, two = first.json()["user"], second.json()["user"]
    assert one["username"] != two["username"]
    assert one["role"] == two["role"] == "therapist"
    assert client.post("/api/auth/login", json={"username":one["username"],"password":payload["password"]}).status_code == 200
    assert client.post("/api/auth/login", json={"email":two["email"],"password":payload["password"]}).status_code == 200
    assert client.post("/api/auth/register", json={**payload,"email":one["email"]}).status_code == 409


def test_optional_invite_does_not_allow_admin_signup_or_leak_input(live_fixture):
    client, *_ = live_fixture
    result = client.post("/api/auth/register", json={"name":"Admin Test","email":"test@example.test","password":"private-password","therapist_invite_code":"private-code","role":"admin"})
    assert result.status_code == 422
    assert "private-password" not in result.text and "private-code" not in result.text
    assert result.json()["detail"][0]["msg"]
    result = client.post("/api/auth/register", json={"name":"Test", "email":"valid@example.test","password":"q7!xyz","role":"therapist"})
    assert result.status_code == 422
    assert "q7!xyz" not in result.text


def test_strict_invite_only_applies_to_therapists(live_fixture, monkeypatch):
    client, *_ = live_fixture
    monkeypatch.setattr(settings,"therapist_invite_required",True)
    monkeypatch.setattr(settings,"therapist_invite_code","private-test-invite")
    assert client.get("/api/auth/registration-options").json() == {"therapist_invite_required":True}
    result = client.post("/api/auth/register", json={"name":"Caregiver Test","email":"caregiver-new@example.test","password":"LongPassword123","role":"caregiver"})
    assert result.status_code == 201


def test_empty_recognition_and_busy_scoring(live_fixture, monkeypatch):
    from app.providers.stt import SpeechNotDetected
    client, repo, caregiver, child_user, headers = live_fixture
    child_id = str(child_user.child_id)
    session = client.post(f"/api/sessions?child_id={child_id}", headers=headers["child"]).json()["id"]
    assert client.post(f"/api/children/{child_id}/consent", data={"consent_type":"speech_recording","granted":"true"}, headers=headers["caregiver"]).status_code == 201
    data = {"child_id":child_id, "session_id":session, "word":"sun", "target_sound":"/s/"}
    files = {"audio":("practice.ogg",b"OggSsynthetic","audio/ogg; codecs=opus")}
    async def silence(_audio):
        raise SpeechNotDetected()
    monkeypatch.setattr(main, "hosted_whisper_provider", None)
    monkeypatch.setattr(main.whisper_provider, "transcribe", silence)
    response = client.post("/api/attempts/score-preview",data=data,files=files,headers=headers["child"])
    assert response.status_code == 422 and "No speech" in response.json()["detail"]
    from threading import BoundedSemaphore
    semaphore = BoundedSemaphore(1)
    semaphore.acquire()
    monkeypatch.setattr(main, "_speech_slots", semaphore)
    try:
        response = client.post("/api/attempts/score-preview",data=data,files=files,headers=headers["child"])
        assert response.status_code == 429
    finally:
        semaphore.release()
