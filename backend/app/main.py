from datetime import date, datetime, timezone, timedelta
from uuid import UUID, uuid4
import logging
import hmac
import re
from contextlib import asynccontextmanager
import threading
import time

from fastapi import APIRouter, Depends, FastAPI, File, Form, HTTPException, UploadFile, WebSocket, WebSocketDisconnect, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from pathlib import Path
import sys

# Deployment-safe package resolution.
# This keeps `app.*` imports working when this file is launched from Render
# or directly from the backend directory.
_BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from fastapi.middleware.cors import CORSMiddleware
from starlette.concurrency import run_in_threadpool

from app.auth import current_user, require_roles, available_roles, resolve_workspace, workspace_profile
from app.local_auth import create_access_token, create_realtime_ticket, decode_realtime_identity, create_scoring_token, decode_scoring_token
from app.config import settings
from app.models import (
    Attempt,
    AttemptCreate,
    AuditEvent,
    Child,
    ChildUpdate,
    CareTeamContact, CareTeamContacts, CareTeamLookup,
    ConsentRecord,
    CostUsage,
    Message,
    MessageCreate,
    Note,
    NoteCreate,
    NoteUpdate,
    PlanUpdate,
    Progress,
    ProgressSnapshot,
    Role,
    Session,
    TherapyPlan,
    TherapistTransfer,
    Tier,
    TonguePlacement,
    TonguePlacementUpdate,
    User,
    LoginRequest, AuthResponse, RegisterRequest, WorkspaceProfile, WorkspaceSwitch,
)
from app.providers.ai import DeterministicAIProvider, GeminiAIProvider
from app.providers.pronunciation import LocalPronunciationScorer, MockPronunciationScorer
from app.providers.stt import LocalWhisperProvider, OpenAIWhisperProvider, SpeechNotDetected
from app.services.audio import MAX_AUDIO_BYTES, AUDIO_EXTENSIONS, normalized_audio_type, playback_type
from app.repository import (
    DuplicateUserError,
    OrganizationNotFoundError,
    RepositoryError,
    RepositoryAuthConfigurationError,
    RepositoryConflictError,
    RepositoryConsentError,
    RepositorySchemaError,
    RepositoryUnavailableError,
    repository,
)
from app.services.adaptive import select_tier
from app.services.mastery import adherence_percentage, average, update_mastery
from app.services.review import review_priority
from app.services.consent import RECORDING_CONSENT, recording_allowed

@asynccontextmanager
async def lifespan(_app):
    try:
        yield
    finally:
        close = getattr(repository, "close", None)
        if callable(close):
            await run_in_threadpool(close)


app = FastAPI(title=settings.app_name, version="1.2.0", lifespan=lifespan)
settings.validate_runtime()
logger = logging.getLogger("app")

_rate_limit_lock = threading.Lock()
_rate_limit_buckets: dict[tuple[str, str], list[float]] = {}
_RATE_LIMITS = {
    "/api/auth/login": (20, 60),
    "/api/auth/register": (10, 300),
    "/api/care-team/lookup": (20, 60),
    "/api/auth/realtime-ticket": (30, 60),
    "/api/attempts/score-preview": (30, 60),
    "/api/ai-guidance": (20, 60),
}


@app.exception_handler(RequestValidationError)
async def validation_error(_request, exc):
    # FastAPI's default error body includes the original input, which can contain
    # passwords and invitation codes. Only return the field and error message.
    return JSONResponse(status_code=422, content={"detail": [
        {"loc": list(issue["loc"]), "msg": issue["msg"], "type": issue["type"]}
        for issue in exc.errors()
    ]})


@app.exception_handler(Exception)
async def unhandled_exception(request, exc):
    logger.exception("Unhandled application error on %s %s", request.method, request.url.path)
    return JSONResponse(status_code=500, content={"detail": "An unexpected server error occurred."})


def _allow_request(path: str, client_key: str) -> tuple[bool, int]:
    limit, window = _RATE_LIMITS[path]
    now = time.monotonic()
    key = (path, client_key)
    with _rate_limit_lock:
        recent = [stamp for stamp in _rate_limit_buckets.get(key, []) if now - stamp < window]
        if len(recent) >= limit:
            retry_after = max(1, int(window - (now - recent[0])))
            _rate_limit_buckets[key] = recent
            return False, retry_after
        recent.append(now)
        _rate_limit_buckets[key] = recent
        return True, 0


@app.middleware("http")
async def abuse_protection(request, call_next):
    route = request.url.path
    if route in _RATE_LIMITS and request.method == "POST":
        client_key = request.client.host if request.client else "unknown"
        allowed, retry_after = _allow_request(route, client_key)
        if not allowed:
            response = JSONResponse(status_code=429, content={"detail": "Too many requests. Please try again later."})
            response.headers["Retry-After"] = str(retry_after)
            return response
    response = await call_next(request)
    response.headers.setdefault("X-Request-ID", str(uuid4()))
    return response


@app.middleware("http")
async def security_headers(request, call_next):
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("Permissions-Policy", "camera=(), geolocation=(), payment=()")
    response.headers.setdefault("Content-Security-Policy", "default-src 'none'; frame-ancestors 'none'")
    if settings.is_production:
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    return response


app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origin_list,
    allow_origin_regex=settings.cors_origin_regex if not settings.is_production else None,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "ngrok-skip-browser-warning"],
)

api = APIRouter(prefix="/api")
_speech_slots = threading.BoundedSemaphore(2 if settings.openai_api_key else 1)


class RealtimeManager:
    def __init__(self) -> None:
        self.enabled = True
        self.connections: dict[WebSocket, User] = {}
        self.sequence = 0

    async def connect(self, websocket: WebSocket, user: User) -> None:
        await websocket.accept()
        self.connections[websocket] = user
        await websocket.send_json({"type": "connected", "message": "Sound Buddy realtime connected"})

    def disconnect(self, websocket: WebSocket) -> None:
        self.connections.pop(websocket, None)

    async def broadcast(self, event: str, data: dict, *, organization_id: UUID, child_id: UUID | None = None, recipient_user_id: UUID | None = None) -> None:
        stale: list[WebSocket] = []
        self.sequence += 1
        message = {"id": self.sequence, "type": event, "data": data}
        for websocket, user in list(self.connections.items()):
            if user.organization_id != organization_id:
                continue
            if recipient_user_id and user.id != recipient_user_id:
                continue
            if child_id:
                try:
                    child_for_user(child_id, user)
                    allowed = True
                except HTTPException:
                    allowed = False
            else:
                allowed = True
            if not allowed:
                continue
            try:
                await websocket.send_json(message)
            except Exception:
                stale.append(websocket)
        for websocket in stale:
            self.disconnect(websocket)

    async def workspace_changed(self, organization_id: UUID, user_ids: list[UUID]) -> None:
        # Notify accounts that their relationships changed, even after access
        # was removed. No child details are sent to an unauthorized workspace.
        for user_id in set(user_ids):
            await self.broadcast("workspace_changed", {}, organization_id=organization_id, recipient_user_id=user_id)


realtime = RealtimeManager()
whisper_provider = LocalWhisperProvider(settings.whisper_model)
hosted_whisper_provider = OpenAIWhisperProvider(settings.openai_api_key) if settings.openai_api_key else None


