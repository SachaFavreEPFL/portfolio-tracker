import math
import re
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, Literal, Protocol, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

MAX_COMMENT_LENGTH = 200
MAX_RATIONALE_LENGTH = 280
MAX_DIAGNOSIS_LENGTH = 240
MAX_BASE_CURRENCY_LENGTH = 10
MAX_POSITION_SHARES = 1_000_000_000.0
MAX_POSITION_AVG_COST = 1_000_000_000.0
MAX_PORTFOLIO_CASH = 1_000_000_000.0
PROFILE_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._\-]{0,63}$")
MAX_PORTFOLIO_POSITIONS = 200
MAX_CATALOG_ENTRIES = 500
SYMBOL_PATTERN = re.compile(r"^[A-Z0-9.\-^=]{1,16}$")
EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
MONTH_PATTERN = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")

Verdict = Literal["ACHAT", "CONSERVER", "VENDRE"]
QuoteType = Literal["EQUITY", "ETF"]
AccountType = Literal["CTO", "PEA", "CTO_PEA"]
AdviseActionType = Literal["RENFORCER", "ALLEGER", "VENDRE", "INITIER", "DIVERSIFIER"]
ApiUsageProvider = Literal["yfinance", "gemini"]
ApiUsageActorType = Literal["user", "job"]
ApiUsageStatus = Literal["success", "error"]
AlertKind = Literal["REBALANCE", "WATCH"]

VERDICT_DISPLAY_LABELS: dict[Verdict, str] = {
    "ACHAT": "Achat",
    "CONSERVER": "Conserver",
    "VENDRE": "Vendre",
}


def format_verdict(verdict: Verdict) -> str:
    """Formate un verdict canonique pour l'affichage dans un tableur."""
    return VERDICT_DISPLAY_LABELS[verdict]


def expected_verdict_for_score(score: int) -> Verdict:
    """Retourne le verdict canonique attendu pour un score compris entre 0 et 100."""
    if score <= 39:
        return "VENDRE"
    if score <= 69:
        return "CONSERVER"
    return "ACHAT"


class EtfHolding(BaseModel):
    """Ligne principale détenue par un ETF (issue de yfinance funds_data)."""

    model_config = ConfigDict(frozen=True, allow_inf_nan=False)

    symbol: str | None = None
    name: str
    weight_pct: float = Field(ge=0.0, le=100.0)

    @field_validator("name", mode="before")
    @classmethod
    def _require_holding_name(cls, value: Any) -> str:
        if not isinstance(value, str) or not value.strip():
            raise ValueError("Le nom d'une ligne ETF ne peut pas être vide.")
        return value.strip()

    @field_validator("symbol", mode="before")
    @classmethod
    def _clean_holding_symbol(cls, value: Any) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str):
            return None
        cleaned = value.strip().upper()
        return cleaned or None

    @field_validator("weight_pct", mode="before")
    @classmethod
    def _reject_bool_weight(cls, value: Any) -> Any:
        return _reject_bool_number(value, field_name="Le poids de la ligne ETF")


class EtfDetails(BaseModel):
    """Données structurées optionnelles d'un ETF (secteurs, top holdings, TER, encours)."""

    model_config = ConfigDict(frozen=True, allow_inf_nan=False)

    sector_weights: dict[str, float] = Field(default_factory=dict)
    top_holdings: list[EtfHolding] = Field(default_factory=list)
    expense_ratio_pct: float | None = Field(default=None, ge=0.0, le=10.0)
    total_assets: float | None = Field(default=None, ge=0.0)

    @field_validator("expense_ratio_pct", "total_assets", mode="before")
    @classmethod
    def _reject_bool_etf_metrics(cls, value: Any) -> Any:
        return _reject_bool_number(value, field_name="La métrique ETF")

    @field_validator("sector_weights", mode="before")
    @classmethod
    def _validate_sector_weights(cls, value: Any) -> dict[str, float]:
        if value is None:
            return {}
        if not isinstance(value, dict):
            raise ValueError("sector_weights doit être un dictionnaire.")
        cleaned: dict[str, float] = {}
        for key, raw_weight in value.items():
            if not isinstance(key, str) or not key.strip():
                continue
            if isinstance(raw_weight, bool) or not isinstance(raw_weight, (int, float)):
                continue
            weight = float(raw_weight)
            if math.isfinite(weight) and 0.0 <= weight <= 100.0:
                cleaned[key.strip()] = weight
        return cleaned


class StockData(BaseModel):
    """Contrat de données financières pour une action."""

    model_config = ConfigDict(frozen=True, allow_inf_nan=False)

    symbol: str
    name: str
    currency: str | None = None
    price: float | None = None
    fifty_two_week_low: float | None = None
    fifty_two_week_high: float | None = None
    market_cap: float | None = None
    trailing_pe: float | None = None
    forward_pe: float | None = None
    debt_to_equity: float | None = None
    profit_margins: float | None = None
    revenue_growth: float | None = None
    recommendation_key: str | None = None
    sector: str | None = None
    country: str | None = None
    free_cash_flow: float | None = None
    operating_cash_flow: float | None = None
    return_on_equity: float | None = None
    earnings_growth: float | None = None
    earnings_date: datetime | None = None
    quote_type: QuoteType | None = None
    etf_details: EtfDetails | None = None

    @field_validator("symbol", "name", mode="before")
    @classmethod
    def _require_non_empty_text(cls, value: Any) -> str:
        if not isinstance(value, str):
            raise ValueError("Une chaîne de caractères non vide est attendue.")
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Ce champ ne peut pas être vide.")
        return cleaned


class EvaluationBreakdown(BaseModel):
    """Décomposition explicite du score en 4 piliers de 0 à 25."""

    model_config = ConfigDict(frozen=True)

    fundamentals: int = Field(ge=0, le=25)
    valuation: int = Field(ge=0, le=25)
    catalysts_news: int = Field(ge=0, le=25)
    risks_news: int = Field(ge=0, le=25)

    @field_validator("fundamentals", "valuation", "catalysts_news", "risks_news", mode="before")
    @classmethod
    def _reject_bool_subscore(cls, value: Any) -> Any:
        # En Python, bool est une sous-classe de int : True/False ne doivent pas passer comme 1/0.
        if isinstance(value, bool):
            raise ValueError(
                "Chaque sous-score doit être un entier compris entre 0 et 25, pas un booléen."
            )
        return value


