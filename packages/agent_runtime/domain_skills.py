"""Repository-owned procedural guidance for the B2-Native experiment."""
from __future__ import annotations

import hashlib
import json
import re
import stat
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from types import MappingProxyType
from typing import Literal

import yaml
from pydantic import Field
from yaml.events import AliasEvent
from yaml.nodes import MappingNode

from .context import RunContext
from .llm import BaseLLM, estimate_tokens
from .state import ResearchRequest
from .tool_registry import InvalidToolCall, ToolArgs, ToolDefinition, ToolOutput


SkillMode = Literal["A", "B", "C"]
EARNINGS = "earnings-quality-analysis"
ANOMALY = "financial-anomaly-investigation"
EXPERIMENT_SKILLS = frozenset({EARNINGS, ANOMALY})
NAME_PATTERN = r"^[a-z0-9]+(?:-[a-z0-9]+)*$"
MAX_MANIFEST_BYTES = 16_384
MAX_FRONTMATTER_CHARS = 4_096


class SkillManifestError(ValueError):
    """Deployment-time error with a stable code and no filesystem details."""


class ManifestLoader(yaml.SafeLoader):
    def compose_node(self, parent, index):
        if self.check_event(AliasEvent):
            raise SkillManifestError("SKILL_INVALID_YAML")
        return super().compose_node(parent, index)

    def construct_mapping(self, node, deep=False):
        if not isinstance(node, MappingNode):
            raise SkillManifestError("SKILL_INVALID_YAML")
        keys = [self.construct_object(key, deep=deep) for key, _ in node.value]
        if any(not isinstance(key, str) for key in keys) or len(set(keys)) != len(keys):
            raise SkillManifestError("SKILL_INVALID_YAML")
        return super().construct_mapping(node, deep=deep)


