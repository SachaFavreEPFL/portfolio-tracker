import json
import logging
import math
import os
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from portfolio_tracker._http import (
    DEFAULT_MAX_RETRIES,
    DEFAULT_RETRY_BACKOFF_SECONDS,
    MAX_RESPONSE_BYTES,
    read_env_file_key,
    request_json,
    sanitize_error_message,
)
from portfolio_tracker.contracts import (
    ADVISE_BUY_ACTIONS,
    MAX_COMMENT_LENGTH,
    MAX_DIAGNOSIS_LENGTH,
    MAX_RATIONALE_LENGTH,
    AccountType,
    DiversificationIdea,
    DiversificationSuggestions,
    EvaluationBreakdown,
    MarketDataProvider,
    PortfolioAdvice,
    PortfolioAdviceItem,
    StockAdvisor,
    StockData,
    StockEvaluation,
    StockEvaluator,
    StockSuggester,
    SuggestPositionContext,
    expected_verdict_for_score,
    normalize_symbol,
)
from portfolio_tracker.market_data import MarketDataError, StockNotFoundError

logger = logging.getLogger(__name__)

ENV_PATH_ENV_VAR = "PORTFOLIO_TRACKER_ENV_PATH"
GEMINI_MODEL_ENV_VAR = "GEMINI_MODEL"
DEFAULT_GEMINI_MODEL = "gemini-4-hydrogen"
DEFAULT_GEMINI_API_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"
DEFAULT_TIMEOUT_SECONDS = 60
DEFAULT_MAX_VALIDATION_RETRIES = 1
DEFAULT_TEMPERATURE = 0.2


def _resolve_default_env_path() -> Path:
    """Résout le chemin du fichier .env depuis l'environnement, le dépôt source ou le dossier courant."""
    env_override = os.environ.get(ENV_PATH_ENV_VAR, "").strip()
    if env_override:
        return Path(env_override).expanduser()

    repo_root = Path(__file__).resolve().parents[2]
    if (repo_root / "pyproject.toml").is_file():
        return repo_root / ".env"
    return Path.cwd() / ".env"


DEFAULT_ENV_PATH = _resolve_default_env_path()

HttpJsonClient = Callable[[str, dict[str, Any], dict[str, str], int], dict[str, Any]]

_EVALUATION_RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "OBJECT",
    "properties": {
        "verdict": {
            "type": "STRING",
            "enum": ["ACHAT", "CONSERVER", "VENDRE"],
        },
        "score": {
            "type": "INTEGER",
            "minimum": 0,
            "maximum": 100,
        },
        "breakdown": {
            "type": "OBJECT",
            "properties": {
                "fundamentals": {
                    "type": "INTEGER",
                    "minimum": 0,
                    "maximum": 25,
                },
                "valuation": {
                    "type": "INTEGER",
                    "minimum": 0,
                    "maximum": 25,
                },
                "catalysts_news": {
                    "type": "INTEGER",
                    "minimum": 0,
                    "maximum": 25,
                },
                "risks_news": {
                    "type": "INTEGER",
                    "minimum": 0,
                    "maximum": 25,
                },
            },
            "required": ["fundamentals", "valuation", "catalysts_news", "risks_news"],
        },
        "comment": {
            "type": "STRING",
        },
        "summary": {
            "type": "STRING",
        },
        "strengths": {
            "type": "ARRAY",
            "items": {"type": "STRING"},
        },
        "risks": {
            "type": "ARRAY",
            "items": {"type": "STRING"},
        },
    },
    "required": [
        "verdict",
        "score",
        "breakdown",
        "comment",
        "summary",
        "strengths",
        "risks",
    ],
}

_SUGGEST_RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "OBJECT",
    "properties": {
        "ideas": {
            "type": "ARRAY",
            "minItems": 3,
            "maxItems": 3,
            "items": {
                "type": "OBJECT",
                "properties": {
                    "symbol": {"type": "STRING"},
                    "name": {"type": "STRING"},
                    "sector": {"type": "STRING"},
                    "rationale": {"type": "STRING"},
                },
                "required": ["symbol", "name", "sector", "rationale"],
            },
        },
    },
    "required": ["ideas"],
}

_ADVISE_RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "OBJECT",
    "properties": {
        "diagnosis": {"type": "STRING"},
        "recommendations": {
            "type": "ARRAY",
            "minItems": 3,
            "maxItems": 5,
            "items": {
                "type": "OBJECT",
                "properties": {
                    "action": {
                        "type": "STRING",
                        "enum": ["RENFORCER", "ALLEGER", "VENDRE", "INITIER", "DIVERSIFIER"],
                    },
                    "symbol": {"type": "STRING"},
                    "name": {"type": "STRING"},
                    "sector": {"type": "STRING"},
                    "allocation_pct": {"type": "NUMBER", "nullable": True},
                    "target_weight_pct": {"type": "NUMBER", "nullable": True},
                    "rationale": {"type": "STRING"},
                },
                "required": ["action", "symbol", "name", "sector", "rationale"],
            },
        },
    },
    "required": ["diagnosis", "recommendations"],
}


class EvaluationError(Exception):
    """Erreur de configuration, d'appel API, de décodage ou de validation lors d'une évaluation."""


