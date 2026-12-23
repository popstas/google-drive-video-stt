"""Preset model for the config-defined OpenAI post-processing DAG.

A preset is one LLM pass with its own instructions. It feeds on the concatenated
outputs of its dependency presets (or the raw transcript when it has none) and
writes its own sibling artifact. Code ships built-in presets (at least
``keypoints``); ``data/config.yml`` presets merge over them field-by-field and can
disable a built-in with ``enabled: false``. This module owns the model, the
built-in registry, the merge, and DAG validation; ``config.py`` wires them in and
``preset_pipeline.py`` (a later task) executes the graph.
"""

from __future__ import annotations

import importlib.resources as resources
from collections.abc import Iterable, Mapping
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path

# Packaged prompt assets ship as real package data under ``src/assets/prompts/`` so
# ``importlib.resources`` resolves them identically in editable, wheel, and
# ``uv tool install`` layouts (and the Dockerfile's ``COPY src ./src`` ships them
# automatically). ``load_packaged_prompt`` reads a prompt by file name from that
# package, with a single ``Path(__file__)``-relative fallback for odd source runs
# where ``importlib.resources`` can't see the package data.
_PACKAGED_PROMPTS_PACKAGE = "src.assets.prompts"
_SRC_PROMPTS_DIR = Path(__file__).resolve().parent / "assets" / "prompts"

# Accepted ``reasoning_effort`` values, globally and per preset. Unset (empty or
# absent) is the fourth state and the default: the request omits the parameter
# entirely, so the model picks its own effort and pre-existing configs keep
# producing byte-identical API calls.
REASONING_EFFORTS = ("low", "medium", "high")

# Prompt assets shipped with the package. ``config init`` copies these beside a
# generated config so the default chain
# (transcript-cleanup -> keypoints + meta) works out of the box and extra
# presets are one edit away.
PACKAGED_PROMPT_ASSETS: tuple[str, ...] = (
    "keypoints.md",
    "transcript-cleanup.md",
    "action-items.md",
    "meta.md",
)


def load_packaged_prompt(name: str) -> str:
    """Return the text of a packaged prompt asset by file name (e.g. ``keypoints.md``).

    Reads the asset from the ``src.assets.prompts`` package via
    ``importlib.resources`` (works editable, wheel, and ``uv tool install``), with a
    single ``Path(__file__)``-relative fallback to ``src/assets/prompts`` for source
    runs where ``importlib.resources`` can't see the package data. Raises
    ``ValueError`` if the asset cannot be found or is empty.
    """
    try:
        resource = resources.files(_PACKAGED_PROMPTS_PACKAGE).joinpath(name)
        if resource.is_file():
            text = resource.read_text(encoding="utf-8")
            if text.strip():
                return text
    except (ModuleNotFoundError, FileNotFoundError, OSError):
        pass

    src_path = _SRC_PROMPTS_DIR / name
    if src_path.is_file():
        text = src_path.read_text(encoding="utf-8")
        if text.strip():
            return text

    raise ValueError(f"packaged prompt asset {name!r} is missing or empty")


# Built-in `keypoints` preset prompt: take a speaker-named transcript of a
# recorded conversation and produce a concise Keypoints summary
# (Задачи / Тезисы / Открытые вопросы) grounded strictly in the transcript, in
# plain Markdown without vault-style wikilinks. The text is owned by the packaged
# asset ``src/assets/prompts/keypoints.md``; ``openai_pipeline`` imports this str.
INSTRUCTIONS = load_packaged_prompt("keypoints.md")

# Built-in `meta` preset prompt: describe the conversation with the fields
# declared in `meta.entities` (the built-in four when a config omits the key),
# returned as a YAML frontmatter block so `meta.parse_meta` can read it back into
# structured fields for the completion webhook. The `{{entities}}` placeholder in
# the asset is rendered from `Config.meta_entities` at load time (`config.py`).
META_INSTRUCTIONS = load_packaged_prompt("meta.md")


# Placeholders an operator may put in a preset prompt to say where the people in the
# call belong. Unlike ``{{entities}}``, which is configuration and is rendered once
# when the config loads, these are *this call* and are rendered as the prompt is
# sent. Confusing the two would put one call's participants into every later call's
# prompt.
PARTICIPANTS_PLACEHOLDER = "{{participants}}"
SPEAKERS_PLACEHOLDER = "{{participants-speakers}}"


def wants_participants(text: str) -> bool:
    """Whether this prompt asks for the people in the call at all."""
    return PARTICIPANTS_PLACEHOLDER in text or SPEAKERS_PLACEHOLDER in text


def wants_speakers(text: str) -> bool:
    """Whether this prompt asks specifically who spoke, which costs two requests."""
    return SPEAKERS_PLACEHOLDER in text