class StockEvaluation(BaseModel):
    """Contrat de résultat d'évaluation qualitative et quantitative d'une action."""

    model_config = ConfigDict(frozen=True)

    symbol: str
    verdict: Verdict
    score: int = Field(ge=0, le=100)
    breakdown: EvaluationBreakdown | None = None
    comment: str
    summary: str
    strengths: list[str]
    risks: list[str]
    model: str
    sources: list[str] = Field(default_factory=list)

    @field_validator("symbol", "summary", "model", mode="before")
    @classmethod
    def _require_non_empty_text(cls, value: Any) -> str:
        if not isinstance(value, str):
            raise ValueError("Une chaîne de caractères non vide est attendue.")
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Ce champ ne peut pas être vide.")
        return cleaned

    @field_validator("score", mode="before")
    @classmethod
    def _reject_bool_score(cls, value: Any) -> Any:
        # En Python, bool est une sous-classe de int : True/False ne doivent pas passer comme 1/0.
        if isinstance(value, bool):
            raise ValueError("Le score doit être un entier compris entre 0 et 100, pas un booléen.")
        return value

    @field_validator("comment", mode="before")
    @classmethod
    def _normalize_comment(cls, value: Any) -> str:
        return _normalize_bounded_text(
            value,
            max_length=MAX_COMMENT_LENGTH,
            field_name="Le commentaire",
        )

    @model_validator(mode="after")
    def _validate_score_verdict_coherence(self) -> Self:
        expected = expected_verdict_for_score(self.score)
        if self.verdict != expected:
            raise ValueError(
                f"Verdict '{self.verdict}' incohérent avec le score {self.score} "
                f"(attendu : '{expected}' pour 0-39=VENDRE, 40-69=CONSERVER, 70-100=ACHAT)."
            )
        return self

    @model_validator(mode="after")
    def _validate_breakdown_coherence(self) -> Self:
        if self.breakdown is None:
            return self
        computed = (
            self.breakdown.fundamentals
            + self.breakdown.valuation
            + self.breakdown.catalysts_news
            + self.breakdown.risks_news
        )
        if self.score != computed:
            raise ValueError(
                f"Score {self.score} incohérent avec la somme du breakdown ({computed})."
            )
        return self

    @property
    def decision_label(self) -> str:
        return format_verdict(self.verdict)


def _normalize_bounded_text(value: Any, *, max_length: int, field_name: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field_name} doit être une chaîne de caractères.")
    normalized = " ".join(value.split())
    if not normalized:
        raise ValueError(f"{field_name} ne peut pas être vide.")
    if len(normalized) <= max_length:
        return normalized
    limit = max_length - 1
    truncated = normalized[:limit]
    # Évite de couper un mot au milieu lorsqu'un espace est disponible avant la limite.
    if normalized[limit] != " " and " " in truncated:
        candidate = truncated.rsplit(" ", 1)[0].rstrip(" ,;:-")
        if candidate:
            return f"{candidate}…"
    return f"{truncated.rstrip()}…"


def _require_non_empty_str(value: Any, *, field_name: str = "Ce champ") -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field_name} doit être une chaîne de caractères non vide.")
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{field_name} ne peut pas être vide.")
    return cleaned


def normalize_symbol(value: Any, *, field_name: str = "symbol") -> str:
    """Normalise (strip + majuscules) et valide le format strict d'un symbole boursier."""
    cleaned = _require_non_empty_str(value, field_name=field_name).upper()
    # Rejette aussi les noms cachés ou segments relatifs (".", "..", ".FOO", "A..B") pour la sécurité du stockage.
    if SYMBOL_PATTERN.fullmatch(cleaned) is None or cleaned.startswith(".") or ".." in cleaned:
        raise ValueError(
            f"{field_name} invalide : '{cleaned}' "
            "(1 à 16 caractères autorisés : A-Z, 0-9, '.', '-', '^', '=', "
            "sans '.' en début ni '..')."
        )
    return cleaned


def _reject_bool_number(value: Any, *, field_name: str = "Ce champ") -> Any:
    # En Python, bool est une sous-classe de int : True/False ne doivent pas être acceptés comme nombres.
    if isinstance(value, bool):
        raise ValueError(f"{field_name} doit être un nombre, pas un booléen.")
    return value


class PortfolioPosition(BaseModel):
    """Position dans un portefeuille (quantité positive ou nulle ; 0 = action suivie sans possession)."""

    model_config = ConfigDict(frozen=True, allow_inf_nan=False)

    symbol: str
    shares: float = Field(ge=0, le=MAX_POSITION_SHARES)
    avg_cost: float | None = Field(default=None, gt=0, le=MAX_POSITION_AVG_COST)

    @field_validator("symbol", mode="before")
    @classmethod
    def _normalize_symbol(cls, value: Any) -> str:
        return normalize_symbol(value, field_name="symbol")


    @field_validator("shares", "avg_cost", mode="before")
    @classmethod
    def _reject_bool_values(cls, value: Any) -> Any:
        return _reject_bool_number(value, field_name="La valeur numérique")


class PortfolioSnapshot(BaseModel):
    """Photographie à un instant T des positions et liquidités d'un portefeuille."""

    model_config = ConfigDict(frozen=True, allow_inf_nan=False)

    updated_at: datetime
    positions: list[PortfolioPosition] = Field(
        default_factory=list,
        max_length=MAX_PORTFOLIO_POSITIONS,
    )
    cash: float = Field(default=0.0, ge=0, le=MAX_PORTFOLIO_CASH)

    @field_validator("cash", mode="before")
    @classmethod
    def _reject_bool_cash(cls, value: Any) -> Any:
        return _reject_bool_number(value, field_name="cash")

    @model_validator(mode="after")
    def _validate_unique_symbols(self) -> Self:
        seen: set[str] = set()
        for position in self.positions:
            if position.symbol in seen:
                raise ValueError(f"Symbole en doublon dans le snapshot : '{position.symbol}'.")
            seen.add(position.symbol)
        return self