def child_for_user(child_id: UUID, user: User) -> Child:
    child = repository.get_child(child_id)
    if not child or not child.active or child.organization_id != user.organization_id:
        raise HTTPException(404, "Child not found")
    if user.role == Role.therapist and child.therapist_id != user.id:
        raise HTTPException(403, "Child is not assigned to this therapist")
    if user.role == Role.caregiver and (user.id not in child.caregiver_ids or child.therapist_id == user.id):
        raise HTTPException(403, "Child is not linked to this caregiver")
    if user.role == Role.child and child.id != user.child_id:
        raise HTTPException(403, "Child is not linked to this profile")
    return child


def active_plan_for(child_id: UUID) -> TherapyPlan:
    plan = next((p for p in repository.plans_for_child(child_id) if p.active), None)
    if not plan:
        raise HTTPException(404, "Active plan not found")
    return plan


def validate_practice_target(child_id: UUID, word: str, target_sound: str, word_position: str = "Initial") -> TherapyPlan:
    cleaned_word = (word or "").strip()
    cleaned_sound = (target_sound or "").strip()
    cleaned_position = (word_position or "").strip()
    if not cleaned_word:
        raise HTTPException(422, "Word is required")
    if not cleaned_sound:
        raise HTTPException(422, "Target sound is required")
    if not cleaned_position:
        raise HTTPException(422, "Word position is required")

    plan = active_plan_for(child_id)
    normalized_word = cleaned_word.casefold()
    for target in plan.targets:
        if (
            target.sound.strip() == cleaned_sound
            and target.position.strip().casefold() == cleaned_position.casefold()
            and any(w.strip().casefold() == normalized_word for w in target.words)
        ):
            return plan
    raise HTTPException(422, "Word and target sound are not part of the active therapy plan")


def validate_plan_targets(targets: list) -> None:
    library = {
        (word.word.casefold(), word.target_sound.strip(), word.word_position.strip())
        for word in repository.curriculum()
        if word.active
    }
    for target in targets:
        for word in target.words:
            key = (word.casefold(), target.sound.strip(), target.position.strip())
            if key not in library:
                raise HTTPException(
                    422,
                    f"Word '{word}' is not available for target {target.sound} in the {target.position.lower()} position",
                )


def resolve_caregiver_ids(payload: ChildUpdate, organization_id: UUID, therapist_id: UUID) -> list[UUID]:
    caregiver_ids = set(payload.caregiver_ids)
    eligible_roles = {Role.caregiver, Role.therapist}
    if payload.caregiver_email:
        caregiver = repository.user_by_email(organization_id, payload.caregiver_email)
        if not caregiver or caregiver.role not in eligible_roles:
            raise HTTPException(422, "Caregiver email is not registered in this clinic. Ask them to create or sign in to their account first.")
        caregiver_ids.add(caregiver.id)
    if therapist_id in caregiver_ids:
        raise HTTPException(403, "You cannot assign yourself as caregiver of your own caseload. Another treating therapist must assign that relationship.")
    caregivers = [item for cid in caregiver_ids if (item := repository.get_user(cid)) is not None]
    if len(caregivers) != len(caregiver_ids) or any(item.role not in eligible_roles or item.organization_id != organization_id for item in caregivers):
        raise HTTPException(422, "Caregivers must be registered caregiver or therapist accounts within this clinic")
    return list(caregiver_ids)


def log(user: User, action: str, resource_type: str, resource_id: UUID | None = None) -> None:
    try:
        repository.add_audit(AuditEvent(organization_id=user.organization_id, actor_user_id=user.id, action=action, resource_type=resource_type, resource_id=resource_id))
    except RepositoryError:
        # Audit persistence must not turn a committed user action into a
        # misleading failure. The failure remains visible in server logs.
        logger.exception("Audit event persistence failed for %s", action)


def cleanup_audio(object_name: str | None) -> None:
    if not object_name:
        return
    try:
        repository.delete_audio(object_name)
    except Exception:
        logger.exception("Failed to clean up audio object %s", object_name)


@api.get("/health/live")
def liveness() -> dict[str, str]:
    return {"status": "ok"}


@api.get("/health")
@api.get("/health/ready")
def health() -> dict[str, str | bool]:
    try:
        check_schema = getattr(repository,"check_schema",None)
        if callable(check_schema):
            check_schema()
        if not repository.organization_exists(settings.registration_organization_id):
            raise OrganizationNotFoundError("The registration organization is not configured")
    except OrganizationNotFoundError as exc:
        logger.error("Readiness check failed: %s", exc)
        raise HTTPException(status_code=503, detail="Database schema is not initialized") from exc
    except RepositoryUnavailableError as exc:
        logger.exception("Readiness database check failed")
        raise HTTPException(status_code=503, detail="Database is temporarily unavailable") from exc
    except RepositorySchemaError as exc:
        logger.exception("Readiness schema check failed")
        raise HTTPException(status_code=503, detail="Database schema is not initialized") from exc
    except RepositoryError as exc:
        logger.exception("Readiness check failed")
        raise HTTPException(status_code=503, detail="Database is not ready") from exc
    return {"status": "ok", "demo_mode": settings.demo_mode, "database": "memory" if settings.demo_mode else settings.database_backend, "realtime": realtime.enabled}


@api.get("/auth/registration-options")
def registration_options() -> dict[str, bool]:
    # Never expose the code, even when configured.
    return {"therapist_invite_required": settings.therapist_invite_required}


@api.post("/auth/register", response_model=AuthResponse, status_code=201)
def register(payload: RegisterRequest) -> AuthResponse:
    if settings.therapist_invite_required and payload.role == Role.therapist:
        invite = settings.therapist_invite_code
        if not invite or not hmac.compare_digest(invite.encode(), (payload.therapist_invite_code or "").encode()):
            raise HTTPException(403, "Enter a valid clinic invitation code, or ask your clinic administrator for one.")
    # A shared email prefix is not a duplicate identity. Allocate a unique
    # username when the user does not explicitly choose one.
    prefix = re.sub(r"[^a-z0-9_.-]", "-", payload.email.split("@", 1)[0].lower()).strip("._-")[:48] or "user"
    identifier = payload.username or f"{prefix}-{uuid4().hex[:12]}"
    try:
        # Registration is anchored to the explicitly seeded clinic. Do not
        # derive it from the first application user: a new database correctly
        # has zero users, and reading the whole user/child graph can introduce
        # an unrelated schema dependency into account creation.
        org_id = settings.registration_organization_id
        if not repository.organization_exists(org_id):
            raise OrganizationNotFoundError("The registration organization is not configured")
    except OrganizationNotFoundError as exc:
        logger.error("Registration organization is missing: %s", exc)
        raise HTTPException(status_code=503, detail="Account registration is not configured") from exc
    except RepositoryUnavailableError as exc:
        logger.exception("Unable to read registration organization")
        raise HTTPException(status_code=503, detail="Account registration is temporarily unavailable") from exc
    except RepositorySchemaError as exc:
        logger.exception("Registration schema check failed")
        raise HTTPException(status_code=503, detail="Database schema is not initialized") from exc
    except RepositoryAuthConfigurationError as exc:
        logger.exception("Registration Supabase credentials were rejected")
        raise HTTPException(status_code=503, detail="Supabase credentials are not configured correctly") from exc
    except RepositoryError as exc:
        logger.exception("Unable to read registration organization")
        raise HTTPException(status_code=503, detail="Account registration is temporarily unavailable") from exc
    user = User(
        name=payload.name.strip(),
        email=payload.email.strip(),
        username=identifier,
        role=payload.role,
        organization_id=org_id,
    )
    create_user = getattr(repository, "create_user", None)
    if not callable(create_user):
        raise HTTPException(status_code=503, detail="User creation is unavailable")
    try:
        created = create_user(user, payload.password)
    except DuplicateUserError as exc:
        raise HTTPException(status_code=409, detail="That email or username is already registered. Sign in if it is your account, or choose different credentials. Ask your clinic to link an additional caregiver workspace.") from exc
    except OrganizationNotFoundError as exc:
        logger.error("Registration organization disappeared during registration: %s", exc)
        raise HTTPException(status_code=503, detail="Account registration is not configured") from exc
    except RepositoryUnavailableError as exc:
        logger.exception("User registration is unavailable")
        raise HTTPException(status_code=503, detail="Account registration is temporarily unavailable") from exc
    except RepositorySchemaError as exc:
        logger.exception("User registration schema check failed")
        raise HTTPException(status_code=503, detail="Database schema is not initialized") from exc
    except RepositoryAuthConfigurationError as exc:
        logger.exception("User registration Supabase credentials were rejected")
        raise HTTPException(status_code=503, detail="Supabase credentials are not configured correctly") from exc
    except RepositoryError as exc:
        logger.exception("User registration database dependency failed")
        raise HTTPException(status_code=503, detail="Account registration is temporarily unavailable") from exc
    except Exception as exc:
        logger.exception("Unexpected user registration failure")
        raise HTTPException(status_code=500, detail="Unable to create account. Please try again.") from exc
    return AuthResponse(access_token=create_access_token(created), user=WorkspaceProfile(**created.model_dump(), available_roles=[created.role]))


