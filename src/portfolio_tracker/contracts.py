from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, Protocol, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

MAX_COMMENT_LENGTH = 200

Verdict = Literal["ACHAT", "CONSERVER", "VENDRE"]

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

    @field_validator("symbol", "name", mode="before")
    @classmethod
    def _require_non_empty_text(cls, value: Any) -> str:
        if not isinstance(value, str):
            raise ValueError("Une chaîne de caractères non vide est attendue.")
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Ce champ ne peut pas être vide.")
        return cleaned


class StockEvaluation(BaseModel):
    """Contrat de résultat d'évaluation qualitative et quantitative d'une action."""

    model_config = ConfigDict(frozen=True)

    symbol: str
    verdict: Verdict
    score: int = Field(ge=0, le=100)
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
        if not isinstance(value, str):
            raise ValueError("Le commentaire doit être une chaîne de caractères.")
        normalized = " ".join(value.split())
        if not normalized:
            raise ValueError("Le commentaire ne peut pas être vide.")
        if len(normalized) <= MAX_COMMENT_LENGTH:
            return normalized
        limit = MAX_COMMENT_LENGTH - 1
        truncated = normalized[:limit]
        # Évite de couper un mot au milieu lorsqu'un espace est disponible avant la limite.
        if normalized[limit] != " " and " " in truncated:
            candidate = truncated.rsplit(" ", 1)[0].rstrip(" ,;:-")
            if candidate:
                return f"{candidate}…"
        return f"{truncated.rstrip()}…"

    @model_validator(mode="after")
    def _validate_score_verdict_coherence(self) -> Self:
        expected = expected_verdict_for_score(self.score)
        if self.verdict != expected:
            raise ValueError(
                f"Verdict '{self.verdict}' incohérent avec le score {self.score} "
                f"(attendu : '{expected}' pour 0-39=VENDRE, 40-69=CONSERVER, 70-100=ACHAT)."
            )
        return self

    @property
    def decision_label(self) -> str:
        return format_verdict(self.verdict)


class PortfolioRow(BaseModel):
    """Contrat d'une ligne d'action lue depuis un fichier portefeuille."""

    model_config = ConfigDict(frozen=True)

    row_index: int
    symbol: str


class PortfolioRowResult(BaseModel):
    """Contrat du résultat d'analyse d'une ligne de portefeuille."""

    model_config = ConfigDict(frozen=True)

    row_index: int
    symbol: str
    score: int | None = None
    comment: str | None = None
    decision: str | None = None
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.error is None


class PortfolioUpdateResult(BaseModel):
    """Contrat de résultat global de la mise à jour d'un portefeuille Numbers."""

    model_config = ConfigDict(frozen=True)

    input_path: Path
    output_path: Path
    sheet_name: str
    table_name: str
    decision_column_created: bool = False
    saved: bool = True
    results: list[PortfolioRowResult] = Field(default_factory=list)

    @property
    def succeeded(self) -> list[PortfolioRowResult]:
        return [item for item in self.results if item.ok]

    @property
    def failed(self) -> list[PortfolioRowResult]:
        return [item for item in self.results if not item.ok]


def _require_non_empty_str(value: Any, *, field_name: str = "Ce champ") -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field_name} doit être une chaîne de caractères non vide.")
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{field_name} ne peut pas être vide.")
    return cleaned


def _reject_bool_number(value: Any, *, field_name: str = "Ce champ") -> Any:
    # En Python, bool est une sous-classe de int : True/False ne doivent pas être acceptés comme nombres.
    if isinstance(value, bool):
        raise ValueError(f"{field_name} doit être un nombre, pas un booléen.")
    return value


class PortfolioPosition(BaseModel):
    """Position détenue dans un portefeuille (quantité positive, fractions autorisées)."""

    model_config = ConfigDict(frozen=True, allow_inf_nan=False)

    symbol: str
    shares: float = Field(gt=0)
    avg_cost: float | None = Field(default=None, gt=0)

    @field_validator("symbol", mode="before")
    @classmethod
    def _normalize_symbol(cls, value: Any) -> str:
        return _require_non_empty_str(value, field_name="symbol").upper()

    @field_validator("shares", "avg_cost", mode="before")
    @classmethod
    def _reject_bool_values(cls, value: Any) -> Any:
        return _reject_bool_number(value, field_name="La valeur numérique")


class PortfolioSnapshot(BaseModel):
    """Photographie à un instant T des positions et liquidités d'un portefeuille."""

    model_config = ConfigDict(frozen=True, allow_inf_nan=False)

    updated_at: datetime
    positions: list[PortfolioPosition] = Field(default_factory=list)
    cash: float = Field(default=0.0, ge=0)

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
    lines: list[AllocationLine] = Field(default_factory=list)


class PortfolioProfile(BaseModel):
    """Profil utilisateur complet incluant stratégie, watchlist et snapshot."""

    model_config = ConfigDict(frozen=True, allow_inf_nan=False)

    id: str
    name: str
    telegram_chat_id: str
    strategy: str
    max_position_pct: float = Field(default=25.0, gt=0, le=100)
    watchlist: list[str] = Field(default_factory=list)
    snapshot: PortfolioSnapshot = Field(
        default_factory=lambda: PortfolioSnapshot(updated_at=datetime.now(UTC))
    )

    @field_validator("id", "name", "telegram_chat_id", "strategy", mode="before")
    @classmethod
    def _validate_non_empty_texts(cls, value: Any) -> str:
        return _require_non_empty_str(value)

    @field_validator("max_position_pct", mode="before")
    @classmethod
    def _reject_bool_max_pct(cls, value: Any) -> Any:
        return _reject_bool_number(value, field_name="max_position_pct")

    @field_validator("watchlist", mode="before")
    @classmethod
    def _normalize_watchlist(cls, value: Any) -> list[str]:
        if value is None:
            return []
        if not isinstance(value, list):
            raise ValueError("watchlist doit être une liste de symboles.")
        normalized: list[str] = []
        seen: set[str] = set()
        for item in value:
            symbol = _require_non_empty_str(item, field_name="Symbole de watchlist").upper()
            if symbol not in seen:
                seen.add(symbol)
                normalized.append(symbol)
        return normalized


class PreferencesConfig(BaseModel):
    """Configuration globale multi-profils stockée dans preferences.json."""

    model_config = ConfigDict(frozen=True)

    profiles: list[PortfolioProfile] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_unique_profiles(self) -> Self:
        seen_ids: set[str] = set()
        seen_chat_ids: set[str] = set()
        for profile in self.profiles:
            if profile.id in seen_ids:
                raise ValueError(f"Identifiant de profil en doublon : '{profile.id}'.")
            seen_ids.add(profile.id)
            if profile.telegram_chat_id in seen_chat_ids:
                raise ValueError(
                    f"telegram_chat_id en doublon : '{profile.telegram_chat_id}'."
                )
            seen_chat_ids.add(profile.telegram_chat_id)
        return self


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
