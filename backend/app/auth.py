from __future__ import annotations

from fastapi import Depends, Header, HTTPException, status

from app.config import settings
from app.local_auth import decode_access_identity
from app.models import Role, User, WorkspaceProfile
from app.repository import repository


def available_roles(user: User) -> list[Role]:
    roles = [user.role]
    # A therapist can use the caregiver workspace only after another authorized
    # clinician has assigned an active same-clinic caregiver relationship.
    if user.role == Role.therapist and any(
        child.active and child.organization_id == user.organization_id
        and user.id in child.caregiver_ids and child.therapist_id != user.id
        for child in repository.children_for_caregiver(user.id)
    ):
        roles.append(Role.caregiver)
    return roles


def resolve_workspace(user: User, requested: Role | None = None) -> User:
    role = requested or user.role
    if role != user.role and role not in available_roles(user):
        raise HTTPException(403, "This workspace is not assigned to your account. Ask your clinic to link your caregiver profile.")
    return user.model_copy(update={"role": role})


def workspace_profile(user: User) -> WorkspaceProfile:
    primary = repository.get_user(user.id)
    if primary is None:
        raise HTTPException(403, "Authenticated user is not provisioned")
    roles = available_roles(primary)
    if user.role not in roles:
        raise HTTPException(403, "This workspace is no longer assigned to your account")
    return WorkspaceProfile(**user.model_dump(), available_roles=roles)


def current_user(authorization: str | None = Header(default=None), x_demo_role: str | None = Header(default=None)) -> User:
    # Test-only compatibility: automated tests may opt into the in-memory fixture.
    if settings.demo_mode and not authorization:
        role = Role(x_demo_role) if x_demo_role in {r.value for r in Role} else Role.therapist
        matches = [u for u in repository.users() if u.role == role]
        if not matches:
            raise HTTPException(status_code=404, detail="Test fixture user unavailable")
        return matches[0]
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Bearer token required")
    token = authorization.removeprefix("Bearer ").strip()
    if not token:
        raise HTTPException(status_code=401, detail="Empty bearer token")
    try:
        user_id, role = decode_access_identity(token)
    except ValueError as exc:
        raise HTTPException(status_code=401, detail="Invalid or expired access token") from exc
    user = repository.get_user(user_id)
    if not user:
        raise HTTPException(status_code=403, detail="Authenticated user is not provisioned")
    return resolve_workspace(user, role)


def require_roles(*roles: Role):
    def dependency(user: User = Depends(current_user)) -> User:
        if user.role not in roles:
            raise HTTPException(status_code=403, detail="Insufficient role permissions")
        return user
    return dependency