@api.post("/auth/login", response_model=AuthResponse)
def login(payload: LoginRequest) -> AuthResponse:
    authenticate = getattr(repository, "authenticate", None)
    if not callable(authenticate):
        raise HTTPException(status_code=503, detail="Local authentication is unavailable")
    identifier = (payload.email or payload.username or "").strip()
    try:
        user = authenticate(identifier, payload.password)
        if user:
            roles = available_roles(user)
    except RepositoryUnavailableError as exc:
        logger.exception("Login dependency is unavailable")
        raise HTTPException(status_code=503, detail="Sign in is temporarily unavailable") from exc
    except RepositorySchemaError as exc:
        logger.exception("Login schema dependency is unavailable")
        raise HTTPException(status_code=503, detail="Database schema is not initialized") from exc
    except RepositoryError as exc:
        logger.exception("Login database dependency failed")
        raise HTTPException(status_code=503, detail="Sign in is temporarily unavailable") from exc
    except Exception as exc:
        logger.exception("Unexpected login failure")
        raise HTTPException(status_code=500, detail="Unable to sign in. Please try again.") from exc
    if not user:
        raise HTTPException(status_code=401, detail="Invalid username/email or password")
    return AuthResponse(access_token=create_access_token(user), user=WorkspaceProfile(**user.model_dump(), available_roles=roles))


@api.get("/auth/profile")
@api.post("/auth/profile")
def profile(user: User = Depends(current_user)) -> WorkspaceProfile:
    return workspace_profile(user)


@api.post("/auth/workspace", response_model=AuthResponse)
def switch_workspace(payload: WorkspaceSwitch, user: User = Depends(current_user)) -> AuthResponse:
    primary = repository.get_user(user.id)
    if primary is None:
        raise HTTPException(403, "Authenticated user is not provisioned")
    if payload.role not in {Role.therapist, Role.caregiver}:
        raise HTTPException(403, "This workspace cannot be selected")
    active = resolve_workspace(primary, payload.role)
    return AuthResponse(access_token=create_access_token(active), user=workspace_profile(active))


@api.post("/auth/realtime-ticket")
def realtime_ticket(user: User = Depends(current_user)) -> dict[str, str]:
    return {"ticket": create_realtime_ticket(user)}


@api.get("/therapists/me/caseload")
def caseload(user: User = Depends(require_roles(Role.therapist, Role.admin))) -> list[Child]:
    rows = repository.children_for_organization(user.organization_id) if user.role == Role.admin else repository.children_for_therapist(user.id)
    return [child for child in rows if child.active and child.organization_id == user.organization_id]


@api.post("/children", response_model=Child, status_code=201)
async def create_child(payload: ChildUpdate, user: User = Depends(require_roles(Role.therapist))) -> Child:
    if payload.child_username and any(existing.username and existing.username.casefold() == payload.child_username.strip().casefold() for existing in repository.users()):
        raise HTTPException(409, "That child username is already in use")
    child = Child(name=payload.name.strip(), age=payload.age, organization_id=user.organization_id, therapist_id=user.id, caregiver_ids=resolve_caregiver_ids(payload, user.organization_id, user.id))
    repository.add_child(child)
    if payload.child_username and payload.child_password:
        # Keep the public username independent from the internal Supabase Auth
        # email. Usernames may contain characters that are invalid in an email
        # local-part; the UUID-derived address is always valid and unique.
        child_user = User(name=child.name, email=f"child-{child.id}@accounts.soundbuddy.app", username=payload.child_username.strip(), role=Role.child, organization_id=user.organization_id, child_id=child.id)
        account_created = False
        try:
            repository.create_user(child_user, payload.child_password)
            account_created = True
            repository.link_child_user(child.id, child_user.id)
        except DuplicateUserError as exc:
            repository.delete_child(child.id)
            raise HTTPException(409, str(exc)) from exc
        except RepositoryUnavailableError as exc:
            repository.delete_child(child.id)
            if account_created:
                try:
                    repository.delete_user(child_user.id)
                except Exception:
                    logger.exception("Failed to roll back child account %s", child_user.id)
            logger.exception("Child account provisioning is unavailable")
            raise HTTPException(503, "Child account provisioning is temporarily unavailable") from exc
        except RepositoryError as exc:
            repository.delete_child(child.id)
            if account_created:
                try:
                    repository.delete_user(child_user.id)
                except Exception:
                    logger.exception("Failed to roll back child account %s", child_user.id)
            logger.exception("Child account provisioning failed")
            raise HTTPException(500, "Unable to create the child account") from exc
        except Exception as exc:
            repository.delete_child(child.id)
            if account_created:
                try:
                    repository.delete_user(child_user.id)
                except Exception:
                    logger.exception("Failed to roll back child account %s", child_user.id)
            logger.exception("Unexpected child account provisioning failure")
            raise HTTPException(500, "Unable to create the child account") from exc
    log(user, "Created child profile", "child", child.id)
    await realtime.workspace_changed(user.organization_id, child.caregiver_ids)
    await realtime.broadcast("child_changed", {"child_id": str(child.id)}, organization_id=user.organization_id, child_id=child.id)
    return child


