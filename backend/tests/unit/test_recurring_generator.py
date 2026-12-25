"""The recurring generator writes real rows, on the days they were due."""
from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.main  # noqa: F401  registers every model
from app.core.database import Base
from app.models.account import Account
from app.models.recurring import RecurringRule
from app.models.transaction import Transaction
from app.services import recurring_generator as gen


class Today(date):
    @classmethod
    def today(cls):
        return cls(2026, 12, 26)


@pytest.fixture
def db(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    tables = [Base.metadata.tables[n] for n in ("accounts", "recurring_rules", "transactions")]
    Base.metadata.create_all(engine, tables=tables)
    make = sessionmaker(bind=engine, autoflush=False)
    monkeypatch.setattr(gen, "SessionLocal", make)
    monkeypatch.setattr(gen, "date", Today)
    session = make()
    session.add(Account(id=1, user_id=1, name="Bank", account_type="bank", balance=Decimal("100")))
    session.commit()
    yield session
    session.close()


def rule(db, **kw):
    data = dict(id=2, user_id=1, type="income", amount=Decimal("50"), account_id=1, frequency="monthly",
                interval_value=1, start_date=date(2026, 10, 23), next_occurrence=date(2026, 11, 24))
    db.add(RecurringRule(**{**data, **kw}))
    db.commit()


def state(db):
    db.expire_all()
    rows = db.query(Transaction).order_by(Transaction.date).all()
    return [r.date.isoformat() for r in rows], db.get(Account, 1).balance, db.get(RecurringRule, 2).next_occurrence.isoformat()


def test_missed_days_are_written_on_the_day_they_were_due(db):
    rule(db)
    got = gen.process_due_recurring_rules()
    assert got["errors"] == 0 and got["created"] == 2
    assert state(db) == (["2026-11-24", "2026-12-24"], Decimal("200"), "2027-01-24")
    row = db.query(Transaction).first()
    assert row.is_recurring and row.recurring_rule_id == 2


def test_a_second_run_writes_nothing(db):
    rule(db)
    gen.process_due_recurring_rules()
    before = state(db)
    assert gen.process_due_recurring_rules()["created"] == 0 and state(db) == before


def test_nothing_is_written_after_the_end_date(db):
    rule(db, end_date=date(2026, 12, 1))
    gen.process_due_recurring_rules()
    assert state(db)[:2] == (["2026-11-24"], Decimal("150"))


def test_a_rule_with_auto_generate_off_waits_for_the_reader(db):
    rule(db, auto_generate=False)
    assert gen.process_due_recurring_rules()["created"] == 0
    assert state(db)[1] == Decimal("100")


def test_process_now_writes_today_when_nothing_is_due(db):
    rule(db, next_occurrence=date(2027, 1, 24))
    assert gen.process_due_recurring_rules(force_today=True)["created"] == 1
    assert state(db)[0] == ["2026-12-26"]