class AllocationLine(BaseModel):
    """Ligne valorisée d'une position dans un portefeuille."""

    model_config = ConfigDict(frozen=True, allow_inf_nan=False)

    symbol: str
    shares: float
    price: float
    market_value: float
    weight_pct: float
    exceeds_max_weight: bool = False


class PortfolioValuation(BaseModel):
    """Valorisation déterministe complète d'un portefeuille."""

    model_config = ConfigDict(frozen=True, allow_inf_nan=False)

    profile_id: str
    total_equity_value: float
    cash: float
    total_value: float
    currency: str | None = None
    lines: list[AllocationLine] = Field(default_factory=list)


class PortfolioHealthSummary(BaseModel):
    """Synthèse pondérée de la santé globale du portefeuille."""

    model_config = ConfigDict(frozen=True, allow_inf_nan=False)

    score: int = Field(ge=0, le=100)
    weekly_delta: int | None = None
    evaluated_weight_pct: float = Field(ge=0.0, le=100.0)
    buy_count: int = Field(ge=0)
    hold_count: int = Field(ge=0)
    sell_count: int = Field(ge=0)


class UpcomingEarning(BaseModel):
    """Échéance de publication de résultats à venir pour un titre du profil."""

    model_config = ConfigDict(frozen=True)

    symbol: str
    name: str
    is_held: bool
    earnings_date: str
    days_until: int = Field(ge=0, le=30)


class AlertSettings(BaseModel):
    """Paramètres d'alertes passives d'un profil."""

    model_config = ConfigDict(frozen=True, allow_inf_nan=False, extra="ignore")

    enabled: bool = True
    notify_rebalance: bool = True
    notify_watch: bool = True
    weekly_digest_enabled: bool = True
    score_drop_threshold: int = Field(default=10, ge=1, le=100)

    @model_validator(mode="before")
    @classmethod
    def _migrate_legacy_fields(cls, data: Any) -> Any:
        # Assure la rétrocompatibilité des anciens profils (champs supprimés ou renommés).
        if not isinstance(data, Mapping):
            return data
        migrated = dict(data)
        if "score_drop_threshold" not in migrated and migrated.get("score_delta_threshold") is not None:
            migrated["score_drop_threshold"] = migrated["score_delta_threshold"]
        if "notify_rebalance" not in migrated and migrated.get("notify_overweight") is not None:
            migrated["notify_rebalance"] = migrated["notify_overweight"]
        return migrated

    @field_validator(
        "score_drop_threshold",
        mode="before",
    )
    @classmethod
    def _reject_bool_numbers(cls, value: Any) -> Any:
        return _reject_bool_number(value, field_name="Le paramètre numérique d'alerte")


class StockAlert(BaseModel):
    """Alerte passive générée pour un titre d'un profil."""

    model_config = ConfigDict(frozen=True, allow_inf_nan=False)

    symbol: str
    kind: AlertKind
    title: str
    detail: str

    @field_validator("symbol", mode="before")
    @classmethod
    def _normalize_symbol(cls, value: Any) -> str:
        return normalize_symbol(value, field_name="symbol")

    @field_validator("title", "detail", mode="before")
    @classmethod
    def _validate_non_empty_texts(cls, value: Any) -> str:
        return _require_non_empty_str(value)


class PendingAlert(BaseModel):
    """Alerte persistée dans la boîte de réception d'un profil."""

    model_config = ConfigDict(frozen=True, allow_inf_nan=False, extra="ignore")

    id: str
    symbol: str
    kind: AlertKind
    title: str
    detail: str
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    read: bool = False

    @field_validator("id", "title", "detail", mode="before")
    @classmethod
    def _validate_non_empty_texts(cls, value: Any) -> str:
        return _require_non_empty_str(value)

    @field_validator("symbol", mode="before")
    @classmethod
    def _normalize_symbol(cls, value: Any) -> str:
        return normalize_symbol(value, field_name="symbol")

    @field_validator("created_at", mode="after")
    @classmethod
    def _normalize_created_at(cls, value: datetime) -> datetime:
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)


class AlertHistoryEntry(BaseModel):
    """Entrée d'historique global de déclenchement d'une alerte (non triée par profil)."""

    model_config = ConfigDict(frozen=True, allow_inf_nan=False, extra="ignore")

    id: str
    symbol: str
    kind: AlertKind
    title: str
    detail: str
    triggered_at: datetime = Field(default_factory=lambda: datetime.now(UTC))

    @field_validator("id", "title", "detail", mode="before")
    @classmethod
    def _validate_non_empty_texts(cls, value: Any) -> str:
        return _require_non_empty_str(value)

    @field_validator("symbol", mode="before")
    @classmethod
    def _normalize_symbol(cls, value: Any) -> str:
        return normalize_symbol(value, field_name="symbol")

    @field_validator("triggered_at", mode="after")
    @classmethod
    def _normalize_triggered_at(cls, value: datetime) -> datetime:
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)


class AlertStateStore(Protocol):
    """Contrat d'enregistrement de l'historique global de déclenchement des alertes."""

    def record_alerts(
        self,
        alerts: Sequence[StockAlert],
        *,
        now: datetime | None = None,
    ) -> list[AlertHistoryEntry]: ...

    def list_history(self, *, limit: int = 100) -> list[AlertHistoryEntry]: ...


class PushSubscriptionKeys(BaseModel):
    """Clés cryptographiques d'un abonnement Web Push navigateur."""

    model_config = ConfigDict(frozen=True)

    p256dh: str
    auth: str

    @field_validator("p256dh", "auth", mode="before")
    @classmethod
    def _validate_non_empty_key(cls, value: Any) -> str:
        return _require_non_empty_str(value)


class PushSubscriptionRecord(BaseModel):
    """Abonnement Web Push persisté pour un appareil d'un profil."""

    model_config = ConfigDict(frozen=True, extra="ignore")

    id: str
    endpoint: str
    keys: PushSubscriptionKeys
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))

    @field_validator("id", "endpoint", mode="before")
    @classmethod
    def _validate_non_empty_fields(cls, value: Any) -> str:
        return _require_non_empty_str(value)

    @field_validator("created_at", "updated_at", mode="after")
    @classmethod
    def _normalize_timestamps(cls, value: datetime) -> datetime:
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)