@api.patch("/children/{child_id}", response_model=Child)
async def update_child(child_id: UUID, payload: ChildUpdate, user: User = Depends(require_roles(Role.therapist))) -> Child:
    child = child_for_user(child_id, user)
    prior_caregivers = set(child.caregiver_ids)
    child.name = payload.name.strip()
    child.age = payload.age
    child.caregiver_ids = resolve_caregiver_ids(payload, user.organization_id, user.id)
    repository.update_child(child)
    log(user, "Updated child profile", "child", child.id)
    await realtime.workspace_changed(user.organization_id, list(prior_caregivers.symmetric_difference(child.caregiver_ids)))
    await realtime.broadcast("child_changed", {"child_id": str(child.id)}, organization_id=user.organization_id, child_id=child.id)
    return child


@api.get("/children/{child_id}")
def get_child(child_id: UUID, user: User = Depends(current_user)) -> Child:
    return child_for_user(child_id, user)

@api.get("/caregivers/me/children")
def caregiver_children(user: User = Depends(require_roles(Role.caregiver))) -> list[Child]:
    return [child for child in repository.children_for_caregiver(user.id) if child.active and child.organization_id == user.organization_id and child.therapist_id != user.id]


@api.get("/therapists", response_model=list[User])
def list_therapists(user: User = Depends(require_roles(Role.therapist, Role.admin))) -> list[User]:
    # Keep the legacy endpoint usable without exposing the clinic directory to
    # a self-registered therapist. Admins retain organization-wide access.
    return repository.users_for_organization(user.organization_id, Role.therapist) if user.role == Role.admin else [user]


@api.get("/caregivers", response_model=list[User])
def list_caregivers(user: User = Depends(require_roles(Role.therapist, Role.admin))) -> list[User]:
    if user.role == Role.admin:
        return [member for member in repository.users_for_organization(user.organization_id)
                if member.role in {Role.caregiver, Role.therapist}]
    # Only return contacts already in the therapist's active caseload.
    linked_ids = {cid for child in repository.children_for_therapist(user.id)
                  if child.active and child.organization_id == user.organization_id
                  for cid in child.caregiver_ids}
    return [member for cid in linked_ids if (member := repository.get_user(cid))
            and member.organization_id == user.organization_id
            and member.role in {Role.caregiver, Role.therapist} and member.id != user.id]


def contact(member: User) -> CareTeamContact:
    return CareTeamContact(id=member.id, name=member.name, email=member.email, role=member.role)


@api.get("/children/{child_id}/care-team", response_model=CareTeamContacts)
def care_team(child_id: UUID, user: User = Depends(require_roles(Role.therapist, Role.admin))) -> CareTeamContacts:
    child = child_for_user(child_id, user)
    therapist = repository.get_user(child.therapist_id)
    caregivers = [contact(member) for cid in child.caregiver_ids
                  if (member := repository.get_user(cid)) and member.organization_id == child.organization_id]
    return CareTeamContacts(therapist=contact(therapist) if therapist and therapist.organization_id == child.organization_id else None,
                            caregivers=caregivers)


@api.post("/care-team/lookup", response_model=CareTeamContact)
def lookup_care_team(payload: CareTeamLookup, user: User = Depends(require_roles(Role.therapist, Role.admin))) -> CareTeamContact:
    child = child_for_user(payload.child_id, user)
    target = repository.user_by_email(child.organization_id, payload.email)
    roles = {Role.therapist} if payload.purpose == "therapist" else {Role.caregiver, Role.therapist}
    if not target or target.role not in roles or target.id == child.therapist_id:
        raise HTTPException(404, "No eligible account found. Check the exact registered email.")
    if target.id in child.caregiver_ids:
        raise HTTPException(409, "This account is already linked as a caregiver." if payload.purpose == "caregiver" else "Remove the caregiver relationship before transferring care to this therapist.")
    return contact(target)


@api.post("/children/{child_id}/transfer-therapist", response_model=Child)
async def transfer_therapist(child_id: UUID, payload: TherapistTransfer, user: User = Depends(require_roles(Role.therapist, Role.admin))) -> Child:
    child = child_for_user(child_id, user)
    new_therapist = repository.get_user(payload.therapist_id)
    if not new_therapist or new_therapist.role != Role.therapist or new_therapist.organization_id != user.organization_id:
        raise HTTPException(422, "New therapist must be a valid therapist in this organization")
    if new_therapist.id in child.caregiver_ids:
        raise HTTPException(422, "Choose a treating therapist who is not a linked caregiver for this child")
    previous_therapist_id = child.therapist_id
    if previous_therapist_id == new_therapist.id:
        return child
    child.therapist_id = new_therapist.id
    repository.update_child(child)
    log(user, "Transferred child to a new therapist", "child_therapist", child.id)
    await realtime.workspace_changed(user.organization_id, [previous_therapist_id, new_therapist.id])
    await realtime.broadcast(
        "child_changed",
        {"child_id": str(child.id), "therapist_id": str(new_therapist.id), "previous_therapist_id": str(previous_therapist_id)},
        organization_id=user.organization_id,
        child_id=child.id,
    )
    return child


@api.post("/children/{child_id}/caregivers/{caregiver_id}", response_model=Child)
async def add_caregiver(child_id: UUID, caregiver_id: UUID, user: User = Depends(require_roles(Role.therapist))) -> Child:
    child = child_for_user(child_id, user)
    caregiver = repository.get_user(caregiver_id)
    if caregiver_id == user.id:
        raise HTTPException(403, "You cannot assign yourself as caregiver of your own caseload")
    if not caregiver or caregiver.role not in {Role.caregiver, Role.therapist} or caregiver.organization_id != user.organization_id:
        raise HTTPException(404, "Caregiver not found in this organization")
    if caregiver_id not in child.caregiver_ids:
        child.caregiver_ids.append(caregiver_id)
        repository.update_child(child)
    log(user, "Assigned caregiver relationship", "caregiver_child", child.id)
    await realtime.workspace_changed(user.organization_id, [caregiver_id])
    await realtime.broadcast("caregiver_relationship_changed", {"child_id": str(child.id), "caregiver_id": str(caregiver_id), "active": True}, organization_id=user.organization_id, child_id=child.id)
    return child


@api.delete("/children/{child_id}/caregivers/{caregiver_id}", status_code=204)
async def remove_caregiver(child_id: UUID, caregiver_id: UUID, user: User = Depends(require_roles(Role.therapist))) -> None:
    child = child_for_user(child_id, user)
    if caregiver_id not in child.caregiver_ids:
        raise HTTPException(404, "Caregiver relationship not found")
    child.caregiver_ids.remove(caregiver_id)
    repository.update_child(child)
    log(user, "Removed caregiver relationship", "caregiver_child", child.id)
    await realtime.workspace_changed(user.organization_id, [caregiver_id])
    await realtime.broadcast("caregiver_relationship_changed", {"child_id": str(child.id), "caregiver_id": str(caregiver_id), "active": False}, organization_id=user.organization_id, child_id=child.id)


@api.get("/children/{child_id}/plan")
def get_plan(child_id: UUID, user: User = Depends(current_user)) -> TherapyPlan | None:
    child_for_user(child_id, user)
    return next((plan for plan in repository.plans_for_child(child_id) if plan.active), None)