def render_participants(
    text: str,
    participants: Sequence[str] | None,
    speakers: Sequence[str] | None,
) -> str:
    """Put the call's people where the prompt asked for them.

    A placeholder with nothing to say leaves no trace: the whole line goes, rather
    than a heading followed by emptiness. "Participants:" with nothing after it is
    worse than silence -- it tells the model there were none.

    ``None`` and an empty list are the same here on purpose. Whether nobody spoke or
    nobody could find out, the prompt has nothing truthful to say either way, and the
    only honest rendering of that is to say nothing.
    """
    for placeholder, names in (
        (PARTICIPANTS_PLACEHOLDER, participants),
        (SPEAKERS_PLACEHOLDER, speakers),
    ):
        if placeholder not in text:
            continue
        written = ", ".join(name for name in (names or []) if name)
        if written:
            text = text.replace(placeholder, written)
        else:
            text = "\n".join(
                line for line in text.splitlines() if placeholder not in line
            )
    return text


def default_artifact_suffix(name: str) -> str:
    """Derive the default sibling-artifact suffix for a preset (``.<name>.md``)."""
    return f".{name}.md"


@dataclass(frozen=True)
class Preset:
    """One named LLM pass in the post-processing DAG.

    ``model``/``batch`` of ``None`` fall back to the global ``openai`` defaults at
    execution time. An empty ``artifact_suffix`` is derived from ``name``.
    """

    name: str
    instructions: str
    depends_on: tuple[str, ...] = ()
    model: str | None = None
    # ``None`` inherits the global ``openai.reasoning_effort`` at execution time,
    # which itself defaults to empty — meaning the request omits the parameter and
    # the model applies its own default effort.
    reasoning_effort: str | None = None
    batch: bool | None = None
    # ``None`` inherits the global ``openai.batch_wait`` default at execution time;
    # an explicit bool overrides it per preset.
    batch_wait: bool | None = None
    artifact_suffix: str = ""
    enabled: bool = True
    prompt_file: str | None = None
    # An optional preset never holds a recording back: its failure is a warning,
    # and a missing artifact alone does not make the recording pending.
    optional: bool = False

    def __post_init__(self) -> None:
        if not self.name:
            raise ValueError("preset name must be non-empty")
        if not self.artifact_suffix:
            object.__setattr__(
                self, "artifact_suffix", default_artifact_suffix(self.name)
            )


# Code-shipped presets. Config presets merge over these by name.
#
# Neither built-in declares `depends_on`: `transcript-cleanup` lives in the config,
# not in code, so a hardcoded dependency here would make `validate_dag` reject
# every config that omits it. The generated config wires the chain instead (see
# `_default_config_dict`).
BUILTIN_PRESETS: tuple[Preset, ...] = (
    Preset(
        name="keypoints",
        instructions=INSTRUCTIONS,
        artifact_suffix=".keypoints.md",
        prompt_file="keypoints.md",
    ),
    # Opt-in, unlike `keypoints`: a built-in that defaults to enabled is silently
    # added to every config that predates it, which for `meta` means an STT-only
    # deployment suddenly trips the "openai.api_key is required" gate, and a config
    # that never wired `depends_on` feeds it the raw diarized transcript instead of
    # the cleaned one. `_default_config_dict` writes `enabled: true` with the
    # dependency, so a generated config still runs it.
    Preset(
        name="meta",
        instructions=META_INSTRUCTIONS,
        artifact_suffix=".meta.md",
        prompt_file="meta.md",
        enabled=False,
    ),
)


def _as_str(value: object) -> str:
    if value is None:
        return ""
    return str(value)


