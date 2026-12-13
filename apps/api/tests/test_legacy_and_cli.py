import shutil
import sqlite3
from pathlib import Path

import pytest
from sqlalchemy import create_engine, inspect, select
from sqlalchemy.orm import Session

from signa import db as signa_db
from signa.config import get_settings
from signa.db import Base
from signa.legacy import import_legacy, lesson_of
from signa.models import Organisation, Word
from tests.conftest import make_org


def _lexicon(tmp_path: Path, sample: Path) -> tuple[Path, Path]:
    videos = tmp_path / "old"
    videos.mkdir()
    shutil.copy(sample, videos / "a.mp4")
    shutil.copy(sample, videos / "b.mp4")
    path = tmp_path / "lexicon.db"
    con = sqlite3.connect(path)
    con.execute(
        "CREATE TABLE lexicon (guid TEXT, word TEXT, year INT, list_number TEXT, video_file TEXT)"
    )
    con.executemany(
        "INSERT INTO lexicon VALUES (?,?,?,?,?)",
        [
            ("g1", "huis", 1, "1.1", "a.mp4"),
            ("g2", "huis", 1, "1.1", "b.mp4"),  # same word: second clip
            ("g3", "huis", 2, "1.1", "a.mp4"),  # year 2 reuses list numbers
            ("g4", "kat", 1, "1.2", "missing.mp4"),
            ("g5", "", 1, "1.2", "a.mp4"),
        ],
    )
    con.commit()
    con.close()
    return path, videos


def test_import_legacy(db: Session, tmp_path: Path, sample_video: Path, org: Organisation) -> None:
    lexicon, videos = _lexicon(tmp_path, sample_video)
    dry = import_legacy(db, org.id, lexicon, videos, dry_run=True)
    assert dry.words_created == 0 and len(dry.problems) == 1

    report = import_legacy(db, org.id, lexicon, videos, workers=2)
    assert report.words_created == 3
    assert report.clips_created == 3
    assert [p["guid"] for p in report.problems] == ["g4"]
    assert [s["guid"] for s in report.skipped] == ["g5"]
    words = db.scalars(select(Word).order_by(Word.id)).all()
    assert [(w.gloss, w.year, w.list_number, w.lesson, len(w.clips)) for w in words] == [
        ("huis", 1, "1.1", 1, 2),
        ("huis", 2, "1.1", 1, 1),
        ("kat", 1, "1.2", 1, 0),
    ]
    assert words[0].legacy_id == "g1"
    assert "| g4 | kat |" in report.to_markdown()

    again = import_legacy(db, org.id, lexicon, videos)
    assert again.words_created == 0

    # Another school can import the same list: its words are its own.
    other = make_org(db, "other", "Other")
    assert import_legacy(db, other.id, lexicon, videos).words_created == 3


def test_import_legacy_without_year(
    db: Session, tmp_path: Path, sample_video: Path, org: Organisation
) -> None:
    # The old app only added the year column when year 2 came; older databases lack it.
    videos = tmp_path / "old"
    videos.mkdir()
    shutil.copy(sample_video, videos / "a.mp4")
    lexicon = tmp_path / "lexicon.db"
    con = sqlite3.connect(lexicon)
    con.execute(
        "CREATE TABLE words (guid TEXT PRIMARY KEY, word TEXT NOT NULL, list_number TEXT,"
        " video_file TEXT NOT NULL, created_at TEXT, embedding BLOB)"
    )
    con.execute("CREATE VIRTUAL TABLE words_fts USING fts5(guid UNINDEXED, word)")
    con.execute(
        "INSERT INTO words (guid, word, list_number, video_file)"
        " VALUES ('g1', 'huis', '2.1', 'a.mp4')"
    )
    con.commit()
    con.close()

    report = import_legacy(db, org.id, lexicon, videos)
    assert report.words_created == 1
    word = db.scalars(select(Word)).one()
    assert (word.gloss, word.year, word.list_number, word.legacy_id) == ("huis", 1, "2.1", "g1")


def test_lesson_of() -> None:
    assert lesson_of("3.2") == 3
    assert lesson_of(None) is None
    assert lesson_of("x") is None


def test_migrations_match_models(tmp_path: Path, monkeypatch) -> None:
    from signa.cli import migrate

    url = f"sqlite:///{tmp_path}/migrated.db"
    monkeypatch.setenv("SIGNA_DATABASE_URL", url)
    get_settings.cache_clear()
    signa_db.set_engine(signa_db.make_engine(url))
    migrate()
    engine = create_engine(url)
    tables = set(inspect(engine).get_table_names()) - {"alembic_version"}
    assert tables == set(Base.metadata.tables)
    for name, table in Base.metadata.tables.items():
        cols = {c["name"] for c in inspect(engine).get_columns(name)}
        assert cols == set(table.columns.keys()), name


def test_demo_seed(db: Session) -> None:
    from signa.demo import DEMO_WORDS, SECOND_WORDS, seed_demo

    counts = seed_demo(db)
    words = [*DEMO_WORDS.values(), *SECOND_WORDS.values()]
    assert counts["words"] == sum(len(v) for v in words)
    assert counts["users"] == 3
    assert seed_demo(db)["words"] == 0


def test_backup_keeps_newest(db: Session, tmp_path: Path, monkeypatch, org: Organisation) -> None:
    import os

    from signa.backup import backup

    monkeypatch.setenv("SIGNA_BACKUP_DIR", str(tmp_path / "backups"))
    get_settings.cache_clear()
    db.add(Word(org_id=org.id, gloss="huis", year=1))
    db.commit()
    paths = []
    for i in range(3):
        p = backup(f"t{i}", keep=2)
        assert p is not None
        os.utime(p, (1000 + i, 1000 + i))
        paths.append(p)
    left = sorted((tmp_path / "backups").glob("*.db"))
    assert len(left) == 2 and paths[0] not in left
    con = sqlite3.connect(paths[-1])
    assert con.execute("select gloss from words").fetchone() == ("huis",)


def test_health_reports_environment(app_client, monkeypatch) -> None:
    monkeypatch.setenv("SIGNA_ENVIRONMENT", "dev")
    monkeypatch.setenv("SIGNA_RELEASE", "abc123")
    get_settings.cache_clear()
    body = app_client.get("/api/v1/health").json()
    assert body["environment"] == "dev" and body["release"] == "abc123"


def test_demo_password(db: Session) -> None:
    from signa.demo import seed_demo, set_demo_passwords
    from signa.models import User
    from signa.security import verify_secret

    seed_demo(db, password="dev-secret")
    admin = db.scalars(select(User).where(User.username == "admin")).one()
    assert verify_secret(admin.password_hash, "dev-secret")
    assert not verify_secret(admin.password_hash, "demo-admin")

    assert set_demo_passwords(db, "rotated") == 3
    db.refresh(admin)
    assert verify_secret(admin.password_hash, "rotated")


def test_dev_needs_demo_password(monkeypatch: pytest.MonkeyPatch) -> None:
    from signa import cli
    from signa.config import get_settings

    monkeypatch.setenv("SIGNA_ENVIRONMENT", "dev")
    monkeypatch.setenv("SIGNA_SEED_DEMO", "true")
    get_settings.cache_clear()
    monkeypatch.setattr(cli, "migrate", lambda: None)
    with pytest.raises(SystemExit, match="SIGNA_DEMO_PASSWORD"):
        cli.serve("127.0.0.1", 0)