@api.post("/children/{child_id}/plan")
async def create_plan(child_id: UUID, payload: PlanUpdate, user: User = Depends(require_roles(Role.therapist))) -> TherapyPlan:
    child = child_for_user(child_id, user)
    validate_plan_targets(payload.targets)
    adaptive = select_tier(child.mastery)
    plan = TherapyPlan(
        child_id=child.id,
        therapist_id=user.id,
        targets=payload.targets,
        tier=payload.tier,
        cadence_per_week=payload.cadence_per_week,
        review_date=payload.review_date,
        cue=payload.cue.strip(),
        adaptive_recommended_tier=adaptive.recommended_tier,
        therapist_override_tier=payload.therapist_override_tier,
    )
    try:
        repository.add_plan(plan)
    except RepositoryUnavailableError as exc:
        logger.exception("Therapy plan persistence is unavailable")
        raise HTTPException(503, "Therapy plan storage is temporarily unavailable") from exc
    except RepositorySchemaError as exc:
        logger.exception("Therapy plan schema is not ready")
        raise HTTPException(503, "Therapy plan database migration is required") from exc
    except RepositoryError as exc:
        logger.exception("Therapy plan persistence failed")
        raise HTTPException(503, "Unable to save the therapy plan") from exc
    log(user, "Created therapy plan", "therapy_plan", plan.id)
    await realtime.broadcast("therapy_plan_changed", {"child_id": str(plan.child_id), "plan_id": str(plan.id)}, organization_id=user.organization_id, child_id=plan.child_id)
    return plan


@api.patch("/therapy-plans/{plan_id}")
async def update_plan(plan_id: UUID, payload: PlanUpdate, user: User = Depends(require_roles(Role.therapist))) -> TherapyPlan:
    plan = repository.get_plan(plan_id)
    if not plan:
        raise HTTPException(404, "Plan not found")
    child = child_for_user(plan.child_id, user)
    validate_plan_targets(payload.targets)
    adaptive = select_tier(child.mastery)
    plan.targets = payload.targets
    plan.tier = payload.tier
    plan.cadence_per_week = payload.cadence_per_week
    plan.review_date = payload.review_date
    plan.cue = payload.cue.strip()
    plan.adaptive_recommended_tier = adaptive.recommended_tier
    plan.therapist_override_tier = payload.therapist_override_tier
    plan.updated_at = datetime.now(timezone.utc)
    repository.update_plan(plan)
    log(user, "Updated therapy plan", "therapy_plan", plan.id)
    await realtime.broadcast("therapy_plan_changed", {"child_id": str(plan.child_id), "plan_id": str(plan.id)}, organization_id=user.organization_id, child_id=plan.child_id)
    return plan


@api.delete("/therapy-plans/{plan_id}", status_code=204)
async def deactivate_plan(plan_id: UUID, user: User = Depends(require_roles(Role.therapist))) -> None:
    plan = repository.get_plan(plan_id)
    if not plan:
        raise HTTPException(404, "Plan not found")
    child_for_user(plan.child_id, user)
    repository.deactivate_plan(plan.id)
    log(user, "Deactivated therapy plan", "therapy_plan", plan.id)
    await realtime.broadcast("therapy_plan_changed", {"child_id": str(plan.child_id), "plan_id": str(plan.id), "active": False}, organization_id=user.organization_id, child_id=plan.child_id)


@api.delete("/children/{child_id}", status_code=204)
async def deactivate_child(child_id: UUID, user: User = Depends(require_roles(Role.therapist))) -> None:
    child = child_for_user(child_id, user)
    child.active = False
    repository.update_child(child)
    log(user, "Deactivated child profile", "child", child.id)
    await realtime.workspace_changed(user.organization_id, [child.therapist_id, *child.caregiver_ids])
    await realtime.broadcast("child_changed", {"child_id": str(child.id), "active": False}, organization_id=user.organization_id, child_id=child.id)


@api.get("/therapy-plans")
def list_plans(user: User = Depends(require_roles(Role.therapist, Role.admin))) -> list[TherapyPlan]:
    # Child assignment is the source of authorization, not the historical
    # author ID on a plan. A transfer immediately revokes the former therapist
    # and lets the new therapist continue the existing care plan.
    children = repository.children_for_organization(user.organization_id) if user.role == Role.admin else repository.children_for_therapist(user.id)
    return [plan for child in children if child.active and child.organization_id == user.organization_id
            for plan in repository.plans_for_child(child.id)]


@api.post("/sessions", response_model=Session)
async def create_session(child_id: UUID, user: User = Depends(require_roles(Role.child, Role.caregiver))) -> Session:
    child_for_user(child_id, user)
    active_plan_for(child_id)
    session = Session(child_id=child_id)
    repository.add_session(session)
    log(user, "Started practice session", "session", session.id)
    await realtime.broadcast("session_changed", {"child_id": str(session.child_id), "session_id": str(session.id)}, organization_id=user.organization_id, child_id=session.child_id)
    return session


@api.get("/children/{child_id}/sessions", response_model=list[Session])
def list_sessions(child_id: UUID, user: User = Depends(current_user)) -> list[Session]:
    child_for_user(child_id, user)
    return sorted(repository.sessions_for_child(child_id), key=lambda item: item.started_at)


@api.post("/sessions/{session_id}/complete", response_model=Session)
async def complete_session(session_id: UUID, user: User = Depends(require_roles(Role.child, Role.caregiver))) -> Session:
    session = repository.get_session(session_id)
    if not session:
        raise HTTPException(404, "Practice session not found")
    child = child_for_user(session.child_id, user)
    if session.completed_at is not None:
        return session
    plan = active_plan_for(child.id)
    required = {(target.sound.strip(), target.position.strip().casefold(), word.strip().casefold())
                for target in plan.targets for word in target.words}
    completed = {(a.target_sound.strip(), a.word_position.strip().casefold(), a.word.strip().casefold())
                 for a in repository.attempts_for_child(child.id)
                 if a.session_id == session.id and a.scoring_status == "complete" and a.score is not None}
    missing = sorted(required - completed)
    if missing:
        preview = [f"{word} ({sound}, {position.title()})" for sound, position, word in missing[:8]]
        suffix = "" if len(missing) <= 8 else f" and {len(missing) - 8} more"
        raise HTTPException(409, f"Session is incomplete. Score every assigned word before completing: {', '.join(preview)}{suffix}")
    session.completed_at = datetime.now(timezone.utc)
    repository.update_session(session)
    log(user, "Completed practice session", "session", session.id)
    await realtime.broadcast("session_changed", {"child_id": str(session.child_id), "session_id": str(session.id)}, organization_id=user.organization_id, child_id=session.child_id)
    return session


@api.get("/children/{child_id}/attempts")
def attempts(child_id: UUID, user: User = Depends(current_user)) -> list[dict]:
    child_for_user(child_id, user)
    permitted = settings.demo_mode or recording_allowed(repository.consents_for_child(child_id))
    return [{**a.model_dump(mode="json"), "audio_path": None, "audio_available": bool(a.audio_path and permitted)}
            for a in sorted(repository.attempts_for_child(child_id), key=lambda a: a.created_at)]