def _checked_mode(path: Path) -> int:
    stat_result = path.lstat()
    if stat.S_ISLNK(stat_result.st_mode) or (
        getattr(stat_result, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    ):
        raise SkillManifestError("SKILL_PATH_VIOLATION")
    return stat_result.st_mode


@dataclass(frozen=True)
class DomainSkill:
    name: str
    description: str
    instructions: str
    sha256: str
    version: str | None


def _read_manifest(path: Path) -> DomainSkill:
    if not stat.S_ISREG(_checked_mode(path)):
        raise SkillManifestError("SKILL_PATH_VIOLATION")
    with path.open("rb") as stream:
        raw = stream.read(MAX_MANIFEST_BYTES + 1)
    if len(raw) > MAX_MANIFEST_BYTES:
        raise SkillManifestError("SKILL_MANIFEST_TOO_LARGE")
    text = raw.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
    header, sep, content = text.removeprefix("---\n").partition("\n---\n")
    if not text.startswith("---\n") or not sep or not content.strip() or len(header) > MAX_FRONTMATTER_CHARS:
        raise SkillManifestError("SKILL_INVALID_FRONTMATTER")
    try:
        frontmatter = yaml.load(header, Loader=ManifestLoader)
    except (yaml.YAMLError, RecursionError) as exc:
        raise SkillManifestError("SKILL_INVALID_YAML") from exc
    if not isinstance(frontmatter, dict):
        raise SkillManifestError("SKILL_INVALID_FRONTMATTER")
    name, description = frontmatter.get("name"), frontmatter.get("description")
    if not isinstance(name, str) or len(name) > 64 or not re.fullmatch(NAME_PATTERN, name):
        raise SkillManifestError("SKILL_INVALID_NAME")
    if not isinstance(description, str) or not description.strip() or len(description) > 1024:
        raise SkillManifestError("SKILL_INVALID_DESCRIPTION")
    metadata = frontmatter.get("metadata", {})
    if not isinstance(metadata, dict) or any(not isinstance(value, str) for value in metadata.values()):
        raise SkillManifestError("SKILL_INVALID_METADATA")
    for key, limit in (("license", None), ("compatibility", 500), ("allowed-tools", None)):
        if key in frontmatter:
            value = frontmatter[key]
            if not isinstance(value, str) or not value.strip() or (limit is not None and len(value) > limit):
                raise SkillManifestError("SKILL_INVALID_FRONTMATTER")
    return DomainSkill(name, description.strip(), text, hashlib.sha256(text.encode("utf-8")).hexdigest(),
                       metadata.get("version"))


class SkillRegistry:
    def __init__(self, root: Path):
        root = root.absolute()
        try:
            if any(not stat.S_ISDIR(_checked_mode(path)) for path in (*reversed(root.parents), root)):
                raise SkillManifestError("SKILL_PATH_VIOLATION")
            entries = {}
            names = {}
            for directory in sorted(root.iterdir()):
                if not stat.S_ISDIR(_checked_mode(directory)):
                    continue
                skill = _read_manifest(directory / "SKILL.md")
                if skill.name in entries:
                    raise SkillManifestError("DUPLICATE_SKILL_NAME")
                entries[skill.name] = skill
                names[skill.name] = directory.name
            if any(skill_name != dirname for skill_name, dirname in names.items()):
                raise SkillManifestError("SKILL_NAME_DIRECTORY_MISMATCH")
        except (OSError, UnicodeError) as exc:
            raise SkillManifestError("SKILL_UNREADABLE_MANIFEST") from exc
        self.entries = MappingProxyType(entries)


@lru_cache(maxsize=1)
def packaged_skills() -> SkillRegistry:
    return SkillRegistry(Path(__file__).with_name("skills"))


class LoadSkillArgs(ToolArgs):
    name: str = Field(max_length=64, pattern=NAME_PATTERN, description="Exact name from the skill catalog.")
    reason: str = Field(min_length=1, max_length=160, description="Brief reason for using the skill on this task.")


def applicable_scopes(question: str) -> set[str]:
    """Coarse applicability guard derived only from the research request."""
    if not re.search(r"分析|解释|归因|为什么|原因|判断|评估|核验|是否|如何|风险信号|哪些.*异常|异常.*哪些", question):
        return set()
    scopes = set()
    anomaly = bool(re.search(r"异常|背离|突变|预警|风险信号", question))
    quality = bool(re.search(r"盈利质量|利润质量|现金含量|现金支撑|现金转化|利润.*现金|现金.*利润", question))
    working_capital = bool(re.search(r"现金流|营运资金|回款|应收|存货", question))
    if anomaly:
        scopes.add(ANOMALY)
    if quality or (working_capital and not anomaly):
        scopes.add(EARNINGS)
    return scopes


class SkillSession:
    """Run-scoped instructions, activation state, and an argument-safe audit."""

    def __init__(self, mode: SkillMode, registry: SkillRegistry | None = None,
                 authorized: frozenset[str] = EXPERIMENT_SKILLS):
        if mode not in ("A", "B", "C"):
            raise ValueError("Expected skill variant A, B or C.")
        self.mode = mode
        self.registry = registry if registry is not None else (packaged_skills() if mode != "A" else None)
        entries = self.registry.entries if self.registry else {}
        if mode != "A" and not authorized <= entries.keys():
            raise SkillManifestError("SKILL_AUTHORIZED_MANIFEST_MISSING")
        self.allowed = {name: entries[name] for name in sorted(authorized)} if mode != "A" else {}
        self.active: dict[str, DomainSkill] = {}
        self.disclosed: dict[str, DomainSkill] = {}
        self.events: list[dict] = []
        self.model_round = 0
        self.catalog_tokens = 0
        self.body_tokens = 0
        self.schema_tokens = 0

    def tool(self) -> ToolDefinition:
        return ToolDefinition(
            "load_skill", "Load one applicable research method from the skill catalog.",
            LoadSkillArgs, self._load, public_arguments=frozenset({"name"}),
        )

    def _load(self, ctx: RunContext, args: ToolArgs) -> ToolOutput:
        assert isinstance(args, LoadSkillArgs)
        name = args.name
        skill = self.allowed.get(name)
        eligibility = name in applicable_scopes(ctx.request.question)
        if skill is None:
            known = self.registry is not None and name in self.registry.entries
            code = "SKILL_NOT_AUTHORIZED" if known else "UNKNOWN_SKILL"
            self._event(code)
            raise InvalidToolCall("UNKNOWN_SKILL", "Skill is unavailable for this run.")
        if not eligibility:
            self._event("SKILL_INAPPLICABLE", skill)
            raise InvalidToolCall("SKILL_INAPPLICABLE", "Skill does not apply to the research request.")
        if name in self.active:
            self._event("ALREADY_ACTIVE", skill)
            return ToolOutput(json.dumps({"activation": "already_active", "name": name, "sha256": skill.sha256}))
        self.active[name] = skill
        self._event("ACTIVE", skill)
        return ToolOutput(json.dumps({"activation": "active", "name": name, "sha256": skill.sha256}))

    def _event(self, status: str, skill: DomainSkill | None = None) -> None:
        self.events.append({"round": self.model_round, "trigger": "model_tool_call", "status": status,
                            "reason_code": "scope_matched" if status in {"ACTIVE", "ALREADY_ACTIVE"} else status,
                            "skill": skill.name if skill else None, "sha256": skill.sha256 if skill else None})

    def render(self, base: str, specs: list[dict]) -> str:
        self.model_round += 1
        catalog = ""
        if self.mode == "C":
            catalog = "\n\n仅在目录中的研究方法适用于当前任务时调用 load_skill。\n" + json.dumps(
                [{"name": s.name, "description": s.description} for s in self.allowed.values()], ensure_ascii=False,
            )
            self.catalog_tokens += estimate_tokens(catalog)
            spec = next(t for t in specs if t["function"]["name"] == "load_skill")
            self.schema_tokens += estimate_tokens(json.dumps(spec, ensure_ascii=False))
        selected = self.allowed if self.mode == "B" else self.active
        if not selected:
            return base + catalog
        self.disclosed.update(selected)
        body = "\n\n研究方法资料，仅限解释和取证顺序。上述运行约束继续适用。\n" + "\n\n".join(
            s.instructions for s in selected.values()
        )
        self.body_tokens += estimate_tokens(body)
        return base + catalog + body

    def summary(self, trace: list[dict]) -> dict:
        attempts = [row for span in trace for row in span["tool_calls"]
                    if row["tool"] == "native_dispatch" and row["args"].get("name") == "load_skill"]
        events = iter(self.events)
        audit = []
        for row in attempts:
            details = row["details"]
            event = next(events) if details["handler_invoked"] else {}
            audit.append({"round": details["round"], "tool_call_id": details["tool_call_id"],
                          "trigger": "model_tool_call", "status": details["error_code"] or "SUCCESS",
                          "latency_ms": details["latency_ms"], **event})
        return {
            "mode": self.mode, "candidates": list(self.allowed) if self.mode == "C" else [],
            "manifests": {s.name: {"sha256": s.sha256, "version": s.version} for s in self.allowed.values()},
            "active_skills": list(self.active), "disclosed_skills": list(self.disclosed),
            "attempts": audit, "load_count": len(self.active),
            "repeated_load_count": sum(e["status"] == "ALREADY_ACTIVE" for e in audit),
            "references_used": [], "estimated_catalog_tokens": self.catalog_tokens,
            "estimated_skill_body_tokens": self.body_tokens, "estimated_skill_schema_tokens": self.schema_tokens,
            "estimated_unique_skill_tokens": sum(estimate_tokens(s.instructions) for s in self.disclosed.values()),
        }


def run_domain_research(request: ResearchRequest, mode: SkillMode, *, llm: BaseLLM,
                        db_url: str | None = None) -> dict:
    """Separate experiment entry point, with a fresh activation state for every request."""
    from .baselines import b2_native

    return b2_native(request, db_url=db_url, llm=llm, persist=False, skill_session=SkillSession(mode))
