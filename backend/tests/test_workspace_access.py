from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app import auth, main
from app.config import settings
from app.local_auth import create_access_token, decode_realtime_identity
from app.models import Role, User
from app.repository import InMemoryRepository


@pytest.fixture
def clinic(monkeypatch):
    repo = InMemoryRepository()
    monkeypatch.setattr(main, "repository", repo)
    monkeypatch.setattr(auth, "repository", repo)
    monkeypatch.setattr(settings, "demo_mode", False)
    monkeypatch.setattr(main, "_rate_limit_buckets", {})
    therapists = [u for u in repo.users() if u.role == Role.therapist]
    first, second = therapists[:2]
    patient = next(c for c in repo.children() if c.therapist_id == first.id)
    other = next(c for c in repo.children() if c.therapist_id == second.id)
    return TestClient(main.app), repo, first, second, patient, other


def headers(user):
    return {"Authorization": f"Bearer {create_access_token(user)}"}


def test_switch_only_after_authorized_caregiver_link_and_revoke(clinic):
    client, repo, therapist, treating, own, linked = clinic
    primary = headers(therapist)
    other = headers(treating)
    switch = "/api/auth/workspace"
    assert client.post(switch, json={"role": "caregiver"}, headers=primary).status_code == 403
    assert client.post(f"/api/children/{own.id}/caregivers/{therapist.id}", headers=primary).status_code == 403
    assert client.post(f"/api/children/{linked.id}/caregivers/{therapist.id}", headers=primary).status_code == 403
    response = client.post(f"/api/children/{linked.id}/caregivers/{therapist.id}", headers=other)
    assert response.status_code == 200, response.text
    assert client.get("/api/auth/profile", headers=primary).json()["available_roles"] == ["therapist", "caregiver"]
    joined = client.post(switch, json={"role": "caregiver"}, headers=primary)
    assert joined.status_code == 200, joined.text
    session = joined.json()
    assert session["user"]["id"] == str(therapist.id)
    assert session["user"]["role"] == "caregiver"
    assert repo.get_user(therapist.id).role == Role.therapist
    caregiver = {"Authorization": f"Bearer {session['access_token']}"}
    assert [c["id"] for c in client.get("/api/caregivers/me/children", headers=caregiver).json()] == [str(linked.id)]
    assert client.get(f"/api/children/{linked.id}", headers=caregiver).status_code == 200
    assert client.get(f"/api/children/{own.id}", headers=caregiver).status_code == 403
    assert client.get("/api/therapists/me/caseload", headers=caregiver).status_code == 403
    assert client.post("/api/children", headers=caregiver, json={"name":"Denied", "age":7}).status_code == 403
    ticket = client.post("/api/auth/realtime-ticket", headers=caregiver).json()["ticket"]
    assert decode_realtime_identity(ticket) == (therapist.id, Role.caregiver)
    assert client.post(f"/api/children/{linked.id}/transfer-therapist", headers=other, json={"therapist_id":str(therapist.id)}).status_code == 422
    back = client.post(switch, json={"role":"therapist"}, headers=caregiver)
    assert back.status_code == 200
    assert back.json()["user"]["role"] == "therapist"
    assert client.delete(f"/api/children/{linked.id}/caregivers/{therapist.id}", headers=other).status_code == 204
    assert client.get("/api/auth/profile", headers=caregiver).status_code == 403
    assert client.get("/api/auth/profile", headers=primary).json()["available_roles"] == ["therapist"]


def test_caregiver_cannot_elevate_or_link_outside_clinic(clinic):
    client, repo, therapist, treating, own, linked = clinic
    caregiver = next(u for u in repo.users() if u.role == Role.caregiver)
    assert client.post("/api/auth/workspace", json={"role":"therapist"}, headers=headers(caregiver)).status_code == 403
    foreign = User(name="Other clinic", email="other@example.test", username="other-clinic", role=Role.therapist, organization_id=uuid4())
    repo.create_user(foreign, "test-password")
    assert client.post(f"/api/children/{own.id}/caregivers/{foreign.id}", headers=headers(therapist)).status_code == 404


def test_duplicate_account_does_not_change_role(clinic):
    client, repo, therapist, *_ = clinic
    before = len(repo.users())
    duplicate = client.post("/api/auth/register", json={"name":"Same account","email":therapist.email,"username":"new-user","password":"safe-password","role":"caregiver"})
    assert duplicate.status_code == 409
    assert "Sign in" in duplicate.json()["detail"]
    assert len(repo.users()) == before
    assert repo.get_user(therapist.id).role == Role.therapist