class PushSubscriptionStore(Protocol):
    """Contrat de stockage des abonnements Web Push par profil."""

    def list_for_profile(self, profile_id: str) -> list[PushSubscriptionRecord]: ...

    def upsert(
        self,
        profile_id: str,
        record: PushSubscriptionRecord,
    ) -> PushSubscriptionRecord: ...

    def delete(self, profile_id: str, subscription_id: str) -> bool: ...

    def delete_by_endpoint(self, profile_id: str, endpoint: str) -> bool: ...


class PortfolioProfile(BaseModel):
    """Profil utilisateur complet incluant stratégie et snapshot."""

    model_config = ConfigDict(frozen=True, allow_inf_nan=False)

    id: str
    name: str
    email: str
    strategy: str
    max_position_pct: float = Field(default=25.0, gt=0, le=100)
    base_currency: str | None = None
    account_type: AccountType = "CTO_PEA"
    include_etfs: bool = True
    monthly_ai_quota_limit: int | None = Field(default=None, ge=0)
    monthly_advisory_quota_limit: int | None = Field(default=None, ge=0)
    alerts: AlertSettings = Field(default_factory=AlertSettings)
    snapshot: PortfolioSnapshot = Field(
        default_factory=lambda: PortfolioSnapshot(updated_at=datetime.now(UTC))
    )

    @model_validator(mode="before")
    @classmethod
    def _migrate_legacy_watchlist(cls, data: Any) -> Any:
        # Assure la rétrocompatibilité des anciens preferences.json contenant une clé "watchlist".
        if not isinstance(data, dict) or "watchlist" not in data:
            return data

        migrated = dict(data)
        raw_watchlist = migrated.pop("watchlist")
        if raw_watchlist is None:
            return migrated
        if not isinstance(raw_watchlist, list):
            raise ValueError("watchlist doit être une liste de symboles.")

        watchlist_symbols: list[str] = []
        seen_watchlist: set[str] = set()
        for item in raw_watchlist:
            symbol = _require_non_empty_str(item, field_name="Symbole de watchlist").upper()
            if symbol not in seen_watchlist:
                seen_watchlist.add(symbol)
                watchlist_symbols.append(symbol)

        if not watchlist_symbols:
            return migrated

        snapshot = migrated.get("snapshot")
        if snapshot is None:
            migrated["snapshot"] = PortfolioSnapshot(
                updated_at=datetime.now(UTC),
                positions=[
                    PortfolioPosition(symbol=sym, shares=0.0) for sym in watchlist_symbols
                ],
            )
            return migrated

        if isinstance(snapshot, PortfolioSnapshot):
            existing_symbols = {pos.symbol for pos in snapshot.positions}
            positions = list(snapshot.positions)
            for sym in watchlist_symbols:
                if sym not in existing_symbols:
                    existing_symbols.add(sym)
                    positions.append(PortfolioPosition(symbol=sym, shares=0.0))
            migrated["snapshot"] = snapshot.model_copy(update={"positions": positions})
            return migrated

        if isinstance(snapshot, dict):
            snapshot_dict = dict(snapshot)
            raw_positions = snapshot_dict.get("positions")
            if raw_positions is None:
                positions_list: list[Any] = []
            elif isinstance(raw_positions, list):
                positions_list = list(raw_positions)
            else:
                return migrated

            existing_symbols = set()
            for pos in positions_list:
                if isinstance(pos, PortfolioPosition):
                    existing_symbols.add(pos.symbol)
                elif isinstance(pos, dict) and isinstance(pos.get("symbol"), str):
                    cleaned = pos["symbol"].strip().upper()
                    if cleaned:
                        existing_symbols.add(cleaned)

            for sym in watchlist_symbols:
                if sym not in existing_symbols:
                    existing_symbols.add(sym)
                    positions_list.append({"symbol": sym, "shares": 0.0})

            snapshot_dict["positions"] = positions_list
            migrated["snapshot"] = snapshot_dict

        return migrated

    @field_validator("id", "name", "strategy", mode="before")
    @classmethod
    def _validate_non_empty_texts(cls, value: Any) -> str:
        return _require_non_empty_str(value)

    @field_validator("id", mode="after")
    @classmethod
    def _validate_profile_id_safety(cls, value: str) -> str:
        if ".." in value or PROFILE_ID_PATTERN.fullmatch(value) is None:
            raise ValueError(
                f"Identifiant de profil invalide (format attendu : alphanumérique, '.', '_' ou '-', max 64 caractères) : {value!r}."
            )
        return value

    @field_validator("email", mode="before")
    @classmethod
    def _normalize_email(cls, value: Any) -> str:
        if not isinstance(value, str):
            raise ValueError("email doit être une chaîne de caractères non vide.")
        cleaned = value.strip().lower()
        if not cleaned or EMAIL_PATTERN.fullmatch(cleaned) is None:
            raise ValueError(f"Adresse e-mail invalide : '{cleaned}'.")
        return cleaned

    @field_validator("base_currency", mode="before")
    @classmethod
    def _normalize_base_currency(cls, value: Any) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str):
            raise ValueError("base_currency doit être une chaîne de caractères ou None.")
        cleaned = value.strip().upper()
        if not cleaned:
            return None
        if len(cleaned) > MAX_BASE_CURRENCY_LENGTH:
            raise ValueError(
                f"base_currency invalide : '{cleaned}' (longueur maximale : {MAX_BASE_CURRENCY_LENGTH})."
            )
        return cleaned

    @field_validator("max_position_pct", mode="before")
    @classmethod
    def _reject_bool_max_pct(cls, value: Any) -> Any:
        return _reject_bool_number(value, field_name="max_position_pct")

    @field_validator("monthly_ai_quota_limit", "monthly_advisory_quota_limit", mode="before")
    @classmethod
    def _reject_bool_monthly_ai_quota_limit(cls, value: Any) -> Any:
        if value is None:
            return None
        return _reject_bool_number(value, field_name="monthly_ai_quota_limit")

    @field_validator("alerts", mode="before")
    @classmethod
    def _default_alerts_when_none(cls, value: Any) -> Any:
        if value is None:
            return AlertSettings()
        return value


