import subprocess
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from signa import db as signa_db
from signa import ratelimit
from signa.config import get_settings
from signa.db import Base, make_engine
from signa.languages import ensure_languages
from signa.models import Group, Membership, Organisation, OrgMember, Role, User
from signa.security import hash_secret

PASSWORD = "correct horse"


@pytest.fixture(autouse=True)
def settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("SIGNA_DATABASE_URL", f"sqlite:///{tmp_path}/test.db")
    monkeypatch.setenv("SIGNA_MEDIA_DIR", str(tmp_path / "media"))
    monkeypatch.setenv("SIGNA_RUN_WORKER", "false")
    get_settings.cache_clear()
    ratelimit.reset()
    engine = make_engine(get_settings().database_url)
    Base.metadata.create_all(engine)
    signa_db.set_engine(engine)
    yield
    engine.dispose()
    get_settings.cache_clear()


@pytest.fixture
def db() -> Iterator[Session]:
    with signa_db.session_factory()() as session:
        yield session


@pytest.fixture
def app_client() -> Iterator[TestClient]:
    from signa.main import create_app

    with TestClient(create_app(run_worker=False), headers={"X-Signa-Client": "web"}) as client:
        yield client


def make_org(db: Session, slug: str = "school", name: str = "School") -> Organisation:
    ensure_languages(db)
    org = Organisation(name=name, slug=slug, language_code="vgt")
    db.add(org)
    db.commit()
    return org


def make_group(db: Session, org: Organisation, code: str, year: int = 1) -> Group:
    g = Group(
        org_id=org.id, year=year, weekday="tue", label=f"Jaar {year} · {code}", invite_code=code
    )
    db.add(g)
    db.commit()
    return g


@pytest.fixture
def org(db: Session) -> Organisation:
    return make_org(db)


@pytest.fixture
def group(db: Session, org: Organisation) -> Group:
    g = Group(
        org_id=org.id, year=1, weekday="tue", label="Jaar 1 · dinsdag", invite_code="invite-1"
    )
    db.add(g)
    db.commit()
    return g


def make_user(
    db: Session,
    username: str,
    role: Role,
    group: Group | None = None,
    org: Organisation | None = None,
    superadmin: bool = False,
) -> User:
    """A user with ``role`` in the group's (or the given) organisation."""
    user = User(username=username, password_hash=hash_secret(PASSWORD), is_superadmin=superadmin)
    db.add(user)
    db.flush()
    org_id = group.org_id if group else (org.id if org else None)
    if org_id is None:
        org_id = db.query(Organisation.id).order_by(Organisation.id).limit(1).scalar()
    if org_id is not None:
        db.add(OrgMember(user_id=user.id, org_id=org_id, role=role))
    if group:
        db.add(Membership(user_id=user.id, group_id=group.id))
    db.commit()
    return user


def login(client: TestClient, username: str) -> TestClient:
    r = client.post("/api/v1/auth/login", json={"username": username, "password": PASSWORD})
    assert r.status_code == 200, r.text
    return client


@pytest.fixture
def student(app_client: TestClient, db: Session, group: Group) -> TestClient:
    make_user(db, "student1", Role.student, group)
    return login(app_client, "student1")


@pytest.fixture
def teacher(app_client: TestClient, db: Session, group: Group) -> TestClient:
    make_user(db, "teacher1", Role.teacher, group)
    return login(app_client, "teacher1")


@pytest.fixture
def admin(app_client: TestClient, db: Session, org: Organisation) -> TestClient:
    make_user(db, "admin1", Role.admin, org=org)
    return login(app_client, "admin1")


@pytest.fixture
def superadmin(app_client: TestClient, db: Session) -> TestClient:
    ensure_languages(db)
    db.commit()
    make_user(db, "root", Role.admin, superadmin=True)
    return login(app_client, "root")


@pytest.fixture(scope="session")
def sample_video(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Three moving parts separated by still frames: 1s move, 1.5s still, three times."""
    out = tmp_path_factory.mktemp("video") / "sample.mp4"
    filters = []
    for i in range(3):
        filters.append(f"[0]trim=start={i}:duration=1,setpts=PTS-STARTPTS[m{i}]")
        filters.append(f"[1]trim=duration=1.5,setpts=PTS-STARTPTS[s{i}]")
    filters.append("".join(f"[m{i}][s{i}]" for i in range(3)) + "concat=n=6:v=1:a=0[out]")
    subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", "testsrc2=s=320x240:r=30:d=4",
            "-f", "lavfi", "-i", "color=c=gray:s=320x240:r=30:d=2",
            "-filter_complex", ";".join(filters), "-map", "[out]",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", str(out),
        ],
        check=True,
    )  # fmt: skip
    return out


@pytest.fixture(scope="session")
def noisy_video(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Like a real class video: the signer rests (1.5 s) before, between and after three
    signs (1 s each), and camera noise means no frame is ever truly still."""
    out = tmp_path_factory.mktemp("video") / "noisy.mp4"
    filters = ["[1]trim=duration=1.5,setpts=PTS-STARTPTS,split=4[r0][r1][r2][r3]"]
    for i in range(3):
        filters.append(f"[0]trim=start={i}:duration=1,setpts=PTS-STARTPTS[m{i}]")
    filters.append("[r0][m0][r1][m1][r2][m2][r3]concat=n=7:v=1:a=0,noise=alls=25:allf=t[out]")
    subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", "testsrc2=s=320x240:r=30:d=4",
            "-f", "lavfi", "-i", "color=c=gray:s=320x240:r=30:d=2",
            "-filter_complex", ";".join(filters), "-map", "[out]",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", str(out),
        ],
        check=True,
    )  # fmt: skip
    return out