def test_care_team_directory_only_shows_linked_accounts(clinic):
    client, repo, therapist, other_therapist, child, other_child = clinic
    primary = headers(therapist)
    assert client.get("/api/therapists", headers=primary).json()[0]["id"] == str(therapist.id)
    assert len(client.get("/api/therapists", headers=primary).json()) == 1
    visible = {row["id"] for row in client.get("/api/caregivers", headers=primary).json()}
    linked = {str(cid) for item in repo.children_for_therapist(therapist.id) if item.active for cid in item.caregiver_ids}
    assert visible == linked
    team = client.get(f"/api/children/{child.id}/care-team", headers=primary)
    assert team.status_code == 200
    assert team.json()["therapist"]["id"] == str(therapist.id)
    assert {c["id"] for c in team.json()["caregivers"]} == {str(cid) for cid in child.caregiver_ids}
    assert all("username" not in c and "organization_id" not in c for c in team.json()["caregivers"])
    assert client.get(f"/api/children/{other_child.id}/care-team", headers=primary).status_code == 403


def test_exact_care_team_lookup_scoped_to_child_and_clinic(clinic):
    client, repo, therapist, other_therapist, child, other_child = clinic
    primary = headers(therapist)
    payload = {"child_id":str(child.id),"email":other_therapist.email.upper(),"purpose":"caregiver"}
    endpoint = "/api/care-team/lookup"
    result = client.post(endpoint, json=payload, headers=primary)
    assert result.status_code == 200, result.text
    assert result.json() == {"id":str(other_therapist.id),"name":other_therapist.name,"email":other_therapist.email,"role":"therapist"}
    assert client.post(endpoint, json={**payload,"child_id":str(other_child.id)}, headers=primary).status_code == 403
    assert client.post(endpoint,json={**payload,"email":other_therapist.email.split("@")[0]},headers=primary).status_code == 404
    foreign = User(name="Foreign",email="foreign@example.test",username="foreign",role=Role.therapist,organization_id=uuid4())
    repo.create_user(foreign,"test-password")
    assert client.post(endpoint,json={**payload,"email":foreign.email},headers=primary).status_code == 404
    assert client.post(f"/api/children/{child.id}/caregivers/{other_therapist.id}",headers=primary).status_code == 200
    assert client.post(endpoint,json=payload,headers=primary).status_code == 409
    caregiver = next(u for u in repo.users() if u.role == Role.caregiver)
    assert client.post(endpoint,json=payload,headers=headers(caregiver)).status_code == 403


def test_only_admin_can_change_shared_guidance(clinic):
    client, repo, therapist, *_ = clinic
    guidance = repo.tongue_placements()[0]
    payload = guidance.model_dump(mode="json")
    payload.pop("id",None)
    assert client.patch(f"/api/tongue-placement-guidance/{guidance.id}",json=payload,headers=headers(therapist)).status_code == 403
    assert client.post("/api/tongue-placement-guidance",json=payload,headers=headers(therapist)).status_code == 403


def test_transfer_preserves_plan_editor_and_revokes_old_therapist(clinic):
    client, repo, therapist, other_therapist, child, _ = clinic
    existing = next(plan for plan in repo.plans_for_child(child.id) if plan.active)
    old_headers, new_headers = headers(therapist), headers(other_therapist)
    assert any(p["id"] == str(existing.id) for p in client.get("/api/therapy-plans", headers=old_headers).json())
    result = client.post(f"/api/children/{child.id}/transfer-therapist", json={"therapist_id":str(other_therapist.id)}, headers=old_headers)
    assert result.status_code == 200, result.text
    assert all(p["id"] != str(existing.id) for p in client.get("/api/therapy-plans",headers=old_headers).json())
    assert any(p["id"] == str(existing.id) for p in client.get("/api/therapy-plans",headers=new_headers).json())
    endpoint = f"/api/therapy-plans/{existing.id}"
    payload = {"targets":[target.model_dump(mode="json") for target in existing.targets],"tier":existing.tier.value,"cadence_per_week":existing.cadence_per_week,"review_date":existing.review_date.isoformat(),"cue":"Transferred plan"}
    assert client.patch(endpoint,json=payload,headers=old_headers).status_code == 403
    updated = client.patch(endpoint,json=payload,headers=new_headers)
    assert updated.status_code == 200, updated.text
    assert updated.json()["cue"] == "Transferred plan"
    assert client.delete(endpoint,headers=old_headers).status_code == 403
    assert client.delete(endpoint,headers=new_headers).status_code == 204


def test_synthetic_plans_match_the_curriculum(clinic):
    _, repo, *_ = clinic
    words = {(word.word, word.target_sound, word.word_position) for word in repo.curriculum()}
    for plan in repo.plans():
        for target in plan.targets:
            assert all((word,target.sound,target.position) in words for word in target.words)