class PreferencesConfig(BaseModel):
    """Configuration globale multi-profils stockée dans preferences.json."""

    model_config = ConfigDict(frozen=True)

    profiles: list[PortfolioProfile] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_unique_profiles(self) -> Self:
        seen_ids: set[str] = set()
        seen_emails: set[str] = set()
        for profile in self.profiles:
            if profile.id in seen_ids:
                raise ValueError(f"Identifiant de profil en doublon : '{profile.id}'.")
            seen_ids.add(profile.id)
            if profile.email in seen_emails:
                raise ValueError(f"email en doublon : '{profile.email}'.")
            seen_emails.add(profile.email)
        return self


class EvaluationBaseline(BaseModel):
    """Instantané des métriques marché au moment de la dernière évaluation IA."""

    model_config = ConfigDict(frozen=True, allow_inf_nan=False)

    price: float | None = None
    forward_pe: float | None = None
    revenue_growth: float | None = None
    earnings_growth: float | None = None
    earnings_date: datetime | None = None

    @classmethod
    def from_stock(cls, stock: StockData) -> Self:
        """Construit un snapshot figé depuis les données marché évaluées."""
        return cls(
            price=stock.price,
            forward_pe=stock.forward_pe,
            revenue_growth=stock.revenue_growth,
            earnings_growth=stock.earnings_growth,
            earnings_date=stock.earnings_date,
        )


class CatalogEntry(BaseModel):
    """Entrée précalculée du catalogue global pour un symbole validé."""

    model_config = ConfigDict(frozen=True, allow_inf_nan=False)

    symbol: str
    stock: StockData
    evaluation: StockEvaluation | None = None
    evaluation_baseline: EvaluationBaseline | None = None
    updated_at: datetime
    market_updated_at: datetime | None = None
    evaluation_updated_at: datetime | None = None

    @field_validator("symbol", mode="before")
    @classmethod
    def _normalize_symbol(cls, value: Any) -> str:
        return normalize_symbol(value, field_name="symbol")


def merge_catalog_market_data(
    existing: CatalogEntry | None,
    stock: StockData,
    *,
    updated_at: datetime,
) -> CatalogEntry:
    """Construit une entrée catalogue avec les données marché à jour en préservant l'évaluation existante."""
    normalized = normalize_symbol(stock.symbol, field_name="symbol")
    normalized_stock = (
        stock if stock.symbol == normalized else stock.model_copy(update={"symbol": normalized})
    )
    existing_eval = existing.evaluation if existing is not None else None
    existing_baseline = (
        existing.evaluation_baseline
        if (existing is not None and existing_eval is not None)
        else None
    )
    eval_updated_at: datetime | None = (
        (existing.evaluation_updated_at or existing.updated_at)
        if (existing is not None and existing_eval is not None)
        else None
    )
    return CatalogEntry(
        symbol=normalized,
        stock=normalized_stock,
        evaluation=existing_eval,
        evaluation_baseline=existing_baseline,
        updated_at=updated_at,
        market_updated_at=updated_at,
        evaluation_updated_at=eval_updated_at,
    )


class MarketDataProvider(Protocol):
    """Contrat d'interface pour tout fournisseur de données boursières."""

    def get(self, symbol: str, *, force_refresh: bool = False) -> StockData: ...


class StockEvaluator(Protocol):
    """Contrat d'interface pour tout évaluateur d'action."""

    def evaluate(self, stock: StockData) -> StockEvaluation: ...


class PortfolioStore(Protocol):
    """Contrat d'interface pour la lecture et la persistance de preferences.json."""

    def load_preferences(self) -> tuple[PreferencesConfig, str | int | None]: ...

    def save_preferences(
        self,
        config: PreferencesConfig,
        *,
        version_token: str | int | None = None,
    ) -> None: ...


class StockCatalogStore(Protocol):
    """Contrat de lecture/écriture/purge du catalogue global d'actions."""

    def get_entry(self, symbol: str) -> CatalogEntry | None: ...

    def save_entry(self, entry: CatalogEntry) -> None: ...

    def delete_entry(self, symbol: str) -> None: ...

    def list_symbols(self) -> set[str]: ...


class SuggestPositionContext(BaseModel):
    """Contexte non confidentiel transmis pour chaque titre détenu ou en watchlist."""

    model_config = ConfigDict(frozen=True, allow_inf_nan=False)

    symbol: str
    weight_pct: float | None = None
    sector: str | None = None
    country: str | None = None
    currency: str | None = None
    score: int | None = None
    verdict: str | None = None
    summary: str | None = None
    quote_type: QuoteType | None = None
    etf_details: EtfDetails | None = None

    @field_validator("symbol", mode="before")
    @classmethod
    def _normalize_symbol(cls, value: Any) -> str:
        return normalize_symbol(value, field_name="symbol")


    @field_validator("weight_pct", "score", mode="before")
    @classmethod
    def _reject_bool_values(cls, value: Any) -> Any:
        return _reject_bool_number(value, field_name="La valeur numérique")


class DiversificationIdea(BaseModel):
    """Proposition d'action pour diversifier le portefeuille."""

    model_config = ConfigDict(frozen=True)

    symbol: str
    name: str
    sector: str
    rationale: str

    @field_validator("symbol", mode="before")
    @classmethod
    def _normalize_symbol(cls, value: Any) -> str:
        return normalize_symbol(value, field_name="symbol")


    @field_validator("name", "sector", mode="before")
    @classmethod
    def _validate_non_empty_texts(cls, value: Any) -> str:
        return _require_non_empty_str(value)

    @field_validator("rationale", mode="before")
    @classmethod
    def _normalize_rationale(cls, value: Any) -> str:
        return _normalize_bounded_text(
            value,
            max_length=MAX_RATIONALE_LENGTH,
            field_name="La justification",
        )