@api.post("/attempts")
async def create_attempt(payload: AttemptCreate, user: User = Depends(require_roles(Role.child, Role.caregiver))) -> dict:
    child = child_for_user(payload.child_id, user)
    plan = validate_practice_target(child.id, payload.word, payload.target_sound, payload.word_position)
    now = datetime.now(timezone.utc)
    normalized_word = payload.word.casefold()
    session = repository.get_session(payload.session_id) if payload.session_id else None
    if not settings.demo_mode:
        if not session or session.child_id != child.id:
            raise HTTPException(422, "A valid practice session is required")
        if session.completed_at is not None:
            raise HTTPException(409, "Practice session is already complete")
        require_recording_consent(child.id)
        if not payload.scoring_token:
            raise HTTPException(422, "A server speech assessment is required")
        try:
            scored = decode_scoring_token(payload.scoring_token)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        if any(str(scored.get(key)) != str(value) for key, value in (("sub", user.id), ("child_id", child.id), ("session_id", session.id), ("word", normalized_word), ("target_sound", payload.target_sound.strip()), ("word_position", payload.word_position.strip()))):
            raise HTTPException(422, "Speech assessment does not match this attempt")
        payload.score = float(scored["score"])
        payload.transcription = scored.get("transcription")
        payload.transcription_status = "complete"
        payload.scoring_status = "complete"
    assessment_id = uuid4() if settings.demo_mode else UUID(scored["jti"])
    if repository.get_attempt(assessment_id):
        raise HTTPException(409, "This assessment has already been recorded")
    session_id = session.id if session else (payload.session_id or uuid4())
    prior_attempts = sorted(repository.attempts_for_child(child.id), key=lambda item: item.created_at)
    duplicate_window = (
        a.word.casefold() == normalized_word
        and a.target_sound == payload.target_sound.strip()
        and a.word_position.casefold() == payload.word_position.strip().casefold()
        and (now - a.created_at).total_seconds() < 10
        and a.session_id == session_id
        for a in prior_attempts
    )
    if any(duplicate_window):
        raise HTTPException(409, "Duplicate attempt submission")
    if settings.demo_mode and payload.score is not None:
        payload.transcription_status = "mocked"
        payload.scoring_status = "complete"

    attempt = Attempt(
        id=assessment_id,
        child_id=child.id,
        session_id=session_id,
        word=payload.word.strip(),
        target_sound=payload.target_sound.strip(),
        word_position=payload.word_position.strip(),
        score=payload.score if payload.score is not None else 0,
        transcription=payload.transcription,
        transcription_status=payload.transcription_status,
        scoring_status=payload.scoring_status,
        duration_ms=payload.duration_ms,
        audio_path=scored.get("audio_path") if not settings.demo_mode else None,
    )
    prior = child.mastery
    child.mastery = update_mastery(prior, attempt.score)
    child.last_practice = attempt.created_at
    updated_attempts = [*prior_attempts, attempt]
    child.adherence = adherence_percentage(updated_attempts, plan.cadence_per_week)
    adaptive = select_tier(child.mastery)
    plan.adaptive_recommended_tier = adaptive.recommended_tier
    recent = [a.score for a in updated_attempts][-5:]
    snapshot = ProgressSnapshot(
        child_id=child.id,
        mastery=child.mastery,
        average_score=average([a.score for a in updated_attempts]),
        recent_average=average(recent),
        current_tier=plan.effective_tier,
        recommended_tier=adaptive.recommended_tier,
    )
    audit = AuditEvent(organization_id=user.organization_id, actor_user_id=user.id, action="Recorded speech attempt", resource_type="attempt", resource_id=attempt.id)
    try:
        await run_in_threadpool(repository.persist_attempt_transaction, attempt, child, plan, snapshot, audit)
    except RepositoryConsentError as exc:
        raise HTTPException(403, "Caregiver recording consent is required") from exc
    except RepositoryConflictError as exc:
        raise HTTPException(409, "This assessment was already recorded or practice changed. Reload and try again.") from exc
    except RepositoryUnavailableError as exc:
        # A lost database response can hide a successful commit. Never delete
        # a possible committed recording; reconcile abandoned previews separately.
        logger.exception("Attempt persistence is unavailable")
        raise HTTPException(503, "Practice data is temporarily unavailable. Please try again.") from exc
    except Exception as exc:
        logger.exception("Attempt persistence failed")
        raise HTTPException(500, "Unable to save practice data. Please try again.") from exc
    adaptive = select_tier(child.mastery)
    await realtime.broadcast("progress_changed", {"child_id": str(child.id), "attempt_id": str(attempt.id), "mastery": child.mastery, "adherence": child.adherence, "recommended_tier": adaptive.recommended_tier.value}, organization_id=user.organization_id, child_id=child.id)
    return {"attempt": attempt.model_copy(update={"audio_path": None}), "mastery": child.mastery, "adherence": child.adherence, "recommendedTier": adaptive.recommended_tier, "effectiveTier": plan.effective_tier, "reason": adaptive.reason}


@api.get("/children/{child_id}/progress/history")
def progress_history(child_id: UUID, user: User = Depends(current_user)) -> list[ProgressSnapshot]:
    child_for_user(child_id, user)
    return sorted(repository.snapshots_for_child(child_id), key=lambda snapshot: snapshot.created_at)


def require_recording_consent(child_id: UUID) -> None:
    if not settings.demo_mode and not recording_allowed(repository.consents_for_child(child_id)):
        raise HTTPException(403, "Caregiver consent is required before speech recordings can be processed")


@api.get("/children/{child_id}/recording-consent")
def get_recording_consent(child_id: UUID, user: User = Depends(current_user)) -> dict:
    child_for_user(child_id, user)
    return {"granted": settings.demo_mode or recording_allowed(repository.consents_for_child(child_id))}


@api.post("/children/{child_id}/consent", response_model=ConsentRecord, status_code=201)
async def record_consent(child_id: UUID, consent_type: str = Form(..., min_length=1, max_length=80), granted: bool = Form(...), user: User = Depends(require_roles(Role.therapist, Role.caregiver))) -> ConsentRecord:
    child = child_for_user(child_id, user)
    consent_type = consent_type.strip().casefold()
    if not consent_type:
        raise HTTPException(422, "A consent type is required")
    if consent_type == RECORDING_CONSENT and user.role != Role.caregiver:
        raise HTTPException(403, "Only a linked caregiver can grant or withdraw recording consent")
    consent = ConsentRecord(child_id=child.id, organization_id=user.organization_id, granted_by=user.id, consent_type=consent_type, granted=granted)
    await run_in_threadpool(repository.add_consent, consent)
    log(user, "Recorded child-data consent", "consent", consent.id)
    await realtime.broadcast("consent_changed", {"child_id": str(child.id)}, organization_id=user.organization_id, child_id=child.id)
    return consent


@api.get("/children/{child_id}/consent", response_model=list[ConsentRecord])
def get_consent(child_id: UUID, user: User = Depends(require_roles(Role.therapist, Role.caregiver))) -> list[ConsentRecord]:
    child_for_user(child_id, user)
    return repository.consents_for_child(child_id)


@api.get("/children/{child_id}/progress")
def progress(child_id: UUID, user: User = Depends(current_user)) -> Progress:
    child = child_for_user(child_id, user)
    attempts_for_child = sorted(
        repository.attempts_for_child(child_id),
        key=lambda attempt: attempt.created_at,
    )
    scores = [a.score for a in attempts_for_child]
    recent = scores[-5:]
    plan = next((p for p in repository.plans_for_child(child_id) if p.active), None)
    recommendation = select_tier(child.mastery)
    current = plan.effective_tier if plan else recommendation.recommended_tier
    return Progress(
        child_id=child.id,
        attempt_count=len(scores),
        average_score=average(scores),
        recent_average=average(recent),
        mastery=child.mastery,
        adherence=adherence_percentage(attempts_for_child, plan.cadence_per_week) if plan else child.adherence,
        last_attempt=attempts_for_child[-1].created_at if attempts_for_child else None,
        current_tier=current,
        recommended_tier=recommendation.recommended_tier,
    )


