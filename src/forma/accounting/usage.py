"""Local, metadata-only API usage ledger. Estimates are never provider invoices.

One row per upstream attempt, before parsing/validation/cancellation. No prompts,
responses, URLs, response IDs or credentials are stored. Monetary values use
integer nanodollars; rates are USD per million tokens. Historical estimates keep
then-current prices instead of changing when a tariff is edited.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import threading
import time
from contextlib import closing, contextmanager
from datetime import datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from forma.accounting.context import current_attribution, opaque_id
from forma.core.models import FormaError
from forma.settings.config import data_directory
from forma.settings.connection import connection_identity, legacy_connection_urls, legacy_endpoint

PRICE_DATE = "2026-12-24"
PRICE_URL = "https://developers.openai.com/api/docs/pricing"
# Standard processing: input, cached input, output. Cache writes replace the
# ordinary input rate (1.25x for 30m, 2.5x for 12h); they are not an additive fee.
OPENAI_RATES = {
    "gpt-6-astra": ("10", "1", "50"),
    "gpt-6.2-sol": ("2", ".10", "10"),
    "gpt-6.1-sol": ("2", ".10", "10"),
    "gpt-6.1-terra": ("1", ".05", "5"),
    "gpt-6-luna": (".10", ".01", ".50"),
    "gpt-6-sol": ("2", ".20", "10"),
    "gpt-5.6-sol": ("4", ".40", "20"),
    "gpt-5.6-terra": ("2", ".20", "12"),
    "gpt-5.6-luna": (".20", ".02", "1.20"),
    "gpt-5.5": ("5", ".50", "30"),
    "gpt-5.5-pro": ("30", "30", "180"),
    "gpt-5.4": ("2.5", ".25", "15"),
    "gpt-5.4-pro": ("30", "30", "180"),
    "gpt-5.4-mini": (".75", ".075", "4.5"),
    "gpt-5.4-nano": (".20", ".02", "1.25"),
    "gpt-5.2": ("1.75", ".175", "14"),
    "gpt-5.2-pro": ("21", "21", "168"),
    "gpt-5.1": ("1.25", ".125", "10"),
    "gpt-5": ("1.25", ".125", "10"),
    "gpt-5-mini": (".25", ".025", "2"),
    "gpt-5-nano": (".05", ".005", ".40"),
    "gpt-5-pro": ("15", "15", "120"),
    "gpt-4.1": ("2", ".50", "8"),
    "gpt-4.1-mini": (".40", ".10", "1.60"),
    "gpt-4o": ("2.5", "1.25", "10"),
    "gpt-4o-mini": (".15", ".075", ".60"),
    "o3": ("2", ".50", "8"),
    "o3-pro": ("20", "20", "80"),
}
LONG_CONTEXT = {
    "gpt-6-astra",
    "gpt-6.2-sol",
    "gpt-6.1-sol",
    "gpt-6.1-terra",
    "gpt-6-luna",
    "gpt-6-sol",
    "gpt-5.6-sol",
    "gpt-5.6-terra",
    "gpt-5.6-luna",
    "gpt-5.5",
    "gpt-5.5-pro",
    "gpt-5.4",
    "gpt-5.4-pro",
}
CACHE_WRITE_MODELS = {name for name in OPENAI_RATES if name.startswith(("gpt-6", "gpt-5.6-"))}
_LOCK = threading.Lock()
_FAILURES: set[tuple[str, str]] = set()


def scope(settings) -> str:
    identity = connection_identity(settings.base_url, settings.api_mode)
    return hashlib.sha256((identity.key + "\0" + settings.api_key).encode()).hexdigest()


def official_openai(settings) -> bool:
    identity = connection_identity(settings.base_url, settings.api_mode)
    return identity.family == "openai" and identity.root == "https://api.openai.com/v1"


def model_name(value, key="") -> str:
    # Never persist unbounded or arbitrary text returned by a provider.
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_./:@+-]{1,160}", value):
        return "unknown"
    return "unknown" if key and key in value else value


def amount(value, *, maximum="1000000") -> Decimal:
    try:
        parsed = Decimal(str(value).strip().replace(",", "."))
        if not parsed.is_finite() or not 0 <= parsed <= Decimal(maximum):
            raise ValueError
        return parsed.quantize(Decimal(".000001"))
    except (InvalidOperation, ValueError):
        raise ValueError("Invalid monetary amount") from None


def money(nano: int | None) -> str:
    if nano is None:
        return "—"
    value = Decimal(nano) / 1_000_000_000
    if value and abs(value) < Decimal(".000001"):
        return "< $0.000001" if value > 0 else "> -$0.000001"
    whole, fraction = f"{value:,.6f}".split(".")
    return "$" + whole + "." + fraction.rstrip("0").ljust(2, "0")


def _count(value):
    return value if type(value) is int and 0 <= value <= 1_000_000_000 else None


def token_counts(mode: str, data: dict) -> tuple[int, int, int] | None:
    """Input includes cached input; output already includes reasoning tokens."""
    usage = data.get("usageMetadata" if mode == "gemini" else "usage")
    if not isinstance(usage, dict):
        return None
    if mode == "gemini":
        incoming = _count(usage.get("promptTokenCount"))
        cached = _count(usage.get("cachedContentTokenCount", 0))
        outgoing = _count(usage.get("candidatesTokenCount"))
        thinking = _count(usage.get("thoughtsTokenCount", 0))
        if incoming is None or outgoing is None or thinking is None:
            return None
        outgoing += thinking
        # Unexplained tokens have no established price bucket. A reported
        # total is a consistency check, never a substitute for output usage.
        if "totalTokenCount" in usage and _count(usage["totalTokenCount"]) != incoming + outgoing:
            return None
    elif mode == "anthropic":
        incoming = _count(usage.get("input_tokens"))
        cached = _count(usage.get("cache_read_input_tokens", 0))
        writes = _count(usage.get("cache_creation_input_tokens", 0))
        outgoing = _count(usage.get("output_tokens"))
        if incoming is not None and cached is not None and writes is not None:
            incoming += cached + writes
        else:
            incoming = None
    else:
        incoming = _count(usage.get("input_tokens", usage.get("prompt_tokens")))
        outgoing = _count(usage.get("output_tokens", usage.get("completion_tokens")))
        details = usage.get("input_tokens_details", usage.get("prompt_tokens_details")) or {}
        cached = _count(details.get("cached_tokens", 0)) if isinstance(details, dict) else None
    if incoming is None or outgoing is None or cached is None or cached > incoming:
        return None
    return incoming, cached, outgoing


def cache_write_counts(mode: str, data: dict):
    """Read disjoint write buckets; None means malformed, a null total is missing.

    Forma sends no extended TTL: a total without lifetime detail uses the default
    30m lifetime. For Responses, explicit lifetime buckets take precedence.
    """
    usage = data.get("usage") or {}
    if not isinstance(usage, dict):
        return None
    if mode == "gemini":
        return 0, 0, 0  # Forma does not create Gemini explicit context caches.
    if mode == "anthropic":
        total = _count(usage.get("cache_creation_input_tokens", 0))
        return (total, total, 0) if total is not None else None
    details = usage.get("input_tokens_details", usage.get("prompt_tokens_details")) or {}
    if not isinstance(details, dict):
        return None
    if "cache_write_tokens" not in details:
        return None, None, None
    total = _count(details["cache_write_tokens"])
    if total is None:
        return None
    lifetimes = details.get("cache_write_tokens_details")
    if lifetimes is None:
        return total, total, 0
    if not isinstance(lifetimes, dict):
        return None
    short, long = (_count(lifetimes.get(key)) for key in ("ttl_30m_tokens", "ttl_12h_tokens"))
    if short is None or long is None or short + long != total:
        return None
    return total, short, long


def estimate(settings, model, counts, tier, override, timestamp, writes=(0, 0, 0)):
    if counts is None:
        return None, "missing_usage"
    if writes is None or (writes[0] is not None and writes[0] + counts[1] > counts[0]):
        return None, "invalid_usage"
    name = re.sub(r"-\d{4}-\d{2}-\d{2}$", "", model)
    openai = official_openai(settings)
    write_pricing = openai and name in CACHE_WRITE_MODELS
    if override is not None:
        rates, source = tuple(map(Decimal, override)), "manual"
    else:
        if not openai or tier not in (None, "default", "standard"):
            return None, "unknown_tariff"
        if name not in OPENAI_RATES:
            return None, "unknown_tariff"
        if name == "gpt-5.6-sol" and timestamp >= 1796083200:  # 2026-12-01 UTC
            return None, "expired_tariff"
        rates = tuple(map(Decimal, OPENAI_RATES[name]))
        if name in LONG_CONTEXT and counts[0] > 272_000:
            rates = rates[0] * 2, rates[1] * 2, rates[2] * Decimal("1.5")
        source = "openai_standard_" + PRICE_DATE
    incoming, cached, outgoing = counts
    written, short, long = writes
    if written and not write_pricing:
        # A three-part manual tariff does not establish another provider's write fee.
        return None, "unknown_write_tariff"
    if written is None and write_pricing:
        # Keep only a lower bound; do not invent a zero write count.
        source += "_cache_unknown"
    written, short, long = written or 0, short or 0, long or 0
    cost = (
        (incoming - cached - written) * rates[0]
        + cached * rates[1]
        + short * rates[0] * Decimal("1.25")
        + long * rates[0] * Decimal("2.5")
        + outgoing * rates[2]
    ) * 1000
    return int(cost.to_integral_value(rounding=ROUND_HALF_UP)), source


class UsageLedger:
    def __init__(self, path=None):
        self.path = path or data_directory() / "usage.sqlite3"

    @contextmanager
    def connect(self):
        # SQLite otherwise creates the metadata ledger with the process umask.
        # Repair older ledgers before opening them, without changing their data.
        descriptor = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            if os.name != "nt":
                os.fchmod(descriptor, 0o600)
        finally:
            os.close(descriptor)
        with closing(sqlite3.connect(self.path, timeout=0.5)) as db:
            db.row_factory = sqlite3.Row
            if db.execute("PRAGMA user_version").fetchone()[0] != 3:
                with db:
                    db.execute("BEGIN IMMEDIATE")
                    version = db.execute("PRAGMA user_version").fetchone()[0]
                    if version not in (0, 1, 2, 3):
                        raise sqlite3.DatabaseError("Unsupported usage database version")
                    if version == 0:
                        for statement in (
                            "CREATE TABLE requests (id INTEGER PRIMARY KEY, account TEXT NOT NULL, at REAL NOT NULL, "
                            "model TEXT NOT NULL, status INTEGER NOT NULL, input INTEGER, cached INTEGER, output INTEGER, "
                            "cost INTEGER, price_source TEXT NOT NULL)",
                            "CREATE INDEX requests_scope ON requests(account, at)",
                            "CREATE TABLE tariffs (account TEXT NOT NULL, model TEXT NOT NULL, input TEXT NOT NULL, "
                            "cached TEXT NOT NULL, output TEXT NOT NULL, PRIMARY KEY(account, model))",
                            "CREATE TABLE balances (account TEXT PRIMARY KEY, amount INTEGER NOT NULL, after_id INTEGER NOT NULL, at REAL NOT NULL)",
                        ):
                            db.execute(statement)
                    if version in (0, 1):
                        for definition in (
                            "cache_write INTEGER",
                            "write_long INTEGER",
                            "service_tier TEXT",
                            "uncertain INTEGER NOT NULL DEFAULT 0",
                        ):
                            db.execute("ALTER TABLE requests ADD COLUMN " + definition)
                        # Version 1 discarded cache-write usage. Never silently relabel
                        # its old estimates as complete or reconstruct missing counts.
                        db.execute(
                            "UPDATE requests SET uncertain=CASE WHEN price_source='manual' THEN 2 ELSE 1 END "
                            "WHERE cost IS NOT NULL AND (price_source='manual' OR "
                            "(price_source LIKE 'openai_standard_%' AND "
                            "(model LIKE 'gpt-6%' OR model LIKE 'gpt-5.6-%')))"
                        )
                    if version in (0, 1, 2):
                        for definition in (
                            "run_id TEXT NOT NULL DEFAULT ''",
                            "document_id TEXT NOT NULL DEFAULT ''",
                            "stage TEXT NOT NULL DEFAULT 'unknown'",
                            "attempt INTEGER NOT NULL DEFAULT 0",
                            "reason TEXT NOT NULL DEFAULT 'legacy'",
                        ):
                            db.execute("ALTER TABLE requests ADD COLUMN " + definition)
                        db.execute("CREATE INDEX requests_operation ON requests(account,run_id,document_id)")
                        db.execute("PRAGMA user_version=3")
            with db:
                db.execute("CREATE TABLE IF NOT EXISTS account_aliases (account TEXT NOT NULL, alias TEXT NOT NULL, PRIMARY KEY(account,alias))")
                yield db

    @staticmethod
    def _accounts(db, settings):
        """Link only proven legacy profiles; historical rows are never rewritten.

        Legacy scopes did not record protocol or URL. An active saved profile
        provides the only migration proof; arbitrary hashed accounts are not
        guessed. IN queries count each original request ID once.
        """
        account = scope(settings)
        aliases = {
            hashlib.sha256((legacy_endpoint(url) + "\0" + settings.api_key).encode()).hexdigest()
            for url in legacy_connection_urls(settings)
        } - {account}
        if aliases:
            db.executemany("INSERT OR IGNORE INTO account_aliases VALUES(?,?)", ((account, alias) for alias in aliases))
        known = {row[0] for row in db.execute("SELECT alias FROM account_aliases WHERE account=? LIMIT 129", (account,))}
        if len(known) > 128:
            raise sqlite3.DatabaseError("Too many usage account aliases")
        return account, tuple(sorted({account, *known}))

    @staticmethod
    def _placeholders(accounts):
        return ",".join("?" for _ in accounts)

    @classmethod
    def _tariff(cls, db, account, accounts, model):
        rows = db.execute(
            f"SELECT account,input,cached,output FROM tariffs WHERE account IN ({cls._placeholders(accounts)}) AND model=?",
            (*accounts, model),
        ).fetchall()
        current = next((tuple(row)[1:] for row in rows if row[0] == account), None)
        if current is not None:
            return current
        values = {tuple(row)[1:] for row in rows}
        # Conflicting old tariffs have no timestamp: do not guess which rate
        # the user intended. A new explicit tariff resolves the conflict.
        return next(iter(values)) if len(values) == 1 else None

    def record(self, settings, raw, *, model="", status=200, timestamp=None, attempt=1, reason=None):
        now = time.time() if timestamp is None else timestamp
        try:
            data = json.loads(raw) if isinstance(raw, (str, bytes)) else raw
        except (ValueError, UnicodeError, RecursionError):
            data = None
        data = data if isinstance(data, dict) else {}
        requested = model_name(model or settings.model, settings.api_key)
        returned = model_name(
            data.get("model", data.get("modelVersion", requested)), settings.api_key
        )
        counts = token_counts(settings.api_mode, data)
        writes = cache_write_counts(settings.api_mode, data)
        tier = data.get("service_tier")
        safe_tier = (
            tier
            if tier
            in (
                None,
                "default",
                "standard",
                "flex",
                "priority",
                "fast",
                "ultrafast",
                "auto",
                "scale",
            )
            else "unknown"
        )
        attribution = current_attribution(attempt=attempt, reason=reason)
        # An accidentally supplied credential must never become an opaque ID.
        if settings.api_key:
            for field in ("run_id", "document_id"):
                if settings.api_key in attribution[field]:
                    attribution[field] = ""
        with self.connect() as db:
            account, accounts = self._accounts(db, settings)
            tariff = self._tariff(db, account, accounts, requested)
            cost, source = estimate(settings, returned, counts, safe_tier, tariff, now, writes)
            # Rejected requests without usage do not consume inference tokens.
            if counts is None and status in (400, 401, 403, 404, 413, 422, 429):
                cost, source = 0, "rejected"
            db.execute(
                "INSERT INTO requests(account,at,model,status,input,cached,output,cost,price_source,cache_write,write_long,service_tier,uncertain,run_id,document_id,stage,attempt,reason) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    account,
                    now,
                    returned,
                    status,
                    *(counts or (None, None, None)),
                    cost,
                    source,
                    writes[0] if writes else None,
                    writes[2] if writes else None,
                    safe_tier,
                    int(source.endswith("_cache_unknown")),
                    attribution["run_id"],
                    attribution["document_id"],
                    attribution["stage"],
                    attribution["attempt"],
                    attribution["reason"],
                ),
            )

    def set_tariff(self, settings, values):
        parsed = tuple(str(amount(v)) for v in values) if values is not None else None
        if parsed is not None and len(parsed) != 3:
            raise ValueError("Expected three rates")
        account, model = scope(settings), model_name(settings.model, settings.api_key)
        with self.connect() as db:
            account, accounts = self._accounts(db, settings)
            if parsed is None:
                db.execute(f"DELETE FROM tariffs WHERE account IN ({self._placeholders(accounts)}) AND model=?", (*accounts, model))
            else:
                db.execute(
                    "INSERT OR REPLACE INTO tariffs VALUES(?,?,?,?,?)", (account, model, *parsed)
                )

    def set_balance(self, settings, value):
        parsed = int(amount(value) * 1_000_000_000) if value is not None else None
        account = scope(settings)
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            account, accounts = self._accounts(db, settings)
            if parsed is None:
                db.execute(f"DELETE FROM balances WHERE account IN ({self._placeholders(accounts)})", accounts)
            else:
                last_id = db.execute("SELECT COALESCE(MAX(id),0) FROM requests").fetchone()[0]
                db.execute(
                    "INSERT OR REPLACE INTO balances VALUES(?,?,?,?)",
                    (account, parsed, last_id, time.time()),
                )

    @staticmethod
    def _totals(db, accounts, condition, parameter):
        row = db.execute(
            "SELECT COUNT(*) requests, COALESCE(SUM(input),0) input, "
            "COALESCE(SUM(cached),0) cached, COALESCE(SUM(output),0) output, "
            "COALESCE(SUM(cost),0) cost, COALESCE(SUM(cost IS NULL),0) unknown, "
            "COALESCE(SUM(uncertain>0),0) uncertain, COALESCE(SUM(uncertain=2),0) unbounded, COALESCE(SUM(cache_write),0) cache_write "
            f"FROM requests WHERE account IN ({UsageLedger._placeholders(accounts)}) AND {condition}",
            (*accounts, parameter),
        ).fetchone()
        return dict(row)

    def summary(self, settings, now=None):
        local_now = now or datetime.now().astimezone()
        today = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
        # Calendar midnights in the OS timezone, including DST transitions.
        if now is None:
            start_today = datetime.combine(local_now.date(), datetime.min.time()).timestamp()
            start_month = datetime.combine(
                local_now.date() - timedelta(days=29), datetime.min.time()
            ).timestamp()
        else:
            start_today, start_month = today.timestamp(), (today - timedelta(days=29)).timestamp()
        with self.connect() as db:
            db.execute("BEGIN")
            account, accounts = self._accounts(db, settings)
            result = {
                "today": self._totals(db, accounts, "at>=?", start_today),
                "month": self._totals(db, accounts, "at>=?", start_month),
            }
            balance = db.execute(
                f"SELECT * FROM balances WHERE account IN ({self._placeholders(accounts)}) ORDER BY at DESC, (account=?) DESC, account ASC LIMIT 1",
                (*accounts, account),
            ).fetchone()
            result["balance"] = None
            if balance:
                since = self._totals(db, accounts, "id>?", balance["after_id"])
                result["balance"] = {
                    "remaining": None
                    if since["unknown"] or since["uncertain"]
                    else balance["amount"] - since["cost"],
                    "at": balance["at"],
                    "unknown": since["unknown"] + since["uncertain"],
                }
            tariff = self._tariff(db, account, accounts, model_name(settings.model, settings.api_key))
            result["tariff"] = list(tariff) if tariff else []
            result["models"] = [
                dict(row)
                for row in db.execute(
                    "SELECT model, COUNT(*) requests, COALESCE(SUM(input),0) input, "
                    "COALESCE(SUM(cached),0) cached, COALESCE(SUM(output),0) output, "
                    "COALESCE(SUM(cache_write),0) cache_write, COALESCE(SUM(cost),0) cost, "
                    "COALESCE(SUM(uncertain>0),0) uncertain, COALESCE(SUM(uncertain=2),0) unbounded, COALESCE(SUM(cost IS NULL),0) unknown "
                    f"FROM requests WHERE account IN ({self._placeholders(accounts)}) AND at>=? GROUP BY model ORDER BY SUM(cost) DESC",
                    (*accounts, start_month),
                )
            ]
            result["stages"] = self._stages(db, accounts, "at>=?", (start_month,))
        with _LOCK:
            result["incomplete"] = (str(self.path), account) in _FAILURES
        return result

    @classmethod
    def _stages(cls, db, accounts, condition, parameters):
        return [dict(row) for row in db.execute(
            "SELECT stage, COUNT(*) requests, COALESCE(SUM(input),0) input, "
            "COALESCE(SUM(cached),0) cached, COALESCE(SUM(output),0) output, "
            "COALESCE(SUM(cache_write),0) cache_write, COALESCE(SUM(cost),0) cost, "
            "COALESCE(SUM(uncertain>0),0) uncertain, COALESCE(SUM(uncertain=2),0) unbounded, "
            "COALESCE(SUM(cost IS NULL),0) unknown, "
            "COALESCE(SUM(reason='transport_retry'),0) transport_retries, "
            "COALESCE(SUM(reason='format_retry'),0) format_retries, "
            "COALESCE(SUM(reason='capability_retry'),0) capability_retries "
            f"FROM requests WHERE account IN ({cls._placeholders(accounts)}) AND {condition} "
            "GROUP BY stage ORDER BY SUM(cost) DESC,stage",
            (*accounts, *parameters),
        )]

    def operation_summary(self, settings, run_id, document_id=None):
        """Resolve a report's opaque IDs within the current account only.

        A failed/cancelled operation is still included; reports need not exist.
        Unknown costs remain explicit and historic unattributed rows are never
        guessed to belong to an operation.
        """
        if not opaque_id(run_id) or (document_id is not None and not opaque_id(document_id)):
            raise ValueError("Invalid operation identity")
        condition, parameters = "run_id=?", (run_id,)
        if document_id is not None:
            condition += " AND document_id=?"
            parameters += (document_id,)
        with self.connect() as db:
            db.execute("BEGIN")
            _, accounts = self._accounts(db, settings)
            stages = self._stages(db, accounts, condition, parameters)
        fields = ("requests", "input", "cached", "output", "cache_write", "cost", "uncertain",
                  "unbounded", "unknown", "transport_retries", "format_retries", "capability_retries")
        return {"stages": stages, "totals": {field: sum(row[field] for row in stages) for field in fields}}


def record_attempt(settings, raw=None, *, model="", status=0, attempt=1, reason=None):
    """Accounting must never abort a translation; failures remain visible in UI."""
    try:
        UsageLedger().record(settings, raw, model=model, status=status, attempt=attempt, reason=reason)
    except (OSError, sqlite3.Error, ValueError, TypeError, OverflowError, FormaError):
        try:
            failure = (str(data_directory() / "usage.sqlite3"), scope(settings))
            with _LOCK:
                # Bound session diagnostics; no credential or response contents.
                if len(_FAILURES) < 512:
                    _FAILURES.add(failure)
        except (OSError, ValueError, FormaError):
            pass