class DiversificationSuggestions(BaseModel):
    """Lot de exactement 3 propositions distinctes de diversification."""

    model_config = ConfigDict(frozen=True)

    ideas: list[DiversificationIdea]
    model: str
    sources: list[str] = Field(default_factory=list)

    @field_validator("model", mode="before")
    @classmethod
    def _validate_model(cls, value: Any) -> str:
        return _require_non_empty_str(value, field_name="model")

    @model_validator(mode="after")
    def _validate_ideas(self) -> Self:
        if len(self.ideas) != 3:
            raise ValueError(
                "Exactement 3 propositions de diversification sont attendues "
                f"(reçu : {len(self.ideas)})."
            )
        seen: set[str] = set()
        for idea in self.ideas:
            if idea.symbol in seen:
                raise ValueError(
                    f"Symbole en doublon dans les propositions de diversification : '{idea.symbol}'."
                )
            seen.add(idea.symbol)
        return self


class StockSuggester(Protocol):
    """Contrat d'interface pour tout fournisseur de suggestions de diversification."""

    def suggest_diversification(
        self,
        *,
        held_positions: Sequence[SuggestPositionContext],
        watchlist_positions: Sequence[SuggestPositionContext],
        strategy: str,
        max_position_pct: float,
        include_etfs: bool = True,
    ) -> DiversificationSuggestions: ...


ADVISE_BUY_ACTIONS: tuple[AdviseActionType, ...] = ("RENFORCER", "INITIER", "DIVERSIFIER")


class PortfolioAdviceItem(BaseModel):
    """Recommandation unitaire d'amélioration de portefeuille."""

    model_config = ConfigDict(frozen=True, allow_inf_nan=False)

    action: AdviseActionType
    symbol: str
    name: str
    sector: str
    allocation_pct: float | None = Field(default=None, ge=0.0, le=100.0)
    target_weight_pct: float | None = Field(default=None, ge=0.0, le=100.0)
    rationale: str

    @field_validator("symbol", mode="before")
    @classmethod
    def _normalize_symbol(cls, value: Any) -> str:
        return normalize_symbol(value, field_name="symbol")


    @field_validator("name", "sector", mode="before")
    @classmethod
    def _validate_non_empty_texts(cls, value: Any) -> str:
        return _require_non_empty_str(value)

    @field_validator("allocation_pct", mode="before")
    @classmethod
    def _reject_bool_allocation(cls, value: Any) -> Any:
        return _reject_bool_number(value, field_name="allocation_pct")

    @field_validator("target_weight_pct", mode="before")
    @classmethod
    def _reject_bool_target_weight(cls, value: Any) -> Any:
        return _reject_bool_number(value, field_name="target_weight_pct")

    @field_validator("rationale", mode="before")
    @classmethod
    def _normalize_rationale(cls, value: Any) -> str:
        return _normalize_bounded_text(
            value,
            max_length=MAX_RATIONALE_LENGTH,
            field_name="La justification",
        )


class PortfolioAdvice(BaseModel):
    """Conseil global d'amélioration du portefeuille."""

    model_config = ConfigDict(frozen=True, allow_inf_nan=False)

    diagnosis: str
    recommendations: list[PortfolioAdviceItem]
    budget_amount: float | None = Field(default=None, gt=0)
    model: str
    sources: list[str] = Field(default_factory=list)

    @field_validator("diagnosis", mode="before")
    @classmethod
    def _normalize_diagnosis(cls, value: Any) -> str:
        return _normalize_bounded_text(
            value,
            max_length=MAX_DIAGNOSIS_LENGTH,
            field_name="Le diagnostic",
        )

    @field_validator("budget_amount", mode="before")
    @classmethod
    def _reject_bool_budget(cls, value: Any) -> Any:
        return _reject_bool_number(value, field_name="budget_amount")

    @field_validator("model", mode="before")
    @classmethod
    def _validate_model(cls, value: Any) -> str:
        return _require_non_empty_str(value, field_name="model")

    @model_validator(mode="after")
    def _validate_recommendations(self) -> Self:
        count = len(self.recommendations)
        if not (3 <= count <= 5):
            raise ValueError(
                "Entre 3 et 5 recommandations sont attendues "
                f"(reçu : {count})."
            )

        seen: set[str] = set()
        for item in self.recommendations:
            if item.symbol in seen:
                raise ValueError(
                    f"Symbole en doublon dans les recommandations : '{item.symbol}'."
                )
            seen.add(item.symbol)

        if self.budget_amount is not None:
            buy_allocations: list[float] = []
            for item in self.recommendations:
                if item.action in ADVISE_BUY_ACTIONS:
                    if item.allocation_pct is None or item.allocation_pct <= 0:
                        raise ValueError(
                            f"La ligne d'achat '{item.symbol}' ({item.action}) doit avoir "
                            "un allocation_pct strictement positif."
                        )
                    buy_allocations.append(item.allocation_pct)
                elif item.allocation_pct is not None and item.allocation_pct != 0.0:
                    raise ValueError(
                        f"La ligne '{item.symbol}' ({item.action}) ne doit pas recevoir "
                        "d'allocation budgétaire."
                    )

            if not buy_allocations:
                raise ValueError(
                    "Au moins une recommandation d'achat est requise lorsqu'un budget est fourni."
                )
            total = sum(buy_allocations)
            if abs(total - 100.0) > 0.01:
                raise ValueError(
                    f"La somme des allocation_pct d'achat doit être égale à 100.0 (reçu : {total:.2f})."
                )

        return self


class StockAdvisor(Protocol):
    """Contrat d'interface pour tout conseiller d'amélioration de portefeuille."""

    def advise_portfolio(
        self,
        *,
        held_positions: Sequence[SuggestPositionContext],
        watchlist_positions: Sequence[SuggestPositionContext],
        strategy: str,
        max_position_pct: float,
        budget_amount: float | None = None,
        include_etfs: bool = True,
        account_type: AccountType = "CTO_PEA",
    ) -> PortfolioAdvice: ...


def _ensure_utc_datetime(value: Any, *, field_name: str) -> datetime:
    if not isinstance(value, datetime):
        raise ValueError(f"{field_name} doit être un datetime valide.")
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