def _opt_str(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def parse_reasoning_effort(value: object, *, source: str) -> str | None:
    """Normalize a ``reasoning_effort`` value, or ``None`` when unset.

    Lives here rather than in ``config`` because both the global
    ``openai.reasoning_effort`` and the per-preset override must accept exactly the
    same vocabulary, and ``presets`` is the leaf module of the two.
    """
    if value is None:
        return None
    effort = str(value).strip().lower()
    if not effort:
        return None
    if effort not in REASONING_EFFORTS:
        raise ValueError(
            f"{source} reasoning_effort must be one of {REASONING_EFFORTS!r}, "
            f"got: {value!r}"
        )
    return effort


def _opt_bool(value: object) -> bool | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    raise ValueError(f"Expected boolean value, got: {value!r}")


def _bool(value: object, *, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    raise ValueError(f"Expected boolean value, got: {value!r}")


def _depends_on(value: object) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        items = [value]
    elif isinstance(value, (list, tuple)):
        items = list(value)
    else:
        raise ValueError(f"depends_on must be a list of preset names, got: {value!r}")
    return tuple(str(item).strip() for item in items if str(item).strip())


def _build_preset(name: str, raw: Mapping, base: Preset | None) -> Preset:
    """Create a Preset from raw config fields, overriding ``base`` when present."""
    if base is None:
        instructions = _as_str(raw.get("instructions"))
        prompt_file = _opt_str(raw.get("prompt_file"))
        # Resolution priority is instructions > prompt_file > error: a preset may
        # carry its prompt inline or point at a prompt file (resolved to text in
        # config.py), but providing neither is a config error.
        if not instructions.strip() and prompt_file is None:
            raise ValueError(
                f"preset {name!r} is not a built-in and must define instructions "
                f"or prompt_file"
            )
        suffix = _as_str(raw.get("artifact_suffix")).strip()
        return Preset(
            name=name,
            instructions=instructions,
            depends_on=_depends_on(raw.get("depends_on")),
            model=_opt_str(raw.get("model")),
            reasoning_effort=parse_reasoning_effort(
                raw.get("reasoning_effort"), source=f"preset {name!r}:"
            ),
            batch=_opt_bool(raw.get("batch")),
            batch_wait=_opt_bool(raw.get("batch_wait")),
            artifact_suffix=suffix or default_artifact_suffix(name),
            enabled=_bool(raw.get("enabled"), default=True),
            prompt_file=prompt_file,
            optional=_bool(raw.get("optional"), default=False),
        )

    overrides: dict[str, object] = {}
    if "instructions" in raw:
        overrides["instructions"] = _as_str(raw.get("instructions"))
    if "prompt_file" in raw:
        prompt_file_value = _opt_str(raw.get("prompt_file"))
        overrides["prompt_file"] = prompt_file_value
        # An explicit prompt_file must win over an inherited built-in `instructions`
        # (otherwise the instructions > prompt_file priority would silently ignore
        # the user's file). Clear the inherited text so config.py resolves the file.
        if prompt_file_value is not None and "instructions" not in raw:
            overrides["instructions"] = ""
    if "optional" in raw:
        overrides["optional"] = _bool(raw.get("optional"), default=False)
    if "depends_on" in raw:
        overrides["depends_on"] = _depends_on(raw.get("depends_on"))
    if "model" in raw:
        overrides["model"] = _opt_str(raw.get("model"))
    if "reasoning_effort" in raw:
        overrides["reasoning_effort"] = parse_reasoning_effort(
            raw.get("reasoning_effort"), source=f"preset {name!r}:"
        )
    if "batch" in raw:
        overrides["batch"] = _opt_bool(raw.get("batch"))
    if "batch_wait" in raw:
        overrides["batch_wait"] = _opt_bool(raw.get("batch_wait"))
    if "artifact_suffix" in raw:
        suffix = _as_str(raw.get("artifact_suffix")).strip()
        overrides["artifact_suffix"] = suffix or default_artifact_suffix(name)
    if "enabled" in raw:
        overrides["enabled"] = _bool(raw.get("enabled"), default=True)
    return replace(base, **overrides)


def merge_presets(
    builtins: Iterable[Preset],
    config_presets: Mapping[str, Mapping | None] | None,
) -> dict[str, Preset]:
    """Merge config preset overrides over built-ins.

    Built-ins are applied first (in declaration order); each config entry either
    overrides a built-in field-by-field or adds a new preset. Presets resolving to
    ``enabled: false`` are dropped. Returns ``{name: Preset}`` of the enabled
    presets, preserving built-in order followed by newly added config presets.
    """
    merged: dict[str, Preset] = {p.name: p for p in builtins}
    for name, raw in (config_presets or {}).items():
        name = str(name).strip()
        if not name:
            raise ValueError("preset names must be non-empty")
        raw_map: Mapping = raw or {}
        if not isinstance(raw_map, Mapping):
            raise ValueError(f"preset {name!r} must be a mapping, got: {raw!r}")
        merged[name] = _build_preset(name, raw_map, merged.get(name))
    return {name: preset for name, preset in merged.items() if preset.enabled}


def validate_dag(presets: Mapping[str, Preset] | Iterable[Preset]) -> None:
    """Validate the preset DAG: deps exist and are enabled, and there are no cycles.

    ``presets`` is expected to contain only enabled presets (as returned by
    :func:`merge_presets`), so a dependency on a disabled/dropped preset surfaces as
    an unknown dependency. Raises ``ValueError`` on any violation.
    """
    if isinstance(presets, Mapping):
        preset_map = {name: preset for name, preset in presets.items()}
    else:
        preset_map = {preset.name: preset for preset in presets}

    for preset in preset_map.values():
        for dep in preset.depends_on:
            if dep not in preset_map:
                raise ValueError(
                    f"preset {preset.name!r} depends on unknown or disabled "
                    f"preset {dep!r}"
                )
            if preset_map[dep].optional and not preset.optional:
                raise ValueError(
                    f"required preset {preset.name!r} cannot depend on optional "
                    f"preset {dep!r}"
                )

    # Iterative DFS cycle detection over the dependency edges.
    WHITE, GRAY, BLACK = 0, 1, 2
    color = {name: WHITE for name in preset_map}

    def visit(start: str) -> None:
        stack: list[tuple[str, int]] = [(start, 0)]
        while stack:
            node, idx = stack.pop()
            deps = preset_map[node].depends_on
            if idx == 0:
                if color[node] == BLACK:
                    continue
                color[node] = GRAY
            if idx < len(deps):
                stack.append((node, idx + 1))
                dep = deps[idx]
                if color[dep] == GRAY:
                    raise ValueError(
                        f"preset dependency cycle detected involving {dep!r}"
                    )
                if color[dep] == WHITE:
                    stack.append((dep, 0))
            else:
                color[node] = BLACK

    for name in preset_map:
        if color[name] == WHITE:
            visit(name)