@api.get("/children/{child_id}/data-export")
def export_child_data(child_id: UUID, user: User = Depends(current_user)) -> dict:
    child = child_for_user(child_id, user)
    return {
        "child": child,
        "plans": repository.plans_for_child(child_id),
        "sessions": repository.sessions_for_child(child_id),
        "attempts": [{**attempt.model_dump(mode="json"), "audio_path": None} for attempt in repository.attempts_for_child(child_id)],
        "progress": repository.snapshots_for_child(child_id),
        "messages": [message for message in repository.messages_for_child(child_id) if (message.sender_user_id == user.id or message.recipient_user_id == user.id)],
        "notes": repository.notes_for_child(child_id) if user.role == Role.therapist else [],
    }


@api.get("/audit-events", response_model=list[AuditEvent])
def audit_events(user: User = Depends(require_roles(Role.admin))) -> list[AuditEvent]:
    return repository.audits_for_organization(user.organization_id)


@api.get("/review-queue")
def review_queue(user: User = Depends(require_roles(Role.therapist, Role.admin))) -> list[dict]:
    result: list[dict] = []
    rows = repository.children_for_organization(user.organization_id) if user.role == Role.admin else repository.children_for_therapist(user.id)
    for child in rows:
        if not child.active or child.organization_id != user.organization_id:
            continue
        priority = review_priority(child, repository.attempts_for_child(child.id))
        plan = next((p for p in repository.plans_for_child(child.id) if p.active), None)
        upcoming = bool(plan and plan.review_date <= date.today() + timedelta(days=3))
        if priority or upcoming:
            result.append({"child": child, "priority": priority or "upcoming", "reviewDate": plan.review_date if plan else None})
    return result


@api.post("/notes")
async def create_note(payload: NoteCreate, user: User = Depends(require_roles(Role.therapist))) -> Note:
    child_for_user(payload.child_id, user)
    note = Note(child_id=payload.child_id, therapist_id=user.id, note=payload.note.strip())
    repository.add_note(note)
    log(user, "Added therapist note", "note", note.id)
    await realtime.broadcast("note_changed", {"child_id": str(note.child_id), "note_id": str(note.id)}, organization_id=user.organization_id, child_id=note.child_id)
    return note


@api.get("/notes/{child_id}")
def get_notes(child_id: UUID, user: User = Depends(require_roles(Role.therapist))) -> list[Note]:
    child_for_user(child_id, user)
    return repository.notes_for_child(child_id)


@api.patch("/notes/{note_id}", response_model=Note)
async def update_note(note_id: UUID, payload: NoteUpdate, user: User = Depends(require_roles(Role.therapist))) -> Note:
    note = repository.get_note(note_id)
    if not note:
        raise HTTPException(404, "Note not found")
    child_for_user(note.child_id, user)
    note.note = payload.note.strip()
    note.updated_at = datetime.now(timezone.utc)
    repository.update_note(note)
    log(user, "Updated therapist note", "note", note.id)
    await realtime.broadcast("note_changed", {"child_id": str(note.child_id), "note_id": str(note.id)}, organization_id=user.organization_id, child_id=note.child_id)
    return note


@api.delete("/notes/{note_id}", status_code=204)
async def delete_note(note_id: UUID, user: User = Depends(require_roles(Role.therapist))) -> None:
    note = repository.get_note(note_id)
    if not note:
        raise HTTPException(404, "Note not found")
    child_for_user(note.child_id, user)
    repository.delete_note(note.id)
    log(user, "Deleted therapist note", "note", note.id)
    await realtime.broadcast("note_changed", {"child_id": str(note.child_id), "note_id": str(note.id), "deleted": True}, organization_id=user.organization_id, child_id=note.child_id)


@api.get("/tongue-placement-guidance", response_model=list[TonguePlacement])
def tongue_placement_guidance(target_sound: str | None = None, user: User = Depends(current_user)) -> list[TonguePlacement]:
    guidance = repository.tongue_placements()
    return [item for item in guidance if not target_sound or item.target_sound.casefold() == target_sound.strip().casefold()]


@api.post("/tongue-placement-guidance", response_model=TonguePlacement, status_code=201)
async def create_tongue_placement(payload: TonguePlacementUpdate, user: User = Depends(require_roles(Role.admin))) -> TonguePlacement:
    placement = TonguePlacement(**payload.model_dump())
    repository.add_tongue_placement(placement)
    log(user, "Created tongue placement guidance", "tongue_placement", placement.id)
    await realtime.broadcast("guidance_changed", {"guidance_id": str(placement.id), "target_sound": placement.target_sound}, organization_id=user.organization_id)
    return placement


@api.patch("/tongue-placement-guidance/{guidance_id}", response_model=TonguePlacement)
async def update_tongue_placement(guidance_id: UUID, payload: TonguePlacementUpdate, user: User = Depends(require_roles(Role.admin))) -> TonguePlacement:
    placement = next((item for item in repository.tongue_placements() if item.id == guidance_id), None)
    if not placement:
        raise HTTPException(404, "Tongue placement guidance not found")
    updated = TonguePlacement(id=guidance_id, **payload.model_dump())
    repository.update_tongue_placement(updated)
    log(user, "Updated tongue placement guidance", "tongue_placement", guidance_id)
    await realtime.broadcast("guidance_changed", {"guidance_id": str(guidance_id), "target_sound": updated.target_sound}, organization_id=user.organization_id)
    return updated


@api.post("/messages")
async def create_message(payload: MessageCreate, user: User = Depends(current_user)) -> Message:
    child = child_for_user(payload.child_id, user)
    recipient = repository.get_user(payload.recipient_user_id)
    if not recipient or recipient.organization_id != user.organization_id:
        raise HTTPException(404, "Recipient not found")
    allowed_recipient_ids = {child.therapist_id, *child.caregiver_ids}
    if payload.recipient_user_id not in allowed_recipient_ids:
        raise HTTPException(403, "Recipient is not part of this child's care circle")
    if recipient.id == user.id:
        raise HTTPException(400, "Cannot send a message to yourself")
    message = Message(child_id=child.id, sender_user_id=user.id, recipient_user_id=recipient.id, body=payload.body.strip())
    repository.add_message(message)
    log(user, "Sent care-team message", "message", message.id)
    await realtime.broadcast("message_created", {"child_id": str(message.child_id), "message_id": str(message.id), "recipient_user_id": str(message.recipient_user_id)}, organization_id=user.organization_id, child_id=message.child_id, recipient_user_id=message.recipient_user_id)
    return message


@api.get("/messages/{child_id}")
def get_messages(child_id: UUID, user: User = Depends(current_user)) -> list[Message]:
    child_for_user(child_id, user)
    return sorted((m for m in repository.messages_for_child(child_id) if (m.sender_user_id == user.id or m.recipient_user_id == user.id)), key=lambda m: m.created_at)


@api.get("/curriculum")
def get_curriculum(user: User = Depends(current_user)):
    return repository.curriculum()


