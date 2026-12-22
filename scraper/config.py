"""Loads the Evidence Map (config/evidence_map.yaml) and the optional keys in .env."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
MAP_PATH = ROOT / "config" / "evidence_map.yaml"
DATA_DIR = ROOT / "data"
OUTPUT_DIR = ROOT / "output"


# ---------------------------------------------------------------- keys
def load_env(path: Path | None = None) -> None:
    """Read KEY=value lines from .env into the environment (variables already set win)."""
    path = path or ROOT / ".env"
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


@dataclass
class Keys:
    hunter: str = ""
    gemini: str = ""
    gemini_model: str = "gemini-2.5-flash"
    deepseek: str = ""
    deepseek_model: str = "deepseek-chat"

    @classmethod
    def from_env(cls) -> "Keys":
        load_env()
        return cls(hunter=os.environ.get("HUNTER_API_KEY", "").strip(),
                   gemini=os.environ.get("GEMINI_API_KEY", "").strip(),
                   gemini_model=os.environ.get("GEMINI_MODEL", "").strip() or "gemini-2.5-flash",
                   deepseek=os.environ.get("DEEPSEEK_API_KEY", "").strip(),
                   deepseek_model=os.environ.get("DEEPSEEK_MODEL", "").strip() or "deepseek-chat")


# ---------------------------------------------------------------- Evidence Map
@dataclass
class Rule:
    key: str
    bad: bool                      # True for a disqualifier
    description: str
    look_on: list
    patterns: list                 # compiled, case-insensitive
    weight: int = 0
    gate: bool = False
    plain: str = ""                # signal: "sells software to businesses"; disqualifier: its reason sentence
    unless: list = field(default_factory=list)


def _compile(patterns, where):
    out = []
    for p in patterns or []:
        try:
            out.append(re.compile(p, re.IGNORECASE))
        except re.error as e:
            raise ValueError(f"Bad pattern in {where}: {p!r} ({e})") from e
    return out


class EvidenceMap:
    def __init__(self, raw: dict):
        self.raw = raw
        self.stage1 = raw["stage1"]
        self.loop = raw["loop"]
        self.decision = raw["decision"]
        self.reasons = raw.get("reasons", {})
        self.poc_rules = raw.get("poc_rules", {})
        self.signals = {}
        for key, r in raw["signals"].items():
            self.signals[key] = Rule(key=key, bad=False, description=r.get("description", ""),
                                     look_on=r.get("look_on", ["home"]), patterns=_compile(r.get("patterns"), key),
                                     weight=int(r.get("weight", 0)), gate=bool(r.get("gate")), plain=r.get("phrase", key))
        self.disqualifiers = {}
        for key, r in raw["disqualifiers"].items():
            self.disqualifiers[key] = Rule(key=key, bad=True, description=r.get("description", ""),
                                           look_on=r.get("look_on", ["home"]), patterns=_compile(r.get("patterns"), key),
                                           plain=r.get("reason", key), unless=list(r.get("unless") or []))
        self.poc_levels = [(int(x["level"]), x.get("label", ""), _compile(x["patterns"], f"poc level {x['level']}"))
                           for x in sorted(raw["poc_hierarchy"], key=lambda x: int(x["level"]))]

    def rules(self) -> list[Rule]:
        return list(self.signals.values()) + list(self.disqualifiers.values())

    def plain(self, reason_key: str) -> str:
        """Plain-English sentence for a reason key (a disqualifier, or one in `reasons:`)."""
        if reason_key in self.disqualifiers:
            return self.disqualifiers[reason_key].plain
        return self.reasons.get(reason_key, "")


def load_map(path: str | Path | None = None) -> EvidenceMap:
    with open(path or MAP_PATH, encoding="utf-8") as fh:
        return EvidenceMap(yaml.safe_load(fh))


OUTREACH_PATH = ROOT / "config" / "outreach.yaml"


def load_outreach(path: str | Path | None = None) -> dict:
    """Settings for drafting, sending, replies, follow-ups, meetings and learning."""
    with open(path or OUTREACH_PATH, encoding="utf-8") as fh:
        cfg = yaml.safe_load(fh)
    load_env()
    if os.environ.get("SENDER_NAME"):          # on a hosting service, set your name without editing files
        cfg["sender"]["name"] = os.environ["SENDER_NAME"].strip()
    return cfg
