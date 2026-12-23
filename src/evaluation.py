"""Call scores: strict parsing of the ``evaluation`` preset's answer and the summary.

The methodology (criteria, maxima, prompt) is private and lives in the config; this
module only knows the answer's shape: a leading YAML block with the scores, then the
analysis, ending in a "Главный совет" heading.
"""
from __future__ import annotations

import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path

import yaml

logger = logging.getLogger(__name__)

PRESET = "evaluation"

# The model often drops the fence: a bare block then ends at a blank line or a heading.
_YAML_BLOCK_RE = re.compile(
    r"\A\s*(?:```(?:ya?ml)?[ \t]*\n(.*?)\n```|(scored:.*?)(?=\n[ \t]*\n|\n#|\Z))", re.DOTALL
)
_ADVICE_RE = re.compile(r"^#{1,6}[ \t]*Главный совет[ \t:]*$", re.MULTILINE)
_DAY_RE = re.compile(r"\d{4}-\d\d-\d\d")


@dataclass(frozen=True)
class Criterion:
    key: str
    title: str
    max: int


def parse_criteria(raw: object) -> tuple[Criterion, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ValueError("evaluation.criteria must be a list of {key, title, max}")
    criteria = []
    for entry in raw:
        entry = entry if isinstance(entry, dict) else {}
        key, maximum = str(entry.get("key") or "").strip(), entry.get("max")
        if not key or type(maximum) is not int or maximum < 1:
            raise ValueError(f"evaluation.criteria needs a key and a positive max: {entry!r}")
        criteria.append(Criterion(key, str(entry.get("title") or key), maximum))
    if len({c.key for c in criteria}) != len(criteria):
        raise ValueError("evaluation.criteria keys must be unique")
    return tuple(criteria)


def parse_scores(text: str, criteria: Sequence[Criterion]) -> dict[str, int] | None:
    """Scores by key, or ``None`` for a call marked as not to be scored.

    Raises ``ValueError`` on anything else: nothing is guessed or filled in.
    """
    block = _YAML_BLOCK_RE.match(text)
    try:
        data = yaml.safe_load(block[1] or block[2]) if block else None
    except yaml.YAMLError:
        data = None
    if not isinstance(data, dict):
        raise ValueError("no YAML block at the start of the answer")
    if data.get("scored") is False:
        return None
    scores = data.get("scores")
    if not isinstance(scores, dict) or set(scores) != {c.key for c in criteria}:
        raise ValueError("score keys differ from the configured criteria")
    for c in criteria:
        if type(scores[c.key]) is not int or not 0 <= scores[c.key] <= c.max:
            raise ValueError(f"score {c.key} is not an integer from 0 to {c.max}")
    return scores


def scores_or_none(
    text: str, criteria: Sequence[Criterion], file_id: str
) -> dict[str, int] | None:
    """``parse_scores`` that logs a malformed answer instead of raising."""
    if not text.strip() or not criteria:
        return None
    try:
        return parse_scores(text, criteria)
    except ValueError as exc:
        logger.warning("Evaluation left unscored [file_id=%s]: %s", file_id, exc)
        return None


def comment_section(text: str, criteria: Sequence[Criterion], file_id: str) -> str:
    """The short Markdown block for the CRM comment: totals and advice, no quotes."""
    scores = scores_or_none(text, criteria, file_id)
    if scores is None:
        return ""
    lines = [
        f"## Оценка созвона: {sum(scores.values())} из {sum(c.max for c in criteria)}",
        *(f"- {c.title}: {scores[c.key]}/{c.max}" for c in criteria),
    ]
    advice = _ADVICE_RE.split(text)
    if len(advice) > 1 and advice[-1].strip():
        lines += ["", f"**Главный совет:** {advice[-1].strip()}"]
    return "\n".join(lines)


def _day(value: object) -> date | None:
    found = _DAY_RE.search(str(value or "").replace("/", "-"))
    try:
        return date.fromisoformat(found[0]) if found else None
    except ValueError:  # an impossible date such as 2026-99-99
        return None


def summary(
    results_dir: Path,
    since: date,
    until: date,
    *,
    criteria: Sequence[Criterion],
    suffix: str,
    internal_tags: Sequence[str],
    non_lead_tasks: set[str],
    folder_names: dict[str, str],
) -> str:
    """Markdown report over the ``.meta.yml`` files of a period. No client data."""
    rows: dict[str, dict] = {}
    scored: dict[str, dict[str, int]] = {}
    documents: list[tuple[Path, dict]] = []
    for path in sorted(results_dir.glob("*.meta.yml")):
        try:
            meta = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (yaml.YAMLError, ValueError) as exc:
            # No file name in the log: it carries the client's name.
            logger.warning("Skipped an unreadable .meta.yml: %s", type(exc).__name__)
            continue
        if isinstance(meta, dict):
            documents.append((path, meta))
    # Oldest first, so the latest processing of a recording wins.
    documents.sort(key=lambda d: str(d[1].get("processed_at") or ""))
    for path, meta in documents:
        day = _day(meta.get("date")) or _day(meta.get("source_name"))
        if day is None:
            logger.warning("Skipped a call with no date [file_id=%s]", meta.get("video_id"))
            continue
        if not since <= day <= until:
            continue
        key = str(meta.get("video_id") or path.name)
        tags = meta.get("tags") or []
        if isinstance(tags, str):
            tags = [tag.strip() for tag in tags.split(",")]
        rows[key] = {**meta, "tags": tags}
        answer = path.with_name(path.name.removesuffix(".meta.yml") + suffix)
        if answer.exists():
            scores = scores_or_none(answer.read_text(encoding="utf-8"), criteria, key)
            if scores is not None:
                scored[key] = scores

    def is_client(key: str) -> bool:
        return not set(rows[key]["tags"]) & set(internal_tags)

    def is_lead(key: str) -> bool:
        task = str(rows[key].get("planfix_task_id") or "")
        return bool(task) and task not in non_lead_tasks

    def stats(keys: list[str]) -> tuple[list[str], list[str]]:
        client = [k for k in keys if is_client(k)]
        leads = [k for k in client if is_lead(k)]
        return client, leads

    def mean(keys: list[str], value) -> str:
        return f"{sum(map(value, keys)) / len(keys):.1f}" if keys else "-"

    client, leads = stats(list(rows))
    share = f" ({len(leads) / len(client):.0%})" if client else ""
    managers: dict[str, list[str]] = {}
    for key, meta in rows.items():
        # By folder email, so a renamed employee stays one person.
        email = str(meta.get("manager_email") or "").lower()
        name = folder_names.get(email) or str(meta.get("manager") or "?")
        managers.setdefault(name, []).append(key)
    names = sorted(managers, key=lambda n: -len(managers[n]))
    evaluated = {n: [k for k in stats(managers[n])[0] if k in scored] for n in names}
    lines = [
        f"# Сводка созвонов {since} - {until}",
        "",
        f"- Созвонов всего: {len(rows)}",
        f"- Внутренних: {len(rows) - len(client)}",
        f"- С клиентом: {len(client)}",
        f"- Дошло до лида: {len(leads)}{share}",
        f"- Оценено: {sum(map(len, evaluated.values()))}",
        "",
        "## По менеджерам",
        "",
        "| Менеджер | Всего | С клиентом | До лида | Оценено | Средний итог |",
        "|---|---|---|---|---|---|",
    ]
    for n in names:
        n_client, n_leads = stats(managers[n])
        total = mean(evaluated[n], lambda k: sum(scored[k].values()))
        lines.append(
            f"| {n} | {len(managers[n])} | {len(n_client)} | {len(n_leads)} "
            f"| {len(evaluated[n])} | {total} |"
        )
    shown = [n for n in names if evaluated[n]]
    if shown:
        heads = " | ".join(f"{n} (n={len(evaluated[n])})" for n in shown)
        lines += [
            "",
            "## Средние по критериям",
            "",
            f"| Критерий (макс.) | {heads} |",
            "|---" * (len(shown) + 1) + "|",
        ]
        for c in criteria:
            values = " | ".join(mean(evaluated[n], lambda k: scored[k][c.key]) for n in shown)
            lines.append(f"| {c.title} ({c.max}) | {values} |")
    return "\n".join(lines) + "\n"