def http_post_json(
    url: str,
    payload: dict[str, Any],
    headers: dict[str, str],
    timeout: int,
    *,
    max_retries: int = DEFAULT_MAX_RETRIES,
    backoff_seconds: float = DEFAULT_RETRY_BACKOFF_SECONDS,
    max_response_bytes: int = MAX_RESPONSE_BYTES,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Envoie une requête HTTP POST JSON via la bibliothèque standard avec retry sur erreurs transitoires."""
    return request_json(
        url,
        payload=payload,
        extra_headers=headers,
        timeout=timeout,
        error_cls=EvaluationError,
        max_retries=max_retries,
        backoff_seconds=backoff_seconds,
        max_response_bytes=max_response_bytes,
        sleep=sleep,
        logger_instance=logger,
    )


def resolve_gemini_api_key(
    api_key: str | None = None,
    env_path: Path | None = None,
) -> str:
    """Résout GEMINI_API_KEY depuis l'argument explicite, l'environnement ou un fichier .env."""
    resolved_env_path = env_path if env_path is not None else _resolve_default_env_path()
    candidate: str | None
    if api_key is not None:
        candidate = api_key
    else:
        env_value = os.environ.get("GEMINI_API_KEY")
        if env_value is not None and env_value.strip():
            candidate = env_value
        else:
            candidate = read_env_file_key(
                resolved_env_path, "GEMINI_API_KEY", error_cls=EvaluationError
            )

    resolved = candidate.strip() if candidate is not None else ""
    if not resolved:
        raise EvaluationError(
            "Clé API Gemini introuvable ou vide : fournissez api_key, définissez "
            "GEMINI_API_KEY ou renseignez le fichier .env."
        )
    return resolved


def resolve_gemini_model(model: str | None = None) -> str:
    """Résout le modèle Gemini depuis l'argument explicite, GEMINI_MODEL ou DEFAULT_GEMINI_MODEL."""
    if model is not None:
        cleaned = model.strip()
        if not cleaned:
            raise EvaluationError("Le nom du modèle Gemini ne peut pas être vide.")
        return cleaned
    env_value = os.environ.get(GEMINI_MODEL_ENV_VAR, "").strip()
    return env_value or DEFAULT_GEMINI_MODEL


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _build_etf_evaluation_prompt(
    stock: StockData,
    *,
    stock_json: str,
    date_line: str,
    context_block: str,
) -> str:
    """Construit le prompt d'évaluation Gemini adapté aux ETF (indice, TER, encours, diversification)."""
    return (
        "Tu es un analyste financier rigoureux spécialisé dans les ETF (fonds indiciels cotés). "
        "Évalue l'ETF ci-dessous en croisant les données de marché fournies avec une recherche Google "
        "sur ses caractéristiques et son actualité récente (indice suivi, frais courants / TER, "
        "encours sous gestion / AUM, liquidité, méthode de réplication physique ou synthétique, "
        "diversification géographique et sectorielle, risques macroéconomiques ou de change) "
        "et réponds en français au format JSON structuré.\n"
        "Les métriques d'entreprise individuelle (PER, Free Cash Flow, ROE, marges) ne s'appliquent "
        "pas à un ETF : ne pénalise jamais leur absence dans les données yfinance et appuie-toi sur "
        "Google Search pour vérifier les critères propres aux ETF. "
        "Si le champ `etf_details` est présent dans les données ci-dessous (pondérations sectorielles, "
        "principales lignes, TER, encours issus de yfinance), utilise ces valeurs comme référence vérifiée.\n"
        f"{date_line}"
        "- verdict : exactement une valeur parmi ACHAT, CONSERVER ou VENDRE.\n"
        "- breakdown : décomposition obligatoire en 4 piliers de 0 à 25 chacun "
        "(équilibre strict 50 % construction/frais + 50 % dynamique macro/risques) :\n"
        "  * fundamentals (0-25) : qualité de l'ETF et de sa construction — pertinence de l'indice suivi, "
        "diversification géographique et sectorielle, solidité de l'émetteur, encours (AUM), liquidité "
        "et qualité de réplication.\n"
        "  * valuation (0-25) : compétitivité des frais courants (TER / expense ratio), efficacité de suivi "
        "(tracking difference) et attractivité de la valorisation agrégée de l'indice sous-jacent au regard "
        "de ses perspectives.\n"
        "  * catalysts_news (0-25) : dynamique récente et catalyseurs macroéconomiques/sectoriels de l'indice "
        "suivi issus de Google Search (flux de collecte, cycle économique, politiques monétaires, tendances "
        "structurelles porteuses).\n"
        "  * risks_news (0-25) : maîtrise des risques macroéconomiques, géopolitiques, de change, de "
        "concentration (poids du top 10, d'un pays ou d'un secteur) et de liquidité issus de Google Search "
        "(25 = risques très faibles, 0 = risque critique majeur).\n"
        "- score : entier compris entre 0 (très défavorable) et 100 (très favorable), "
        "OBLIGATOIREMENT égal à fundamentals + valuation + catalysts_news + risks_news, "
        "calibré selon la grille suivante :\n"
        "  * 85-100 (ACHAT forte conviction) : ETF cœur de portefeuille très diversifié, TER très bas, "
        "encours élevé/liquide, dynamique macro porteuse et risques bien maîtrisés.\n"
        "  * 75-84 (ACHAT) : ETF solide, frais compétitifs, bonne diversification et couple rendement/risque "
        "favorable.\n"
        "  * 70-74 (ACHAT opportuniste) : profil positif mais frais/concentration plus marqués ou risques "
        "macro notables à surveiller.\n"
        "  * 55-69 (CONSERVER sain / valorisation exigeante) : ETF de qualité mais indice sous-jacent cher, "
        "concentration élevée ou potentiel limité à court terme.\n"
        "  * 40-54 (CONSERVER sous surveillance) : risques macro/géopolitiques majeurs, frais élevés ou "
        "liquidité/encours fragiles justifiant la prudence.\n"
        "  * 0-39 (VENDRE) : frais excessifs, encours/liquidité insuffisants, indice structurellement dégradé "
        "ou risque majeur non compensé.\n"
        "- Cohérence stricte entre breakdown, score et verdict : "
        "score == fundamentals + valuation + catalysts_news + risks_news, et "
        "0-39 => VENDRE, 40-69 => CONSERVER, 70-100 => ACHAT.\n"
        f"- comment : avis concis et purement analytique en français ({MAX_COMMENT_LENGTH} caractères maximum) "
        "résumant la thèse ETF (indice suivi, TER, diversification, encours/risques macro) pour un tableur, "
        "sans répéter la note ni la décision (Achat/Conserver/Vendre) qui figurent déjà dans d'autres colonnes.\n"
        "- summary : synthèse concise et factuelle intégrant indice suivi, frais/TER, encours, diversification "
        "et contexte macro récent.\n"
        "- strengths : liste des principaux points forts observables de l'ETF.\n"
        "- risks : liste des principaux risques ou points de vigilance (concentration, change, macro, TER, liquidité).\n\n"
        f"Données de l'ETF :\n{stock_json}{context_block}"
    )


def _build_evaluation_prompt(
    stock: StockData,
    *,
    analysis_date: str | None = None,
    portfolio_context: str | None = None,
) -> str:
    # Exclut le consensus sell-side pour préserver l'indépendance de l'analyse Gemini.
    stock_json = json.dumps(
        stock.model_dump(mode="json", exclude={"recommendation_key"}),
        indent=2,
        ensure_ascii=False,
    )
    date_line = f"Date d'analyse : {analysis_date}\n" if analysis_date else ""
    cleaned_context = portfolio_context.strip() if portfolio_context is not None else ""
    context_block = (
        "\n\nContexte portefeuille du profil (tiens compte de la stratégie, "
        "du poids actuel du titre et de l'exposition maximale autorisée) :\n"
        f"{cleaned_context}"
        if cleaned_context
        else ""
    )
    if stock.quote_type == "ETF":
        return _build_etf_evaluation_prompt(
            stock,
            stock_json=stock_json,
            date_line=date_line,
            context_block=context_block,
        )
    extra_context_parts: list[str] = []
    if stock.sector is not None:
        extra_context_parts.append(f"secteur={stock.sector}")
    if stock.free_cash_flow is not None:
        extra_context_parts.append(f"FCF={stock.free_cash_flow:g}")
    if stock.operating_cash_flow is not None:
        extra_context_parts.append(f"OCF={stock.operating_cash_flow:g}")
    if stock.return_on_equity is not None:
        extra_context_parts.append(f"ROE={stock.return_on_equity:.1%}")
    if stock.earnings_growth is not None:
        extra_context_parts.append(f"croissance bénéfices={stock.earnings_growth:.1%}")
    extra_context_line = (
        f"Repères sectoriels et cash-flow disponibles : {', '.join(extra_context_parts)}.\n"
        if extra_context_parts
        else ""
    )
    return (
        "Tu es un analyste financier rigoureux. Évalue l'action ci-dessous en croisant "
        "les données financières fournies avec une recherche Google sur son actualité récente "
        "(derniers résultats trimestriels, guidance, annonces stratégiques ou produits, "
        "risques réglementaires ou géopolitiques, mouvements récents du cours) "
        "et réponds en français au format JSON structuré.\n"
        "Les chiffres yfinance fournis peuvent avoir du retard par rapport à la situation réelle : "
        "en cas d'inflexion, l'actualité récente issue de Google Search prime sur les données historiques.\n"
        f"{date_line}"
        f"{extra_context_line}"
        "- verdict : exactement une valeur parmi ACHAT, CONSERVER ou VENDRE.\n"
        "- breakdown : décomposition obligatoire en 4 piliers de 0 à 25 chacun "
        "(équilibre strict 50 % fondamentaux/valorisation + 50 % actualité récente/risques) :\n"
        "  * fundamentals (0-25) : qualité du modèle économique, moat, marges, cash-flows "
        "(free_cash_flow, operating_cash_flow), rentabilité (return_on_equity), croissance "
        "(revenue_growth, earnings_growth) et solidité du bilan, contextualisés par sector.\n"
        "  * valuation (0-25) : attractivité du PER fwd rapporté au secteur et aux perspectives actuelles.\n"
        "  * catalysts_news (0-25) : actualité positive et dynamique récente issue de Google Search "
        "(derniers résultats trimestriels, guidance, carnet de commandes, lancements produits/IA/M&A).\n"
        "  * risks_news (0-25) : maîtrise des risques récents et structurels issus de Google Search "
        "(25 = risques très faibles, 0 = risque critique non résolu : gouvernance, contrôle interne, "
        "antitrust, géopolitique, pression FCF/CapEx, exécution).\n"
        "- score : entier compris entre 0 (très défavorable) et 100 (très favorable), "
        "OBLIGATOIREMENT égal à fundamentals + valuation + catalysts_news + risks_news, "
        "calibré selon la grille suivante :\n"
        "  * 85-100 (ACHAT forte conviction) : fondamentaux exceptionnels, valorisation nettement "
        "décotée, catalyseurs clairs et risques maîtrisés.\n"
        "  * 75-84 (ACHAT) : dossier solide à valorisation attractive et rapport rendement/risque "
        "favorable.\n"
        "  * 70-74 (ACHAT opportuniste) : profil positif mais marge de sécurité plus étroite ou "
        "risques notables à surveiller.\n"
        "  * 55-69 (CONSERVER sain / valorisation exigeante) : entreprise de qualité mais multiple "
        "tendu ou potentiel limité à court terme.\n"
        "  * 40-54 (CONSERVER sous surveillance) : risques majeurs non résolus (gouvernance, "
        "contrôle interne, enquêtes réglementaires, dégradation du FCF ou de l'exécution) "
        "justifiant la prudence malgré de bons fondamentaux historiques.\n"
        "  * 0-39 (VENDRE) : thèse dégradée, valorisation excessive sans relais ou risque "
        "structurel critique.\n"
        "  Évite d'empiler les dossiers CONSERVER autour de 67-68 : distingue nettement un dossier "
        "cher mais sain (55-69) d'un dossier fragilisé par un risque majeur (40-54).\n"
        "- Règles d'arbitrage complémentaires :\n"
        "  * CapEx d'infrastructure et FCF : distingue un FCF temporairement comprimé ou négatif par des "
        "CapEx d'infrastructure volontaires (financés par un fort cash-flow opérationnel sans dégradation "
        "bilancielle) d'une détérioration structurelle du modèle économique. Réserve 40-54 aux risques "
        "critiques non maîtrisés (gouvernance/contrôle interne, litige existentiel, perte d'avantage "
        "concurrentiel ou tension bilancielle) et applique un barème homogène entre pairs comparables "
        "exposés aux mêmes cycles CapEx ou procédures antitrust.\n"
        "  * Multiples PER fwd atypiques : si le forward_pe fourni paraît anormalement bas (< 10x sur "
        "une valeur de forte croissance) ou présente un écart marqué avec l'actualité récente issue de "
        "la recherche Google, privilégie le multiple prospectif cohérent avec l'actualité récente et "
        "signale l'anomalie de consensus dans risks.\n"
        "  * Cohérence ACHAT opportuniste (70-74) : exige une asymétrie rendement/risque positive ; "
        "si les risques à court terme (ex. repli attendu du BNPA, dette élevée ou rallye récent) "
        "dominent la thèse, préfère CONSERVER (55-69).\n"
        "- Cohérence stricte entre breakdown, score et verdict : "
        "score == fundamentals + valuation + catalysts_news + risks_news, et "
        "0-39 => VENDRE, 40-69 => CONSERVER, 70-100 => ACHAT.\n"
        f"- comment : avis concis et purement analytique en français ({MAX_COMMENT_LENGTH} caractères maximum) "
        "résumant la thèse (valorisation, catalyseurs, risques) pour un tableur, sans répéter "
        "la note ni la décision (Achat/Conserver/Vendre) qui figurent déjà dans d'autres colonnes. "
        "Pour citer le multiple de valorisation, utilise systématiquement la notation « PER fwd » "
        "pour le P/E prospectif (et « PER trailing » uniquement si pertinent), sans variantes "
        "(évite « P/E », « PE estimé », etc.).\n"
        "- summary : synthèse concise et factuelle intégrant fondamentaux et actualité récente.\n"
        "- strengths : liste des principaux points forts observables.\n"
        "- risks : liste des principaux risques ou points de vigilance.\n\n"
        f"Données de l'action :\n{stock_json}{context_block}"
    )


def _format_suggest_position(
    position: SuggestPositionContext,
    *,
    include_weight: bool,
    include_analysis: bool = False,
) -> str:
    """Formate une ligne de contexte non confidentiel pour les prompts portefeuille."""
    details: list[str] = []
    if position.quote_type:
        details.append(f"type={position.quote_type}")
    if include_weight and position.weight_pct is not None:
        details.append(f"poids={position.weight_pct:.1f}%")
    if position.sector:
        details.append(f"secteur={position.sector}")
    if position.country:
        details.append(f"pays={position.country}")
    if position.currency:
        details.append(f"devise={position.currency}")
    if position.score is not None:
        details.append(f"note={position.score}/100")
    if include_analysis and position.verdict:
        details.append(f"verdict={position.verdict}")
    if include_analysis and position.summary:
        cleaned_summary = " ".join(position.summary.split())
        if len(cleaned_summary) > 140:
            cleaned_summary = f"{cleaned_summary[:139].rstrip()}…"
        details.append(f"résumé={cleaned_summary}")
    if position.quote_type == "ETF" and position.etf_details is not None:
        etf = position.etf_details
        if etf.expense_ratio_pct is not None:
            details.append(f"TER={etf.expense_ratio_pct:.2f}%")
        if etf.total_assets is not None and etf.total_assets > 0:
            if etf.total_assets >= 1e9:
                details.append(f"encours={etf.total_assets / 1e9:.2f}Md")
            elif etf.total_assets >= 1e6:
                details.append(f"encours={etf.total_assets / 1e6:.0f}M")
        if etf.sector_weights:
            top_sectors = sorted(
                etf.sector_weights.items(), key=lambda item: (-item[1], item[0])
            )[:4]
            sectors_str = ", ".join(f"{name}:{pct:.1f}%" for name, pct in top_sectors)
            details.append(f"secteurs_etf=[{sectors_str}]")
        if etf.top_holdings:
            top_lines = ", ".join(
                f"{h.symbol or h.name}:{h.weight_pct:.1f}%" for h in etf.top_holdings[:5]
            )
            details.append(f"top_lignes=[{top_lines}]")
    if not details:
        return f"- {position.symbol}"
    return f"- {position.symbol} ({', '.join(details)})"


def _aggregate_exposure(
    positions: Sequence[SuggestPositionContext],
    *,
    attr: str,
) -> list[tuple[str, float, int]]:
    """Agrège le poids relatif (%) et le nombre de lignes par attribut catégoriel."""
    weights: dict[str, float] = {}
    counts: dict[str, int] = {}
    for pos in positions:
        raw_val = getattr(pos, attr)
        label = (
            raw_val.strip()
            if isinstance(raw_val, str) and raw_val.strip()
            else "Non renseigné"
        )
        counts[label] = counts.get(label, 0) + 1
        if pos.weight_pct is not None:
            weights[label] = weights.get(label, 0.0) + pos.weight_pct
        else:
            weights.setdefault(label, 0.0)
    return sorted(
        ((label, weights[label], counts[label]) for label in counts),
        key=lambda item: (-item[1], -item[2], item[0]),
    )


def _aggregate_sector_exposure(
    positions: Sequence[SuggestPositionContext],
) -> list[tuple[str, float, int]]:
    """Agrège l'exposition sectorielle avec transparence ETF quand sector_weights est renseigné."""
    weights: dict[str, float] = {}
    counts: dict[str, int] = {}
    for pos in positions:
        etf_sectors = (
            pos.etf_details.sector_weights
            if (pos.quote_type == "ETF" and pos.etf_details is not None)
            else {}
        )
        if etf_sectors and pos.weight_pct is not None:
            total_share = sum(etf_sectors.values())
            norm_factor = 100.0 / total_share if total_share > 100.0 else 1.0
            covered_pct = 0.0
            for sector_name, sector_pct in etf_sectors.items():
                contribution = pos.weight_pct * (sector_pct * norm_factor) / 100.0
                if contribution <= 0.0:
                    continue
                weights[sector_name] = weights.get(sector_name, 0.0) + contribution
                counts[sector_name] = counts.get(sector_name, 0) + 1
                covered_pct += sector_pct * norm_factor
            residual_weight = pos.weight_pct * max(0.0, 100.0 - covered_pct) / 100.0
            if residual_weight >= 0.05:
                fallback_label = (
                    pos.sector.strip()
                    if isinstance(pos.sector, str) and pos.sector.strip()
                    else "Autres / Non ventilé (ETF)"
                )
                weights[fallback_label] = weights.get(fallback_label, 0.0) + residual_weight
                counts[fallback_label] = counts.get(fallback_label, 0) + 1
            continue

        raw_val = pos.sector
        label = (
            raw_val.strip()
            if isinstance(raw_val, str) and raw_val.strip()
            else "Non renseigné"
        )
        counts[label] = counts.get(label, 0) + 1
        if pos.weight_pct is not None:
            weights[label] = weights.get(label, 0.0) + pos.weight_pct
        else:
            weights.setdefault(label, 0.0)
    return sorted(
        ((label, weights[label], counts[label]) for label in counts),
        key=lambda item: (-item[1], -item[2], item[0]),
    )


def _format_aggregates(items: list[tuple[str, float, int]]) -> str:
    if not items:
        return "aucune donnée"
    return ", ".join(
        f"{label}: {weight:.1f}% ({count} ligne{'s' if count > 1 else ''})"
        for label, weight, count in items
    )


def _account_type_instructions(account_type: AccountType) -> str:
    if account_type == "PEA":
        return (
            "- Enveloppe fiscale : PEA uniquement. Pour toute nouvelle idée (`INITIER`, `DIVERSIFIER`), "
            "propose EXCLUSIVEMENT des actions européennes ou des ETF synthétiques éligibles au PEA.\n"
        )
    if account_type == "CTO":
        return (
            "- Enveloppe fiscale : CTO (Compte-Titres Ordinaire) uniquement. "
            "Aucune contrainte d'éligibilité PEA ; ne justifie jamais un choix par l'éligibilité PEA.\n"
        )
    return (
        "- Enveloppe fiscale : CTO & PEA combinés. Tiens compte du fait que les titres US relèvent du CTO "
        "et les ETF/actions européennes du PEA (évite d'ignorer le frottement d'enveloppe lors des arbitrages).\n"
    )


_LOW_SCORE_THRESHOLD = 65
_US_COUNTRY_ALIASES = {"united states", "us", "usa", "états-unis", "etats-unis"}
_ETF_SP500_OR_US_TICKERS = frozenset(
    {
        "ESE",
        "PE500",
        "SP5",
        "PSP5",
        "SPY",
        "VOO",
        "IVV",
        "CSPX",
        "VUAA",
        "SXR8",
        "SPYL",
        "QQQ",
        "QQQM",
        "PUST",
        "PANX",
        "ANX",
        "EQQQ",
        "CNDX",
        "NQSE",
        "UST",
        "VTI",
        "ITOT",
        "IWM",
    }
)
_ETF_MSCI_WORLD_TICKERS = frozenset(
    {
        "CW8",
        "WPEA",
        "EWLD",
        "IWDA",
        "SWDA",
        "EUNL",
        "URTH",
        "MWRD",
        "LCWD",
        "WRD",
        "XMWO",
        "DCAM",
        "SWRD",
    }
)
_ETF_ALL_WORLD_TICKERS = frozenset(
    {"VWCE", "VWRL", "VT", "ACWI", "SPYI", "FWRA", "IMIE", "WEBN"}
)


def _estimate_etf_us_share(position: SuggestPositionContext) -> float:
    """Estime la part US (0.0 à 1.0) d'un ETF par heuristique simple sur le ticker, le résumé et le pays."""
    if position.quote_type != "ETF":
        return 0.0
    base_symbol = position.symbol.upper().split(".", maxsplit=1)[0]
    if base_symbol in _ETF_SP500_OR_US_TICKERS:
        return 1.0
    if base_symbol in _ETF_MSCI_WORLD_TICKERS:
        return 0.70
    if base_symbol in _ETF_ALL_WORLD_TICKERS:
        return 0.65

    summary_lower = (position.summary or "").lower()
    if any(
        keyword in summary_lower
        for keyword in (
            "s&p 500",
            "s&p500",
            "sp500",
            "nasdaq",
            "russell 2000",
            "msci usa",
            "total stock market",
            "actions américaines",
            "actions us",
        )
    ):
        return 1.0
    if "msci world" in summary_lower:
        return 0.70
    if any(
        keyword in summary_lower
        for keyword in ("acwi", "all-world", "all world", "ftse global")
    ):
        return 0.65
    if any(
        keyword in summary_lower
        for keyword in (
            "euro stoxx",
            "stoxx 600",
            "stoxx europe",
            "msci europe",
            "cac 40",
            "dax",
            "emerging",
            "émergent",
            "japan",
            "japon",
            "asia",
            "asie",
            "china",
            "chine",
            "india",
            "inde",
        )
    ):
        return 0.0

    country_lower = (position.country or "").strip().lower()
    if country_lower in _US_COUNTRY_ALIASES:
        return 1.0
    return 0.0


_DUST_POSITION_THRESHOLD_PCT = 0.5


def _format_dust_positions(held_positions: Sequence[SuggestPositionContext]) -> str:
    """Identifie les poussières résiduelles (< 0,5%) distinctes des micro-lignes (< 2%)."""
    dust: list[str] = []
    for pos in held_positions:
        if pos.weight_pct is None or not (0.0 < pos.weight_pct < _DUST_POSITION_THRESHOLD_PCT):
            continue
        formatted = f"{pos.weight_pct:.2f}%" if pos.weight_pct < 0.1 else f"{pos.weight_pct:.1f}%"
        dust.append(f"{pos.symbol} ({formatted})")
    return ", ".join(dust) if dust else "aucune"


def _compute_advise_signals(
    held_positions: Sequence[SuggestPositionContext],
    *,
    max_position_pct: float,
) -> tuple[str, str, str, str, str, set[str], set[str], bool]:
    """Calcule les alertes déterministes de concentration, micro-lignes et scores faibles."""
    near_limit_threshold = 0.8 * max_position_pct
    exceeding: list[str] = []
    near_limit: list[str] = []
    micro_positions: list[str] = []
    low_score_entries: list[tuple[int, str, str]] = []
    weights: list[float] = []
    has_etf = False
    etf_us_weight = 0.0

    for pos in held_positions:
        if pos.quote_type == "ETF":
            has_etf = True
        if pos.score is not None and pos.score < _LOW_SCORE_THRESHOLD:
            verdict_label = f", {pos.verdict}" if pos.verdict else ""
            weight_label = f", poids={pos.weight_pct:.1f}%" if pos.weight_pct is not None else ""
            low_score_entries.append(
                (
                    pos.score,
                    pos.symbol,
                    f"{pos.symbol} (note={pos.score}/100{verdict_label}{weight_label})",
                )
            )
        if pos.weight_pct is None:
            continue
        weights.append(pos.weight_pct)
        if pos.quote_type == "ETF":
            etf_us_weight += pos.weight_pct * _estimate_etf_us_share(pos)
        if pos.weight_pct > max_position_pct:
            exceeding.append(f"{pos.symbol} ({pos.weight_pct:.1f}% > {max_position_pct:.1f}%)")
        elif pos.weight_pct >= near_limit_threshold:
            near_limit.append(
                f"{pos.symbol} ({pos.weight_pct:.1f}% >= {near_limit_threshold:.1f}%)"
            )
        if 0.0 < pos.weight_pct < 2.0:
            micro_positions.append(f"{pos.symbol} ({pos.weight_pct:.1f}%)")

    low_score_entries.sort(key=lambda item: (item[0], item[1]))
    low_scores_summary = (
        ", ".join(label for _, _, label in low_score_entries)
        if low_score_entries
        else "aucune"
    )

    top3_weight = sum(sorted(weights, reverse=True)[:3]) if weights else 0.0
    top3_summary = f"{top3_weight:.1f}% (alerte concentration >= 50%)" if top3_weight >= 50.0 else f"{top3_weight:.1f}%"

    equity_positions = [pos for pos in held_positions if pos.quote_type != "ETF"]
    country_weights: dict[str, float] = {}
    us_label_key: str | None = None
    for label, weight, _ in _aggregate_exposure(equity_positions, attr="country"):
        if label == "Non renseigné":
            continue
        country_weights[label] = weight
        if us_label_key is None and label.strip().lower() in _US_COUNTRY_ALIASES:
            us_label_key = label
    if etf_us_weight > 0.0:
        # Transparence approchée des ETF larges pour déclencher l'anti-concentration US dès 50% réel.
        target_us_label = us_label_key or "United States"
        country_weights[target_us_label] = country_weights.get(target_us_label, 0.0) + etf_us_weight

    overweight_countries = {
        label for label, weight in country_weights.items() if weight >= 50.0
    }
    sector_positions = [
        pos
        for pos in held_positions
        if pos.quote_type != "ETF"
        or (pos.etf_details is not None and bool(pos.etf_details.sector_weights))
    ]
    overweight_sectors = {
        label
        for label, weight, _ in _aggregate_sector_exposure(sector_positions)
        if label not in {"Non renseigné", "Autres / Non ventilé (ETF)"} and weight >= 35.0
    }

    return (
        ", ".join(exceeding) if exceeding else "aucune",
        ", ".join(near_limit) if near_limit else "aucune",
        ", ".join(micro_positions) if micro_positions else "aucune",
        low_scores_summary,
        top3_summary,
        overweight_countries,
        overweight_sectors,
        has_etf,
    )


def _build_advise_prompt(
    *,
    held_positions: Sequence[SuggestPositionContext],
    watchlist_positions: Sequence[SuggestPositionContext],
    strategy: str,
    max_position_pct: float,
    has_budget: bool,
    include_etfs: bool = True,
    account_type: AccountType = "CTO_PEA",
    analysis_date: str | None = None,
) -> str:
    """Construit un prompt strictement anonymisé pour le conseil global d'amélioration."""
    date_line = f"Date d'analyse : {analysis_date}\n" if analysis_date else ""
    cleaned_strategy = strategy.strip() or "Diversification équilibrée long terme."

    held_block = (
        "\n".join(
            _format_suggest_position(position, include_weight=True, include_analysis=True)
            for position in held_positions
        )
        if held_positions
        else "- Aucune position détenue actuellement."
    )
    watchlist_block = (
        "\n".join(
            _format_suggest_position(position, include_weight=False, include_analysis=True)
            for position in watchlist_positions
        )
        if watchlist_positions
        else "- Aucune action en watchlist."
    )

    type_summary = _format_aggregates(_aggregate_exposure(held_positions, attr="quote_type"))
    sector_summary = _format_aggregates(_aggregate_sector_exposure(held_positions))
    country_summary = _format_aggregates(_aggregate_exposure(held_positions, attr="country"))
    currency_summary = _format_aggregates(_aggregate_exposure(held_positions, attr="currency"))
    dust_summary = _format_dust_positions(held_positions)
    (
        exceeds_summary,
        near_limit_summary,
        micro_summary,
        low_scores_summary,
        top3_summary,
        overweight_countries,
        overweight_sectors,
        has_etf,
    ) = _compute_advise_signals(held_positions, max_position_pct=max_position_pct)

    anti_concentration_lines: list[str] = []
    if overweight_countries or overweight_sectors:
        parts: list[str] = []
        if overweight_countries:
            parts.append(f"pays surpondérés ({', '.join(sorted(overweight_countries))})")
        if overweight_sectors:
            parts.append(f"secteurs surpondérés ({', '.join(sorted(overweight_sectors))})")
        anti_concentration_lines.append(
            "- Règle anti-concentration : ne propose aucune action `INITIER` ou `DIVERSIFIER` "
            f"sur une action individuelle appartenant aux {' et '.join(parts)}.\n"
        )
    if has_etf:
        anti_concentration_lines.append(
            "- Note chevauchement ETF : les ETF larges (ex. MSCI World, S&P 500) contiennent déjà "
            "~65-70% d'actions US et une forte part de Tech ; tiens-en compte dans l'exposition réelle.\n"
        )
    anti_concentration_block = "".join(anti_concentration_lines)
    account_instructions = _account_type_instructions(account_type)

    budget_instructions = (
        "- Mode déploiement de budget : l'utilisateur souhaite investir un nouveau budget. "
        "Propose au moins une recommandation d'achat (`RENFORCER`, `INITIER` ou `DIVERSIFIER`). "
        "Chaque ligne d'achat doit recevoir un `allocation_pct` (> 0) dont la somme totale vaut "
        "EXACTEMENT 100.0. Toute éventuelle ligne `ALLEGER` ou `VENDRE` doit avoir `allocation_pct` à 0 ou null. "
        "Mets `target_weight_pct` à null en mode budget.\n"
        "- Distinction palier vs cible en mode budget : si l'apport prévu ne permet d'atteindre qu'une fraction "
        "de la cible indicative long terme, précise explicitement dans `rationale` qu'il s'agit d'un "
        "premier palier progressif (sans laisser entendre que le versement suffit à atteindre la cible).\n"
        if has_budget
        else "- Mode diagnostic global (sans nouveau budget à déployer) : mets `allocation_pct` à null "
        "pour chaque recommandation, et renseigne OBLIGATOIREMENT `target_weight_pct` (pourcentage cible du "
        "portefeuille total entre 0 et 100) cohérent avec l'action :\n"
        "  * `ALLEGER` : `target_weight_pct` strictement inférieur au poids actuel et strictement positif (> 0).\n"
        "  * `VENDRE` : `target_weight_pct` égal à 0.0 (liquidation totale).\n"
        "  * `RENFORCER` : `target_weight_pct` strictement supérieur au poids actuel.\n"
        "  * `INITIER` / `DIVERSIFIER` : `target_weight_pct` strictement positif (> 0).\n"
    )
    etf_instructions = (
        "- Préférence ETF activée (`include_etfs=True`) : intègre les ETF existants dans le diagnostic "
        "global (ex. approche Core-Satellite : cœur ETF diversifié + satellites actions individuelles) "
        "et propose des actions `INITIER`, `RENFORCER` ou `DIVERSIFIER` sur des ETF pertinents si cela "
        "améliore la diversification ou la structure du portefeuille.\n"
        if include_etfs
        else "- Préférence ETF désactivée (`include_etfs=False`) : tiens compte des éventuels ETF déjà "
        "détenus dans le diagnostic global (y compris `ALLEGER` ou `VENDRE` si pertinent), mais propose EXCLUSIVEMENT "
        "des actions individuelles (`EQUITY`) pour toute nouvelle idée ou recommandation d'achat "
        "(`INITIER`, `RENFORCER`, `DIVERSIFIER`) — ne recommande pas d'ETF.\n"
    )
    symbol_examples = "MSFT, ASML.AS, MC.PA, IWDA.AS, CW8.PA" if include_etfs else "MSFT, ASML.AS, MC.PA"

    return (
        "Tu es un conseiller financier rigoureux. À partir de l'état anonymisé du portefeuille "
        "ci-dessous et d'une recherche Google sur l'actualité boursière récente, établis un diagnostic "
        "global et propose entre 3 et 5 recommandations prioritaires et concrètes pour améliorer le portefeuille.\n"
        f"{date_line}"
        f"Stratégie du portefeuille : {cleaned_strategy}\n"
        f"Enveloppe / Type de compte : {account_type}\n"
        f"Exposition maximale cible par position : {max_position_pct:.1f}%\n"
        f"Inclure des ETF dans les recommandations : {'Oui' if include_etfs else 'Non (actions individuelles uniquement)'}\n"
        f"Nombre de lignes détenues : {len(held_positions)} | En watchlist : {len(watchlist_positions)}\n\n"
        "Agrégats calculés sur les positions détenues :\n"
        f"- Répartition par type d'actif : {type_summary}\n"
        f"- Répartition sectorielle : {sector_summary}\n"
        f"- Répartition géographique : {country_summary}\n"
        f"- Répartition par devise : {currency_summary}\n"
        f"- Concentration Top 3 : {top3_summary}\n"
        f"- Alertes dépassement seuil max (exceeds_max_weight) : {exceeds_summary}\n"
        f"- Alertes proximité plafond (>= 80% du seuil) : {near_limit_summary}\n"
        f"- Micro-lignes résiduelles (< 2%) : {micro_summary}\n"
        f"- Poussières / lignes résiduelles (< 0,5%) : {dust_summary}\n"
        f"- Positions détenues les moins bien notées (< {_LOW_SCORE_THRESHOLD}/100, par score croissant) : {low_scores_summary}\n\n"
        f"Positions actuellement détenues (poids relatifs uniquement) :\n{held_block}\n\n"
        f"Titres suivis en watchlist (non détenus) :\n{watchlist_block}\n\n"
        "Contraintes impératives :\n"
        "- Réponds en français au format JSON strict conforme au schéma : "
        '{"diagnosis": "...", "recommendations": [{"action", "symbol", "name", "sector", "allocation_pct", "target_weight_pct", "rationale"}]}.\n'
        f"- `diagnosis` : UNE seule brève phrase en français ({MAX_DIAGNOSIS_LENGTH} caractères maximum) "
        "expliquant directement ce qui déséquilibre le portefeuille ou ce qu'il faut améliorer.\n"
        "- Cohérence stricte `diagnosis` <-> `recommendations` : chaque déséquilibre, position proche du plafond "
        "ou micro-ligne mentionné dans `diagnosis` doit être traité par une recommandation correspondante ou "
        "brièvement justifié dans `recommendations`.\n"
        "- `recommendations` : entre 3 et 5 recommandations distinctes (aucun symbole en doublon).\n"
        "- Règles strictes pour `action` :\n"
        "  * `RENFORCER` : uniquement pour un symbole déjà présent dans les positions détenues.\n"
        "  * `ALLEGER` : allègement partiel d'un symbole déjà détenu (traite de façon cohérente toutes les lignes dépassant ou frôlant le plafond). "
        "Si un titre recommandé en `ALLEGER` pour plafonnement a le verdict `ACHAT`, rappelle explicitement son score dans `rationale` "
        "et examine également les lignes moins bien notées du même pays ou secteur.\n"
        "  * `VENDRE` : liquidation totale d'un symbole déjà détenu (ex. micro-ligne résiduelle, poussière < 0,5% issue d'un spin-off, ou thèse fondamentale dégradée). "
        "Si des poussières (< 0,5%) existent, évalue explicitement leur liquidation ou justifie brièvement leur maintien.\n"
        "  * `INITIER` : uniquement pour un symbole non détenu (en watchlist ou absent du portefeuille).\n"
        "  * `DIVERSIFIER` : uniquement pour une nouvelle idée absente à la fois des positions détenues et de la watchlist.\n"
        "- Fiscalité et frottements d'arbitrage : distingue le transfert entre enveloppes (CTO/PEA) de la "
        "fiscalité sur plus-values au sein d'un CTO (PFU 30%). N'écris JAMAIS « sans frottement » lorsqu'un "
        "achat est financé par la vente d'une position en CTO.\n"
        f"{account_instructions}"
        f"{anti_concentration_block}"
        f"{etf_instructions}"
        f"{budget_instructions}"
        f"- Chaque `symbol` doit être un ticker Yahoo Finance valide en majuscules (ex. {symbol_examples}).\n"
        f"- Chaque `rationale` justifie la décision en français en la reliant au portefeuille ({MAX_RATIONALE_LENGTH} caractères maximum), "
        "en indiquant si possible un poids cible indicatif pour les allègements/renforcements.\n"
        "- Utilise Google Search pour vérifier les fondamentaux (ou l'indice/TER/encours pour un ETF) et l'actualité récente des titres cités."
    )


def _build_suggest_prompt(
    *,
    held_positions: Sequence[SuggestPositionContext],
    watchlist_positions: Sequence[SuggestPositionContext],
    strategy: str,
    max_position_pct: float,
    excluded_symbols: set[str],
    include_etfs: bool = True,
    analysis_date: str | None = None,
) -> str:
    """Construit un prompt strictement anonymisé pour suggérer 3 titres de diversification."""
    date_line = f"Date d'analyse : {analysis_date}\n" if analysis_date else ""
    cleaned_strategy = strategy.strip() or "Diversification équilibrée long terme."
    held_block = (
        "\n".join(
            _format_suggest_position(position, include_weight=True)
            for position in held_positions
        )
        if held_positions
        else "- Aucune position détenue actuellement."
    )
    watchlist_block = (
        "\n".join(
            _format_suggest_position(position, include_weight=False)
            for position in watchlist_positions
        )
        if watchlist_positions
        else "- Aucun titre en watchlist."
    )
    excluded_list = ", ".join(sorted(excluded_symbols)) if excluded_symbols else "aucun"

    if include_etfs:
        intro_target = "3 nouvelles idées d'investissement distinctes (actions individuelles et/ou ETF)"
        etf_rule = (
            "- Préférence ETF activée (`include_etfs=True`) : autorise le mix actions individuelles + ETF "
            "et inclus de préférence au moins 1 ETF pertinent (ex. ETF monde, géographique, sectoriel ou "
            "cœur de portefeuille) pour combler les trous de diversification.\n"
        )
        symbol_examples = "MSFT, ASML.AS, MC.PA, IWDA.AS, CW8.PA"
        name_desc = "le nom de l'entreprise ou de l'ETF"
    else:
        intro_target = "3 nouvelles actions individuelles distinctes"
        etf_rule = (
            "- Préférence ETF désactivée (`include_etfs=False`) : propose EXCLUSIVEMENT des actions "
            "individuelles (`EQUITY`). Ne propose AUCUN ETF, fonds indiciel ou tracker.\n"
        )
        symbol_examples = "MSFT, ASML.AS, MC.PA"
        name_desc = "le nom de l'entreprise"

    type_summary = _format_aggregates(_aggregate_exposure(held_positions, attr="quote_type"))
    sector_summary = _format_aggregates(_aggregate_sector_exposure(held_positions))
    country_summary = _format_aggregates(_aggregate_exposure(held_positions, attr="country"))
    currency_summary = _format_aggregates(_aggregate_exposure(held_positions, attr="currency"))
    (
        _exceeds_summary,
        _near_limit_summary,
        _micro_summary,
        _low_scores_summary,
        top3_summary,
        overweight_countries,
        overweight_sectors,
        has_etf,
    ) = _compute_advise_signals(held_positions, max_position_pct=max_position_pct)

    anti_concentration_lines: list[str] = []
    if overweight_countries or overweight_sectors:
        parts: list[str] = []
        if overweight_countries:
            parts.append(f"pays surpondérés ({', '.join(sorted(overweight_countries))})")
        if overweight_sectors:
            parts.append(f"secteurs surpondérés ({', '.join(sorted(overweight_sectors))})")
        anti_concentration_lines.append(
            "- Règle anti-concentration : ne propose aucune action individuelle ni aucun ETF "
            f"mono-pays/mono-secteur renforçant les {' et '.join(parts)}.\n"
        )
    if has_etf:
        anti_concentration_lines.append(
            "- Note chevauchement ETF : les ETF larges (ex. MSCI World, S&P 500) contiennent déjà "
            "~65-70% d'actions US et une forte part de Tech ; tiens-en compte dans l'exposition réelle.\n"
        )
    anti_concentration_block = "".join(anti_concentration_lines)

    return (
        "Tu es un analyste financier rigoureux. À partir du profil d'exposition ci-dessous "
        f"et d'une recherche Google sur l'actualité boursière récente, propose exactement "
        f"{intro_target} pour diversifier ce portefeuille.\n"
        f"{date_line}"
        f"Stratégie du portefeuille : {cleaned_strategy}\n"
        f"Exposition maximale cible par position : {max_position_pct:.1f}%\n"
        f"Inclure des ETF : {'Oui' if include_etfs else 'Non (actions individuelles uniquement)'}\n\n"
        "Agrégats calculés sur les positions détenues :\n"
        f"- Répartition par type d'actif : {type_summary}\n"
        f"- Répartition sectorielle : {sector_summary}\n"
        f"- Répartition géographique : {country_summary}\n"
        f"- Répartition par devise : {currency_summary}\n"
        f"- Concentration Top 3 : {top3_summary}\n\n"
        f"Positions actuellement détenues (poids relatifs uniquement) :\n{held_block}\n\n"
        f"Titres déjà suivis en watchlist :\n{watchlist_block}\n\n"
        f"Symboles STRICTEMENT EXCLUS (déjà détenus ou en watchlist) : {excluded_list}\n\n"
        "Contraintes impératives :\n"
        "- Réponds en français au format JSON strict conforme au schéma : "
        '{"ideas": [{"symbol", "name", "sector", "rationale"}]}.\n'
        "- Propose EXACTEMENT 3 idées distinctes (3 symboles différents).\n"
        f"{anti_concentration_block}"
        f"{etf_rule}"
        "- Exactitude chiffrée : reprends uniquement les poids exacts fournis dans les agrégats et "
        "la liste des positions ci-dessus (ne recalcule et n'estime aucun poids absent), et vérifie "
        "la pondération sectorielle réelle de tout ETF cité via Google Search.\n"
        "- Chaque `symbol` doit être un ticker Yahoo Finance valide en majuscules "
        f"(ex. {symbol_examples}) et ne doit JAMAIS figurer dans la liste des symboles exclus.\n"
        f"- Chaque `name` est {name_desc}, `sector` le secteur ou l'axe de "
        "diversification apporté (géographie, secteur, devise ou facteur).\n"
        f"- Chaque `rationale` explique en français pourquoi le titre diversifie le portefeuille "
        f"et reste cohérent avec la stratégie ({MAX_RATIONALE_LENGTH} caractères maximum).\n"
        "- Utilise Google Search pour vérifier les fondamentaux (ou l'indice/TER/encours pour un ETF) "
        "et l'actualité récente des titres proposés."
    )


def _extract_grounding_sources(response: dict[str, Any]) -> list[str]:
    """Extrait et déduplique les sources web citées dans groundingMetadata."""
    candidates = response.get("candidates")
    if not isinstance(candidates, list) or not candidates or not isinstance(candidates[0], dict):
        return []
    metadata = candidates[0].get("groundingMetadata")
    if not isinstance(metadata, dict):
        return []
    chunks = metadata.get("groundingChunks")
    if not isinstance(chunks, list):
        return []

    sources: list[str] = []
    seen: set[str] = set()
    for chunk in chunks:
        if not isinstance(chunk, dict):
            continue
        web = chunk.get("web")
        if not isinstance(web, dict):
            continue
        raw_uri = web.get("uri")
        if not isinstance(raw_uri, str) or not raw_uri.strip():
            continue
        uri = raw_uri.strip()
        raw_title = web.get("title")
        title = raw_title.strip() if isinstance(raw_title, str) and raw_title.strip() else None
        entry = f"{title} ({uri})" if title else uri
        if entry not in seen:
            seen.add(entry)
            sources.append(entry)
    return sources


def _extract_candidate_text(
    response: dict[str, Any],
    symbol: str,
    secret: str | None = None,
) -> str:
    if "error" in response and response["error"] is not None:
        error_payload = response["error"]
        if isinstance(error_payload, dict) and error_payload.get("message"):
            message = str(error_payload["message"])
        else:
            message = str(error_payload)
        sanitized = sanitize_error_message(message, secret)
        raise EvaluationError(f"Erreur renvoyée par l'API Gemini pour {symbol} : {sanitized}")

    candidates = response.get("candidates")
    if not isinstance(candidates, list) or not candidates or not isinstance(candidates[0], dict):
        prompt_feedback = response.get("promptFeedback")
        block_reason = (
            prompt_feedback.get("blockReason")
            if isinstance(prompt_feedback, dict)
            else None
        )
        if isinstance(block_reason, str) and block_reason:
            raise EvaluationError(
                f"Requête bloquée par l'API Gemini pour {symbol} (blockReason={block_reason})."
            )
        raise EvaluationError(f"Aucun candidat valide renvoyé par l'API Gemini pour {symbol}.")

    candidate = candidates[0]
    finish_reason = candidate.get("finishReason")
    if isinstance(finish_reason, str) and finish_reason and finish_reason != "STOP":
        raise EvaluationError(
            f"Réponse Gemini incomplète ou bloquée pour {symbol} (finishReason={finish_reason})."
        )

    content = candidate.get("content")
    if not isinstance(content, dict):
        raise EvaluationError(f"Contenu absent dans la réponse Gemini pour {symbol}.")

    parts = content.get("parts")
    if not isinstance(parts, list):
        raise EvaluationError(f"Parties de contenu absentes dans la réponse Gemini pour {symbol}.")

    text_chunks: list[str] = []
    for part in parts:
        # Ignore les blocs de réflexion interne éventuellement émis par les modèles Gemini 2.5.
        if not isinstance(part, dict) or part.get("thought") is True:
            continue
        text = part.get("text")
        if isinstance(text, str):
            text_chunks.append(text)

    combined = "".join(text_chunks).strip()
    if not combined:
        raise EvaluationError(f"Texte de réponse vide renvoyé par l'API Gemini pour {symbol}.")
    return combined


class GeminiStockEvaluator(StockEvaluator, StockSuggester, StockAdvisor):
    """Évalue une action et conseille sur le portefeuille via l'API Gemini generateContent."""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        model: str | None = None,
        http_client: HttpJsonClient = http_post_json,
        env_path: Path | None = None,
        api_base_url: str = DEFAULT_GEMINI_API_BASE_URL,
        timeout: int = DEFAULT_TIMEOUT_SECONDS,
        clock: Callable[[], datetime] = _utc_now,
        max_validation_retries: int = DEFAULT_MAX_VALIDATION_RETRIES,
        temperature: float = DEFAULT_TEMPERATURE,
        market_data: MarketDataProvider | None = None,
    ) -> None:
        self._api_key = resolve_gemini_api_key(api_key=api_key, env_path=env_path)
        cleaned_model = resolve_gemini_model(model)
        cleaned_base_url = api_base_url.strip().rstrip("/")
        if not cleaned_base_url:
            raise EvaluationError("L'URL de base de l'API Gemini ne peut pas être vide.")
        if isinstance(timeout, bool) or timeout <= 0:
            raise EvaluationError("Le timeout doit être un entier strictement positif.")
        if isinstance(max_validation_retries, bool) or max_validation_retries < 0:
            raise EvaluationError(
                "max_validation_retries doit être un entier supérieur ou égal à 0."
            )
        if (
            isinstance(temperature, bool)
            or not isinstance(temperature, (int, float))
            or not math.isfinite(temperature)
            or not (0.0 <= temperature <= 2.0)
        ):
            raise EvaluationError(
                "temperature doit être un nombre fini compris entre 0.0 et 2.0."
            )

        self._model = cleaned_model
        self._http_client = http_client
        self._api_base_url = cleaned_base_url
        self._timeout = timeout
        self._clock = clock
        self._max_validation_retries = max_validation_retries
        self._temperature = float(temperature)
        self._market_data = market_data

    def _request_gemini_json(
        self,
        *,
        prompt: str,
        response_schema: dict[str, Any],
        target_label: str,
    ) -> tuple[str, list[str]]:
        """Envoie un prompt structuré à Gemini et retourne le texte candidat et les sources."""
        url = f"{self._api_base_url}/models/{self._model}:generateContent"
        headers = {"x-goog-api-key": self._api_key}
        payload: dict[str, Any] = {
            "contents": [
                {
                    "role": "user",
                    "parts": [{"text": prompt}],
                }
            ],
            "tools": [{"google_search": {}}],
            "generationConfig": {
                "temperature": self._temperature,
                "responseMimeType": "application/json",
                "responseSchema": response_schema,
            },
        }
        try:
            response = self._http_client(url, payload, headers, self._timeout)
        except EvaluationError:
            raise
        except Exception as exc:
            raw_detail = str(exc)
            detail = sanitize_error_message(raw_detail, self._api_key)
            cause = None if self._api_key in raw_detail else exc
            raise EvaluationError(
                f"Erreur lors de l'appel à l'API Gemini pour {target_label} : {detail}"
            ) from cause

        if not isinstance(response, dict):
            raise EvaluationError(
                f"Format de réponse inattendu pour {target_label} : {type(response).__name__}."
            )

        raw_text = _extract_candidate_text(response, target_label, secret=self._api_key)
        sources = _extract_grounding_sources(response)
        if not sources:
            logger.warning(
                "Aucune source Google Search retournée par Gemini pour %s.", target_label
            )
        return raw_text, sources

    def _validate_suggested_ideas(
        self,
        parsed: Any,
        *,
        excluded_symbols: set[str],
    ) -> list[DiversificationIdea]:
        """Valide le lot de 3 propositions contre le schéma, l'unicité, les exclusions et Yahoo Finance."""
        if not isinstance(parsed, dict):
            raise ValueError(f"objet JSON attendu, reçu {type(parsed).__name__}")

        raw_ideas = parsed.get("ideas")
        if not isinstance(raw_ideas, list):
            raise ValueError("champ 'ideas' absent ou non-liste dans la réponse JSON")
        if len(raw_ideas) != 3:
            raise ValueError(
                f"nombre d'idées invalide : {len(raw_ideas)} reçue(s), exactement 3 attendues"
            )

        ideas: list[DiversificationIdea] = []
        seen_symbols: set[str] = set()
        for raw_idea in raw_ideas:
            idea = DiversificationIdea.model_validate(raw_idea)
            if idea.symbol in seen_symbols:
                raise ValueError(f"symbole en doublon dans les propositions : '{idea.symbol}'")
            if idea.symbol in excluded_symbols:
                raise ValueError(
                    f"symbole '{idea.symbol}' déjà présent dans le portefeuille ou la watchlist"
                )
            seen_symbols.add(idea.symbol)
            ideas.append(idea)

        if self._market_data is not None:
            for idea in ideas:
                try:
                    self._market_data.get(idea.symbol)
                except StockNotFoundError as exc:
                    raise ValueError(
                        f"ticker introuvable sur Yahoo Finance : '{idea.symbol}'"
                    ) from exc
                except MarketDataError as exc:
                    logger.warning(
                        "Vérification marché ignorée pour %s (%s).", idea.symbol, exc
                    )

        return ideas

    def suggest_diversification(
        self,
        *,
        held_positions: Sequence[SuggestPositionContext],
        watchlist_positions: Sequence[SuggestPositionContext],
        strategy: str,
        max_position_pct: float,
        include_etfs: bool = True,
    ) -> DiversificationSuggestions:
        """Propose 3 nouvelles idées de diversification sans transmettre de données confidentielles."""
        excluded_symbols = {
            normalize_symbol(position.symbol, field_name="symbol")
            for position in (*held_positions, *watchlist_positions)
        }
        analysis_date = self._clock().date().isoformat()
        base_prompt = _build_suggest_prompt(
            held_positions=held_positions,
            watchlist_positions=watchlist_positions,
            strategy=strategy,
            max_position_pct=max_position_pct,
            excluded_symbols=excluded_symbols,
            include_etfs=include_etfs,
            analysis_date=analysis_date,
        )
        excluded_note = ", ".join(sorted(excluded_symbols)) if excluded_symbols else "aucun"

        last_validation_note: str | None = None
        for attempt in range(self._max_validation_retries + 1):
            prompt = base_prompt
            if last_validation_note is not None:
                prompt = (
                    f"{base_prompt}\n\n"
                    "ATTENTION : ta réponse précédente a échoué à la validation "
                    f"({last_validation_note}). Respecte strictement le schéma JSON "
                    '{"ideas": [{"symbol", "name", "sector", "rationale"}]}, '
                    "fournis exactement 3 symboles Yahoo Finance valides et distincts, "
                    f"et exclus impérativement : {excluded_note}."
                )

            logger.info(
                "Suggestions de diversification Gemini via %s (tentative %d/%d).",
                self._model,
                attempt + 1,
                self._max_validation_retries + 1,
            )
            raw_text, sources = self._request_gemini_json(
                prompt=prompt,
                response_schema=_SUGGEST_RESPONSE_SCHEMA,
                target_label="la suggestion de diversification",
            )

            try:
                parsed = json.loads(raw_text)
            except json.JSONDecodeError as exc:
                if attempt < self._max_validation_retries:
                    last_validation_note = f"JSON invalide : {exc}"
                    logger.warning(
                        "Réponse JSON Gemini invalide pour les suggestions (tentative %d/%d), nouvelle tentative.",
                        attempt + 1,
                        self._max_validation_retries + 1,
                    )
                    continue
                raise EvaluationError(
                    f"Réponse JSON invalide reçue de Gemini pour les suggestions : {exc}"
                ) from exc

            try:
                ideas = self._validate_suggested_ideas(
                    parsed,
                    excluded_symbols=excluded_symbols,
                )
                return DiversificationSuggestions(
                    ideas=ideas,
                    model=self._model,
                    sources=sources,
                )
            except (ValidationError, ValueError) as exc:
                if isinstance(exc, ValidationError):
                    first_err = exc.errors()[0].get("msg", str(exc)) if exc.errors() else str(exc)
                    detail = first_err
                else:
                    detail = str(exc)
                if attempt < self._max_validation_retries:
                    last_validation_note = detail
                    logger.warning(
                        "Suggestions Gemini invalides (tentative %d/%d) : %s — nouvelle tentative.",
                        attempt + 1,
                        self._max_validation_retries + 1,
                        detail,
                    )
                    continue
                raise EvaluationError(
                    f"Suggestions de diversification invalides reçues de Gemini : {detail}."
                ) from exc

        raise EvaluationError("Échec inattendu lors de la génération des suggestions Gemini.")

    def _validate_portfolio_advice(
        self,
        parsed: Any,
        *,
        held_symbols: set[str],
        watchlist_symbols: set[str],
        budget_amount: float | None,
        sources: list[str],
        held_weights: Mapping[str, float | None] | None = None,
    ) -> PortfolioAdvice:
        """Valide le diagnostic et les recommandations contre le portefeuille, le budget et Yahoo Finance."""
        if not isinstance(parsed, dict):
            raise ValueError(f"objet JSON attendu, reçu {type(parsed).__name__}")

        raw_diagnosis = parsed.get("diagnosis")
        if not isinstance(raw_diagnosis, str) or not raw_diagnosis.strip():
            raise ValueError("champ 'diagnosis' absent ou invalide dans la réponse JSON")

        raw_recommendations = parsed.get("recommendations")
        if not isinstance(raw_recommendations, list):
            raise ValueError("champ 'recommendations' absent ou non-liste dans la réponse JSON")
        if not (3 <= len(raw_recommendations) <= 5):
            raise ValueError(
                f"nombre de recommandations invalide : {len(raw_recommendations)} reçue(s), "
                "entre 3 et 5 attendues"
            )

        items: list[PortfolioAdviceItem] = []
        seen_symbols: set[str] = set()
        for raw_item in raw_recommendations:
            item = PortfolioAdviceItem.model_validate(raw_item)
            if item.symbol in seen_symbols:
                raise ValueError(f"symbole en doublon dans les recommandations : '{item.symbol}'")

            if item.action in ("RENFORCER", "ALLEGER", "VENDRE"):
                if item.symbol not in held_symbols:
                    raise ValueError(
                        f"action {item.action} invalide pour '{item.symbol}' : "
                        "titre absent des positions détenues"
                    )
            elif item.action == "INITIER":
                if item.symbol in held_symbols:
                    raise ValueError(
                        f"action INITIER invalide pour '{item.symbol}' : "
                        "titre déjà détenu en portefeuille"
                    )
            elif item.action == "DIVERSIFIER":
                if item.symbol in held_symbols or item.symbol in watchlist_symbols:
                    raise ValueError(
                        f"action DIVERSIFIER invalide pour '{item.symbol}' : "
                        "titre déjà présent dans le portefeuille ou la watchlist"
                    )

            seen_symbols.add(item.symbol)
            items.append(item)

        if budget_amount is not None:
            buy_indices: list[int] = []
            for idx, item in enumerate(items):
                if item.action in ADVISE_BUY_ACTIONS:
                    if item.allocation_pct is None or item.allocation_pct <= 0:
                        raise ValueError(
                            f"la ligne d'achat '{item.symbol}' ({item.action}) doit avoir "
                            "un allocation_pct strictement positif"
                        )
                    buy_indices.append(idx)
                elif item.allocation_pct is not None and item.allocation_pct != 0.0:
                    raise ValueError(
                        f"la ligne '{item.symbol}' ({item.action}) ne doit pas recevoir "
                        "d'allocation budgétaire"
                    )

            if not buy_indices:
                raise ValueError(
                    "au moins une recommandation d'achat (RENFORCER, INITIER, DIVERSIFIER) "
                    "est requise en mode budget"
                )

            total = sum(items[idx].allocation_pct or 0.0 for idx in buy_indices)
            if abs(total - 100.0) > 0.5:
                raise ValueError(
                    f"somme des allocation_pct d'achat ({total:.2f}%) trop éloignée de 100%"
                )

            if abs(total - 100.0) > 1e-9:
                # Normalisation déterministe à 100 % exact pour absorber les écarts d'arrondi Gemini.
                scale = 100.0 / total
                running_sum = 0.0
                for pos_in_buys, idx in enumerate(buy_indices):
                    if pos_in_buys < len(buy_indices) - 1:
                        normalized_pct = round((items[idx].allocation_pct or 0.0) * scale, 2)
                        running_sum += normalized_pct
                    else:
                        normalized_pct = round(100.0 - running_sum, 2)
                    items[idx] = items[idx].model_copy(
                        update={"allocation_pct": normalized_pct}
                    )
        else:
            for item in items:
                if item.target_weight_pct is None:
                    raise ValueError(
                        f"la recommandation '{item.symbol}' ({item.action}) doit renseigner "
                        "target_weight_pct en mode sans budget"
                    )
                current_weight = held_weights.get(item.symbol) if held_weights is not None else None
                if item.action == "VENDRE":
                    if item.target_weight_pct != 0.0:
                        raise ValueError(
                            f"action VENDRE pour '{item.symbol}' doit avoir target_weight_pct égal à 0.0 "
                            f"(reçu : {item.target_weight_pct})"
                        )
                elif item.action == "ALLEGER":
                    if item.target_weight_pct <= 0.0:
                        raise ValueError(
                            f"action ALLEGER pour '{item.symbol}' doit avoir target_weight_pct "
                            f"strictement positif (reçu : {item.target_weight_pct}) ; utiliser VENDRE pour 0.0"
                        )
                    if current_weight is not None and item.target_weight_pct >= current_weight:
                        raise ValueError(
                            f"action ALLEGER pour '{item.symbol}' doit avoir target_weight_pct "
                            f"({item.target_weight_pct}%) strictement inférieur au poids actuel ({current_weight:.2f}%)"
                        )
                elif item.action == "RENFORCER":
                    if item.target_weight_pct <= 0.0:
                        raise ValueError(
                            f"action RENFORCER pour '{item.symbol}' doit avoir target_weight_pct "
                            "strictement positif"
                        )
                    if current_weight is not None and item.target_weight_pct <= current_weight:
                        raise ValueError(
                            f"action RENFORCER pour '{item.symbol}' doit avoir target_weight_pct "
                            f"({item.target_weight_pct}%) strictement supérieur au poids actuel ({current_weight:.2f}%)"
                        )
                elif item.action in ("INITIER", "DIVERSIFIER"):
                    if item.target_weight_pct <= 0.0:
                        raise ValueError(
                            f"action {item.action} pour '{item.symbol}' doit avoir target_weight_pct "
                            "strictement positif"
                        )

        if self._market_data is not None:
            known_symbols = held_symbols | watchlist_symbols
            for item in items:
                if item.symbol in known_symbols:
                    continue
                try:
                    self._market_data.get(item.symbol)
                except StockNotFoundError as exc:
                    raise ValueError(
                        f"ticker introuvable sur Yahoo Finance : '{item.symbol}'"
                    ) from exc
                except MarketDataError as exc:
                    logger.warning(
                        "Vérification marché ignorée pour %s (%s).", item.symbol, exc
                    )

        return PortfolioAdvice(
            diagnosis=raw_diagnosis,
            recommendations=items,
            budget_amount=budget_amount,
            model=self._model,
            sources=sources,
        )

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
    ) -> PortfolioAdvice:
        """Analyse le portefeuille et propose 3 à 5 actions concrètes sans fuiter de données absolues."""
        if budget_amount is not None:
            if (
                isinstance(budget_amount, bool)
                or not isinstance(budget_amount, (int, float))
                or not math.isfinite(budget_amount)
                or budget_amount <= 0
            ):
                raise EvaluationError(
                    "budget_amount doit être un nombre fini strictement positif."
                )
            budget_amount = float(budget_amount)

        held_weights: dict[str, float | None] = {
            normalize_symbol(position.symbol, field_name="symbol"): position.weight_pct
            for position in held_positions
        }
        held_symbols = set(held_weights)
        watchlist_symbols = {
            normalize_symbol(position.symbol, field_name="symbol")
            for position in watchlist_positions
        }
        analysis_date = self._clock().date().isoformat()
        base_prompt = _build_advise_prompt(
            held_positions=held_positions,
            watchlist_positions=watchlist_positions,
            strategy=strategy,
            max_position_pct=max_position_pct,
            has_budget=budget_amount is not None,
            include_etfs=include_etfs,
            account_type=account_type,
            analysis_date=analysis_date,
        )

        last_validation_note: str | None = None
        for attempt in range(self._max_validation_retries + 1):
            prompt = base_prompt
            if last_validation_note is not None:
                budget_reminder = (
                    " En mode budget, la somme des allocation_pct sur les lignes d'achat "
                    "(RENFORCER, INITIER, DIVERSIFIER) doit valoir 100.0 et ALLEGER/VENDRE doit valoir 0 ou null."
                    if budget_amount is not None
                    else (
                        " En mode sans budget, chaque recommandation doit fournir target_weight_pct "
                        "(0.0 pour VENDRE, 0 < cible < poids actuel pour ALLEGER, "
                        "cible > poids actuel pour RENFORCER, cible > 0 pour INITIER/DIVERSIFIER)."
                    )
                )
                prompt = (
                    f"{base_prompt}\n\n"
                    "ATTENTION : ta réponse précédente a échoué à la validation "
                    f"({last_validation_note}). Respecte strictement le schéma JSON, "
                    "la cohérence entre chaque action et les listes détenues/watchlist, "
                    f"l'absence de doublons et les longueurs maximales.{budget_reminder}"
                )

            logger.info(
                "Conseil portefeuille Gemini via %s (tentative %d/%d).",
                self._model,
                attempt + 1,
                self._max_validation_retries + 1,
            )
            raw_text, sources = self._request_gemini_json(
                prompt=prompt,
                response_schema=_ADVISE_RESPONSE_SCHEMA,
                target_label="le conseil portefeuille",
            )

            try:
                parsed = json.loads(raw_text)
            except json.JSONDecodeError as exc:
                if attempt < self._max_validation_retries:
                    last_validation_note = f"JSON invalide : {exc}"
                    logger.warning(
                        "Réponse JSON Gemini invalide pour advise (tentative %d/%d), nouvelle tentative.",
                        attempt + 1,
                        self._max_validation_retries + 1,
                    )
                    continue
                raise EvaluationError(
                    f"Réponse JSON invalide reçue de Gemini pour le conseil portefeuille : {exc}"
                ) from exc

            try:
                return self._validate_portfolio_advice(
                    parsed,
                    held_symbols=held_symbols,
                    watchlist_symbols=watchlist_symbols,
                    budget_amount=budget_amount,
                    sources=sources,
                    held_weights=held_weights,
                )
            except (ValidationError, ValueError) as exc:
                if isinstance(exc, ValidationError):
                    first_err = exc.errors()[0].get("msg", str(exc)) if exc.errors() else str(exc)
                    detail = first_err
                else:
                    detail = str(exc)
                if attempt < self._max_validation_retries:
                    last_validation_note = detail
                    logger.warning(
                        "Conseil portefeuille Gemini invalide (tentative %d/%d) : %s — nouvelle tentative.",
                        attempt + 1,
                        self._max_validation_retries + 1,
                        detail,
                    )
                    continue
                raise EvaluationError(
                    f"Conseil portefeuille invalide reçu de Gemini : {detail}."
                ) from exc

        raise EvaluationError("Échec inattendu lors de la génération du conseil portefeuille Gemini.")

    def evaluate(
        self,
        stock: StockData,
        *,
        portfolio_context: str | None = None,
    ) -> StockEvaluation:
        url = f"{self._api_base_url}/models/{self._model}:generateContent"
        headers = {"x-goog-api-key": self._api_key}
        analysis_date = self._clock().date().isoformat()
        base_prompt = _build_evaluation_prompt(
            stock,
            analysis_date=analysis_date,
            portfolio_context=portfolio_context,
        )

        last_validation_note: str | None = None
        for attempt in range(self._max_validation_retries + 1):
            prompt = base_prompt
            if last_validation_note is not None:
                prompt = (
                    f"{base_prompt}\n\n"
                    "ATTENTION : ta réponse précédente a échoué à la validation "
                    f"({last_validation_note}). Respecte strictement le schéma JSON, "
                    "la somme exacte score == breakdown.fundamentals + breakdown.valuation "
                    "+ breakdown.catalysts_news + breakdown.risks_news (chacun entre 0 et 25) et "
                    "la correspondance exacte 0-39 => VENDRE, 40-69 => CONSERVER, 70-100 => ACHAT."
                )

            payload: dict[str, Any] = {
                "contents": [
                    {
                        "role": "user",
                        "parts": [{"text": prompt}],
                    }
                ],
                "tools": [{"google_search": {}}],
                "generationConfig": {
                    "temperature": self._temperature,
                    "responseMimeType": "application/json",
                    "responseSchema": _EVALUATION_RESPONSE_SCHEMA,
                },
            }

            logger.info(
                "Évaluation Gemini de %s via %s (tentative %d/%d).",
                stock.symbol,
                self._model,
                attempt + 1,
                self._max_validation_retries + 1,
            )
            try:
                response = self._http_client(url, payload, headers, self._timeout)
            except EvaluationError:
                raise
            except Exception as exc:
                raw_detail = str(exc)
                detail = sanitize_error_message(raw_detail, self._api_key)
                cause = None if self._api_key in raw_detail else exc
                raise EvaluationError(
                    f"Erreur lors de l'appel à l'API Gemini pour {stock.symbol} : {detail}"
                ) from cause

            if not isinstance(response, dict):
                raise EvaluationError(
                    f"Format de réponse inattendu pour {stock.symbol} : {type(response).__name__}."
                )

            raw_text = _extract_candidate_text(response, stock.symbol, secret=self._api_key)
            sources = _extract_grounding_sources(response)
            if not sources:
                logger.warning(
                    "Aucune source Google Search retournée par Gemini pour %s.", stock.symbol
                )

            try:
                parsed = json.loads(raw_text)
            except json.JSONDecodeError as exc:
                if attempt < self._max_validation_retries:
                    last_validation_note = f"JSON invalide : {exc}"
                    logger.warning(
                        "Réponse JSON Gemini invalide pour %s (tentative %d/%d), nouvelle tentative.",
                        stock.symbol,
                        attempt + 1,
                        self._max_validation_retries + 1,
                    )
                    continue
                raise EvaluationError(
                    f"Réponse JSON invalide reçue de Gemini pour {stock.symbol} : {exc}"
                ) from exc

            if not isinstance(parsed, dict):
                if attempt < self._max_validation_retries:
                    last_validation_note = f"objet JSON attendu, reçu {type(parsed).__name__}"
                    logger.warning(
                        "Réponse JSON Gemini non-objet pour %s (tentative %d/%d), nouvelle tentative.",
                        stock.symbol,
                        attempt + 1,
                        self._max_validation_retries + 1,
                    )
                    continue
                raise EvaluationError(
                    f"La réponse JSON de Gemini pour {stock.symbol} doit être un objet."
                )

            raw_breakdown = parsed.get("breakdown")
            if not isinstance(raw_breakdown, dict):
                detail = "champ 'breakdown' absent ou non-objet dans la réponse JSON"
                if attempt < self._max_validation_retries:
                    last_validation_note = detail
                    logger.warning(
                        "Évaluation Gemini invalide/incohérente pour %s (tentative %d/%d) : %s — nouvelle tentative.",
                        stock.symbol,
                        attempt + 1,
                        self._max_validation_retries + 1,
                        detail,
                    )
                    continue
                raise EvaluationError(
                    f"Évaluation invalide reçue de Gemini pour {stock.symbol} : {detail}."
                )

            try:
                breakdown = EvaluationBreakdown.model_validate(raw_breakdown)
            except ValidationError as exc:
                if attempt < self._max_validation_retries:
                    first_err = exc.errors()[0].get("msg", str(exc)) if exc.errors() else str(exc)
                    last_validation_note = f"breakdown invalide : {first_err}"
                    logger.warning(
                        "Évaluation Gemini invalide/incohérente pour %s (tentative %d/%d) : %s — nouvelle tentative.",
                        stock.symbol,
                        attempt + 1,
                        self._max_validation_retries + 1,
                        last_validation_note,
                    )
                    continue
                raise EvaluationError(
                    f"Évaluation invalide reçue de Gemini pour {stock.symbol} : {exc}"
                ) from exc

            computed_score = (
                breakdown.fundamentals
                + breakdown.valuation
                + breakdown.catalysts_news
                + breakdown.risks_news
            )
            raw_score = parsed.get("score")
            if isinstance(raw_score, bool) or not isinstance(raw_score, int) or raw_score != computed_score:
                detail = (
                    f"score ({raw_score!r}) incohérent avec la somme du breakdown ({computed_score})"
                )
                if attempt < self._max_validation_retries:
                    last_validation_note = detail
                    logger.warning(
                        "Évaluation Gemini invalide/incohérente pour %s (tentative %d/%d) : %s — nouvelle tentative.",
                        stock.symbol,
                        attempt + 1,
                        self._max_validation_retries + 1,
                        detail,
                    )
                    continue
                raise EvaluationError(
                    f"Évaluation invalide reçue de Gemini pour {stock.symbol} : {detail}."
                )

            expected_verdict = expected_verdict_for_score(computed_score)
            if parsed.get("verdict") != expected_verdict:
                detail = (
                    f"verdict {parsed.get('verdict')!r} incohérent avec le score {computed_score} "
                    f"(attendu : '{expected_verdict}')"
                )
                if attempt < self._max_validation_retries:
                    last_validation_note = detail
                    logger.warning(
                        "Évaluation Gemini invalide/incohérente pour %s (tentative %d/%d) : %s — nouvelle tentative.",
                        stock.symbol,
                        attempt + 1,
                        self._max_validation_retries + 1,
                        detail,
                    )
                    continue
                raise EvaluationError(
                    f"Évaluation invalide reçue de Gemini pour {stock.symbol} : {detail}."
                )

            evaluation_data: dict[str, Any] = {
                **parsed,
                "score": computed_score,
                "breakdown": breakdown,
                "symbol": stock.symbol,
                "model": self._model,
                "sources": sources,
            }
            try:
                return StockEvaluation.model_validate(evaluation_data)
            except ValidationError as exc:
                if attempt < self._max_validation_retries:
                    first_err = exc.errors()[0].get("msg", str(exc)) if exc.errors() else str(exc)
                    last_validation_note = first_err
                    logger.warning(
                        "Évaluation Gemini invalide/incohérente pour %s (tentative %d/%d) : %s — nouvelle tentative.",
                        stock.symbol,
                        attempt + 1,
                        self._max_validation_retries + 1,
                        first_err,
                    )
                    continue
                raise EvaluationError(
                    f"Évaluation invalide reçue de Gemini pour {stock.symbol} : {exc}"
                ) from exc

        raise EvaluationError(f"Échec inattendu lors de l'évaluation Gemini pour {stock.symbol}.")