class ApiUsageLog(BaseModel):
    """Journal immuable d'un appel externe réel vers yfinance ou Gemini."""

    model_config = ConfigDict(frozen=True)

    timestamp: datetime
    provider: ApiUsageProvider
    operation: str
    actor_type: ApiUsageActorType
    actor_id: str
    symbols: list[str] = Field(default_factory=list)
    status: ApiUsageStatus
    error_type: str | None = None
    error_message: str | None = None
    duration_ms: int = Field(ge=0)
    expire_at: datetime

    @field_validator("timestamp", "expire_at", mode="after")
    @classmethod
    def _normalize_timestamps(cls, value: datetime, info: Any) -> datetime:
        return _ensure_utc_datetime(value, field_name=str(info.field_name or "timestamp"))

    @field_validator("operation", mode="before")
    @classmethod
    def _validate_operation(cls, value: Any) -> str:
        return _normalize_bounded_text(value, max_length=64, field_name="operation")

    @field_validator("actor_id", mode="before")
    @classmethod
    def _validate_actor_id(cls, value: Any) -> str:
        return _normalize_bounded_text(value, max_length=128, field_name="actor_id")

    @field_validator("symbols", mode="before")
    @classmethod
    def _validate_symbols(cls, value: Any) -> list[str]:
        if value is None:
            return []
        if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
            raise ValueError("symbols doit être une liste de symboles.")
        return [normalize_symbol(item, field_name="symbols") for item in value]

    @field_validator("error_type", "error_message", mode="before")
    @classmethod
    def _normalize_optional_error_text(cls, value: Any) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str):
            raise ValueError("Ce champ d'erreur doit être une chaîne de caractères.")
        stripped = value.strip()
        return stripped if stripped else None

    @field_validator("duration_ms", mode="before")
    @classmethod
    def _validate_duration_ms(cls, value: Any) -> Any:
        return _reject_bool_number(value, field_name="duration_ms")


class ApiUsageStore(Protocol):
    """Contrat d'interface pour la journalisation des appels API externes."""

    def record_call(self, log: ApiUsageLog) -> None: ...


def _validate_month_str(value: Any, *, field_name: str = "month") -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field_name} doit être une chaîne au format YYYY-MM.")
    cleaned = value.strip()
    if MONTH_PATTERN.fullmatch(cleaned) is None:
        raise ValueError(f"{field_name} invalide : '{cleaned}' (format attendu : YYYY-MM).")
    return cleaned


def _normalize_unique_sorted_symbols(value: Any, *, field_name: str = "symbols") -> list[str]:
    if value is None:
        return []
    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
        raise ValueError(f"{field_name} doit être une liste de symboles.")
    unique: set[str] = {normalize_symbol(item, field_name=field_name) for item in value}
    return sorted(unique)


class MonthlyAiQuotaUsage(BaseModel):
    """Consommation mensuelle de symboles analysés par IA pour un profil."""

    model_config = ConfigDict(frozen=True)

    month: str
    symbols: list[str] = Field(default_factory=list)
    updated_at: datetime

    @field_validator("month", mode="before")
    @classmethod
    def _validate_month(cls, value: Any) -> str:
        return _validate_month_str(value, field_name="month")

    @field_validator("symbols", mode="before")
    @classmethod
    def _validate_symbols(cls, value: Any) -> list[str]:
        return _normalize_unique_sorted_symbols(value, field_name="symbols")

    @field_validator("updated_at", mode="after")
    @classmethod
    def _normalize_updated_at(cls, value: datetime) -> datetime:
        return _ensure_utc_datetime(value, field_name="updated_at")


class QuotaStatus(BaseModel):
    """Vue exposée à l'API et à la PWA pour l'affichage du quota mensuel."""

    model_config = ConfigDict(frozen=True)

    month: str
    limit: int = Field(ge=0)
    used: int = Field(ge=0)
    remaining: int = Field(ge=0)
    reset_at: datetime
    symbols: list[str] = Field(default_factory=list)

    @field_validator("month", mode="before")
    @classmethod
    def _validate_month(cls, value: Any) -> str:
        return _validate_month_str(value, field_name="month")

    @field_validator("limit", "used", "remaining", mode="before")
    @classmethod
    def _reject_bool_counts(cls, value: Any) -> Any:
        return _reject_bool_number(value, field_name="La valeur de quota")

    @field_validator("reset_at", mode="after")
    @classmethod
    def _normalize_reset_at(cls, value: datetime) -> datetime:
        return _ensure_utc_datetime(value, field_name="reset_at")

    @field_validator("symbols", mode="before")
    @classmethod
    def _validate_symbols(cls, value: Any) -> list[str]:
        return _normalize_unique_sorted_symbols(value, field_name="symbols")


class MonthlyQuotaStore(Protocol):
    """Contrat de lecture et d'attribution atomique du quota mensuel d'analyses IA."""

    def get_usage(self, profile_id: str, month: str) -> MonthlyAiQuotaUsage | None: ...

    def try_claim_symbols(
        self,
        profile_id: str,
        month: str,
        symbols: Sequence[str],
        *,
        limit: int,
        now: datetime,
    ) -> MonthlyAiQuotaUsage: ...

    def release_symbol(
        self,
        profile_id: str,
        month: str,
        symbol: str,
        *,
        now: datetime,
    ) -> MonthlyAiQuotaUsage | None: ...


ImportMode = Literal["merge", "replace"]
ImportRowStatus = Literal["matched", "ambiguous", "not_found"]
ImportDiffAction = Literal["add", "update", "sum_duplicate", "unchanged", "remove", "skip"]
ImportResolutionSource = Literal["deterministic", "gemini_fallback", "none"]
ImportMimeType = Literal["image/png", "image/jpeg", "image/webp"]
ImportEvaluationStatus = Literal["already_evaluated", "evaluated", "pending", "failed"]


