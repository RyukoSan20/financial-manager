"""Auto-generate transactions from recurring rules."""

from datetime import date, datetime
from decimal import Decimal
from sqlalchemy.orm import Session
from app.models.recurring import RecurringRule
from app.models.transaction import Transaction
from app.models.account import Account
from app.core.database import SessionLocal


def calculate_next_occurrence(rule: RecurringRule, from_date: date = None) -> date:
    """Calculate next occurrence date based on frequency."""
    from datetime import timedelta
    if from_date is None:
        from_date = date.today()
    
    freq = rule.frequency
    interval = rule.interval_value
    
    if freq == "daily":
        return from_date + timedelta(days=interval)
    elif freq == "weekly":
        return from_date + timedelta(weeks=interval)
    elif freq == "biweekly":
        return from_date + timedelta(weeks=2 * interval)
    elif freq == "monthly":
        month = from_date.month + interval
        year = from_date.year
        while month > 12:
            month -= 12
            year += 1
        day = min(from_date.day, [31, 29 if year % 4 == 0 else 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31][month - 1])
        return date(year, month, day)
    elif freq == "quarterly":
        return calculate_next_occurrence(
            RecurringRule(frequency="monthly", interval_value=3 * interval, day_of_month=rule.day_of_month),
            from_date
        )
    elif freq == "yearly":
        return date(from_date.year + interval, from_date.month, from_date.day)
    else:
        return from_date + timedelta(days=30)


def _write_occurrence(db: Session, rule: RecurringRule, account: Account, due: date) -> bool:
    """Write the rows of one due day and move the balances. False when that day already exists."""
    exists = db.query(Transaction.id).filter(
        Transaction.user_id == rule.user_id,
        Transaction.recurring_rule_id == rule.id,
        Transaction.date == due,
    ).first()
    if exists:
        return False

    amount = Decimal(str(rule.amount))
    common = dict(
        user_id=rule.user_id,
        category_id=rule.category_id,
        amount=amount,
        currency=rule.currency or "IDR",
        notes=f"{rule.notes or ''} [Recurring:{rule.id}]".strip(),
        date=due,
        is_recurring=True,
        recurring_rule_id=rule.id,
    )
    income = rule.type == "income"
    account.balance += amount if income else -amount
    db.add(Transaction(
        account_id=account.id,
        type="income" if income else "expense",
        description=rule.description or "Recurring transaction",
        **common,
    ))

    if rule.type == "transfer" and rule.to_account_id:
        to_account = db.query(Account).filter(
            Account.id == rule.to_account_id,
            Account.user_id == rule.user_id
        ).first()
        if not to_account:
            raise ValueError("destination account not found")
        to_account.balance += amount
        db.add(Transaction(
            account_id=to_account.id,
            type="income",
            description=f"Transfer from {account.name}",
            **common,
        ))
    return True


def process_due_recurring_rules(force_today: bool = False, user_id: int = None):
    """
    Process all due recurring rules and auto-generate transactions.
    This should be called by a cron job (e.g., every hour or daily).
    Args:
        force_today: If True, process rules even if next_occurrence > today (for manual "Process Now")
        user_id: When given, only the rules of that user are processed.
            A caller that acts on behalf of one reader must never touch
            another reader's rules.
    Returns: dict with processed count and results
    """
    db = SessionLocal()
    results = {
        "processed": 0,
        "created": 0,
        "skipped": 0,
        "errors": 0,
        "details": []
    }
    
    try:
        today = date.today()
        
        # Get all active recurring rules
        due_query = db.query(RecurringRule).filter(
            RecurringRule.is_active == True
        )
        if user_id is not None:
            due_query = due_query.filter(RecurringRule.user_id == user_id)
        due_rules = due_query.all()
        
        results["processed"] = len(due_rules)
        
        for rule in due_rules:
            rule_id = rule.id
            try:
                if not rule.auto_generate and not force_today:
                    results["skipped"] += 1
                    results["details"].append(f"Rule {rule_id}: Automatic generation is off")
                    continue

                due = rule.next_occurrence or rule.start_date
                if due > today:
                    if not force_today:
                        results["skipped"] += 1
                        results["details"].append(f"Rule {rule_id}: Not due yet (next: {due})")
                        continue
                    due = today  # "Process Now" on a rule that is not due

                account = db.query(Account).filter(
                    Account.id == rule.account_id,
                    Account.user_id == rule.user_id
                ).first()
                if not account:
                    results["details"].append(f"Rule {rule_id}: Account not found, skipping")
                    continue

                # Every missed day is written on the day it was due, so a
                # scheduler that was down does not lose or move anything.
                # One commit per rule: all of its days, or none of them.
                created = 0
                while due <= today and not (rule.end_date and due > rule.end_date):
                    if _write_occurrence(db, rule, account, due):
                        created += 1
                    due = calculate_next_occurrence(rule, due)
                rule.next_occurrence = due
                db.commit()
                results["created"] += created
                results["details"].append(f"Rule {rule_id}: {created} created - next: {due}")

            except Exception as e:
                db.rollback()
                results["errors"] += 1
                results["details"].append(f"Rule {rule_id}: Error - {str(e)}")

    except Exception as e:
        results["error"] = str(e)
    finally:
        db.close()
    
    return results


def generate_single_rule(rule_id: int):
    """Process a single recurring rule (for manual trigger)."""
    db = SessionLocal()
    try:
        rule = db.query(RecurringRule).filter(RecurringRule.id == rule_id).first()
        if not rule:
            return {"error": "Rule not found"}
        
        # Temporarily set next_occurrence to today to trigger processing
        original_next = rule.next_occurrence
        rule.next_occurrence = date.today()
        db.commit()
        
        # Process
        result = process_due_recurring_rules()
        
        # Restore if not processed
        if rule.next_occurrence == date.today():
            rule.next_occurrence = original_next
            db.commit()
            
        return result
        
    finally:
        db.close()