@api.post("/attempts/score-preview")
async def score_preview(
    child_id: UUID = Form(...),
    session_id: UUID | None = Form(default=None),
    word: str = Form(...),
    target_sound: str = Form("/s/"),
    word_position: str = Form("Initial"),
    client_transcription: str | None = Form(default=None, max_length=500),
    audio: UploadFile | None = File(default=None),
    user: User = Depends(require_roles(Role.child, Role.caregiver)),
):
    child_for_user(child_id, user)
    session = repository.get_session(session_id) if session_id else None
    if not settings.demo_mode and (not session or session.child_id != child_id or session.completed_at is not None):
        raise HTTPException(422, "A valid active practice session is required")
    validate_practice_target(child_id, word, target_sound, word_position)
    require_recording_consent(child_id)
    if not word or not word.strip():
        raise HTTPException(422, "Word is required")
    if not target_sound or not target_sound.strip():
        raise HTTPException(422, "Target sound is required")
    if audio is None:
        raise HTTPException(400, "Audio recording is required")
    media_type = normalized_audio_type(audio.content_type)
    if media_type not in AUDIO_EXTENSIONS:
        raise HTTPException(415, "Unsupported audio format")
    audio_bytes = await audio.read(MAX_AUDIO_BYTES + 1)
    if len(audio_bytes) > MAX_AUDIO_BYTES:
        raise HTTPException(413, "Audio recording is too large (maximum 5 MB)")
    if not audio_bytes:
        raise HTTPException(400, "Audio recording is empty")
    # This is a transcript-based practice heuristic, not a clinically validated
    # acoustic phoneme assessment. Never accept a client transcript as evidence.
    scorer = MockPronunciationScorer() if settings.demo_mode else LocalPronunciationScorer()
    if not _speech_slots.acquire(blocking=False):
        raise HTTPException(429, "Speech service is busy. Please try again in a moment.")
    try:
        if settings.demo_mode:
            transcription = "development transcript"
        else:
            if hosted_whisper_provider:
                transcription = await hosted_whisper_provider.transcribe(audio_bytes, media_type)
            else:
                transcription = await whisper_provider.transcribe(audio_bytes)

        result = scorer.score(
            word=word.strip(),
            target_sound=target_sound.strip(),
            audio_bytes=audio_bytes,
            transcription=transcription,
            content_type=audio.content_type,
        )
    except SpeechNotDetected as exc:
        raise HTTPException(422, "No speech was recognized. Speak clearly and try again.") from exc
    except Exception as exc:
        if isinstance(exc, HTTPException):
            raise
        logger.exception("Pronunciation scoring failed for child %s", child_id)
        raise HTTPException(503, "Pronunciation scoring is temporarily unavailable. Please try again.") from exc
    finally:
        _speech_slots.release()
    child_for_user(child_id, user)
    require_recording_consent(child_id)
    stored_name = f"{child_id}/{session.id if session else uuid4()}/{uuid4()}.{AUDIO_EXTENSIONS[media_type]}"
    try:
        stored_path = await run_in_threadpool(repository.store_audio, stored_name, audio_bytes, media_type)
    except (RepositoryError, RuntimeError) as exc:
        raise HTTPException(503, "Audio storage is unavailable") from exc
    token = create_scoring_token(actor_id=user.id, child_id=child_id, session_id=session.id if session else uuid4(), word=word.strip(), target_sound=target_sound.strip(), score=result.overall_score, transcription=transcription, provider=result.provider, audio_path=stored_path, word_position=word_position.strip())
    return {"overallScore": result.overall_score, "phonemes": result.phonemes, "provider": result.provider, "transcription": transcription, "scoringToken": token, "clinicalStatus": "development/mock" if settings.demo_mode else "practice/transcription-heuristic"}


@api.get("/attempts/{attempt_id}/audio")
def attempt_audio(attempt_id: UUID, user: User = Depends(current_user)) -> Response:
    attempt = repository.get_attempt(attempt_id)
    if not attempt:
        raise HTTPException(404, "Attempt not found")
    child_for_user(attempt.child_id, user)
    require_recording_consent(attempt.child_id)
    if not attempt.audio_path:
        raise HTTPException(404, "Audio is not available")
    try:
        recorded = repository.read_audio(attempt.audio_path)
    except (RepositoryError, OSError) as exc:
        logger.exception("Audio download failed")
        raise HTTPException(503, "Audio storage is temporarily unavailable") from exc
    if not recorded:
        raise HTTPException(404, "Audio is not available")
    data, content_type = recorded
    media_type = playback_type(data, content_type)
    if not data or not media_type or len(data) > MAX_AUDIO_BYTES:
        raise HTTPException(415, "This recording cannot be played")
    # The care relationship/consent can change while storage is responding.
    child_for_user(attempt.child_id, user)
    require_recording_consent(attempt.child_id)
    log(user, "Accessed practice recording", "attempt", attempt.id)
    return Response(data, media_type=media_type, headers={"Cache-Control": "private, no-store", "Content-Disposition": "inline"})


@api.post("/ai-guidance")
async def ai_guidance(payload: dict, user: User = Depends(require_roles(Role.therapist, Role.caregiver))):
    raw_child_id = payload.get("childId")
    try:
        child_id = UUID(str(raw_child_id))
    except (TypeError, ValueError) as exc:
        raise HTTPException(422, "childId is required") from exc
    child = child_for_user(child_id, user)
    plan = active_plan_for(child.id)
    raw_words = payload.get("selectedWords", [])
    allowed_words = {word.strip().casefold() for target in plan.targets for word in target.words}
    words = [
        str(word).strip()[:40]
        for word in raw_words
        if isinstance(word, str) and str(word).strip().casefold() in allowed_words
    ][:8] if isinstance(raw_words, list) else []
    args = {
        "child_name": "your child",
        "target_sound": plan.targets[0].sound,
        "mastery": child.mastery,
        "words": words or plan.targets[0].words[:5],
        "language": str(payload.get("language") or "en").lower(),
        "difficulty": str(payload.get("difficulty") or "steady").lower(),
        "therapy_goal": str(plan.cue or "keep practice calm and encouraging").strip()[:300],
        "attempt_result": "the current attempt",
    }
    fallback = DeterministicAIProvider()
    if settings.gemini_api_key:
        try:
            return {"guidance": await GeminiAIProvider().guidance(**args), "source": "gemini"}
        except Exception:
            pass
    return {"guidance": await fallback.guidance(**args), "source": "deterministic-fallback"}


@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket) -> None:
    origin = websocket.headers.get("origin")
    if settings.is_production and origin not in settings.cors_origin_list:
        await websocket.close(code=1008)
        return
    ticket = websocket.query_params.get("ticket", "")
    try:
        user_id, role = decode_realtime_identity(ticket)
    except ValueError:
        await websocket.close(code=1008)
        return
    user = await run_in_threadpool(repository.get_user, user_id)
    if not user:
        await websocket.close(code=1008)
        return
    try:
        user = await run_in_threadpool(resolve_workspace, user, role)
    except (HTTPException, RepositoryError):
        await websocket.close(code=1008)
        return
    await realtime.connect(websocket, user)
    try:
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        realtime.disconnect(websocket)
    except Exception:
        realtime.disconnect(websocket)


app.include_router(api)