class RawExtractedPosition(BaseModel):
    """Ligne brute extraite d'une capture d'écran de portefeuille avant résolution."""

    model_config = ConfigDict(frozen=True, allow_inf_nan=False)

    raw_name: str
    raw_symbol: str | None = None
    raw_isin: str | None = None
    shares: float = Field(ge=0, le=MAX_POSITION_SHARES)

    @field_validator("raw_name", mode="before")
    @classmethod
    def _validate_raw_name(cls, value: Any) -> str:
        return _require_non_empty_str(value, field_name="raw_name")

    @field_validator("raw_symbol", mode="before")
    @classmethod
    def _normalize_optional_raw_symbol(cls, value: Any) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str):
            raise ValueError("raw_symbol doit être une chaîne de caractères ou None.")
        cleaned = value.strip().upper()
        return cleaned or None

    @field_validator("raw_isin", mode="before")
    @classmethod
    def _normalize_optional_raw_isin(cls, value: Any) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str):
            raise ValueError("raw_isin doit être une chaîne de caractères ou None.")
        cleaned = value.strip().upper()
        return cleaned or None

    @field_validator("shares", mode="before")
    @classmethod
    def _reject_bool_shares(cls, value: Any) -> Any:
        return _reject_bool_number(value, field_name="shares")


class ImportPreviewRow(BaseModel):
    """Ligne prévisualisée d'un import de portefeuille avec statut de résolution et diff."""

    model_config = ConfigDict(frozen=True, allow_inf_nan=False)

    row_id: str
    raw_name: str
    raw_symbol: str | None = None
    raw_isin: str | None = None
    status: ImportRowStatus
    matched_symbol: str | None = None
    matched_name: str | None = None
    resolution_source: ImportResolutionSource = "none"
    shares: float = Field(ge=0, le=MAX_POSITION_SHARES)
    existing_shares: float | None = Field(default=None, ge=0, le=MAX_POSITION_SHARES)
    resulting_shares: float | None = Field(default=None, ge=0, le=MAX_POSITION_SHARES)
    duplicate_count: int = Field(default=1, ge=1)
    included: bool
    diff_action: ImportDiffAction
    note: str | None = None

    @field_validator("row_id", "raw_name", mode="before")
    @classmethod
    def _validate_required_texts(cls, value: Any) -> str:
        return _require_non_empty_str(value)

    @field_validator("matched_symbol", mode="before")
    @classmethod
    def _normalize_optional_matched_symbol(cls, value: Any) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str):
            raise ValueError("matched_symbol doit être une chaîne de caractères ou None.")
        cleaned = value.strip()
        if not cleaned:
            return None
        return normalize_symbol(cleaned, field_name="matched_symbol")

    @field_validator("shares", "existing_shares", "resulting_shares", mode="before")
    @classmethod
    def _reject_bool_quantities(cls, value: Any) -> Any:
        return _reject_bool_number(value, field_name="La quantité")

    @field_validator("duplicate_count", mode="before")
    @classmethod
    def _reject_bool_duplicate_count(cls, value: Any) -> Any:
        return _reject_bool_number(value, field_name="duplicate_count")


MAX_IMPORT_BASE64_REQUEST_LENGTH = 8_000_000


class ImportPreviewRequest(BaseModel):
    """Requête d'aperçu d'import par capture d'écran encodée en base64."""

    model_config = ConfigDict(frozen=True, allow_inf_nan=False)

    image_base64: str = Field(max_length=MAX_IMPORT_BASE64_REQUEST_LENGTH)
    mime_type: ImportMimeType
    mode: ImportMode = "merge"

    @field_validator("image_base64", mode="before")
    @classmethod
    def _validate_image_base64(cls, value: Any) -> str:
        return _require_non_empty_str(value, field_name="image_base64")


class ImportPreviewResponse(BaseModel):
    """Résultat de l'aperçu d'import avec diff et contrôle du plafond de positions."""

    model_config = ConfigDict(frozen=True, allow_inf_nan=False)

    mode: ImportMode
    rows: list[ImportPreviewRow]
    existing_count: int = Field(ge=0)
    projected_count: int = Field(ge=0)
    exceeds_max_positions: bool
    max_positions: int = Field(default=MAX_PORTFOLIO_POSITIONS, ge=1)
    removed_symbols: list[str] = Field(default_factory=list)


class ImportCommitItem(BaseModel):
    """Position validée par l'utilisateur pour l'application d'un import."""

    model_config = ConfigDict(frozen=True, allow_inf_nan=False)

    symbol: str
    shares: float = Field(ge=0, le=MAX_POSITION_SHARES)

    @field_validator("symbol", mode="before")
    @classmethod
    def _normalize_item_symbol(cls, value: Any) -> str:
        return normalize_symbol(value, field_name="symbol")

    @field_validator("shares", mode="before")
    @classmethod
    def _reject_bool_shares(cls, value: Any) -> Any:
        return _reject_bool_number(value, field_name="shares")


class ImportCommitRequest(BaseModel):
    """Requête de validation finale d'un import de portefeuille."""

    model_config = ConfigDict(frozen=True, allow_inf_nan=False)

    mode: ImportMode
    positions: list[ImportCommitItem] = Field(max_length=MAX_PORTFOLIO_POSITIONS)

    @model_validator(mode="after")
    def _validate_unique_symbols(self) -> Self:
        seen: set[str] = set()
        for item in self.positions:
            if item.symbol in seen:
                raise ValueError(f"Symbole en doublon dans l'import : '{item.symbol}'.")
            seen.add(item.symbol)
        return self


class ImportSymbolResult(BaseModel):
    """Statut d'évaluation automatique d'une nouvelle position importée."""

    model_config = ConfigDict(frozen=True, allow_inf_nan=False)

    symbol: str
    status: ImportEvaluationStatus
    error: str | None = None

    @field_validator("symbol", mode="before")
    @classmethod
    def _normalize_result_symbol(cls, value: Any) -> str:
        return normalize_symbol(value, field_name="symbol")


class ImportCommitResponse(BaseModel):
    """Réponse finale d'un commit d'import de portefeuille."""

    model_config = ConfigDict(frozen=True, allow_inf_nan=False)

    status: Literal["ok"] = "ok"
    mode: ImportMode
    applied_count: int = Field(ge=0)
    total_positions: int = Field(ge=0)
    results: list[ImportSymbolResult] = Field(default_factory=list)
    updated_at: datetime
