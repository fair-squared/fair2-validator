"""Structured findings and reports for FAIR2 validation."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Optional


SEVERITY_ORDER = {"violation": 0, "warning": 1, "info": 2}
# The checks in the order they run
SOURCE_ORDER = {"shacl": 0, "croissant": 1, "rule": 2, "meta": 3, "governance": 4}


def _natural(text: str) -> tuple:
    """`$.distribution[2]` before `$.distribution[10]`: numbers compared as numbers."""
    return tuple((0, int(p), "") if p.isdigit() else (1, 0, p) for p in re.split(r"(\d+)", text))


@dataclass
class Finding:
    source: str          # "shacl" | "croissant" | "rule"
    severity: str        # "violation" | "warning" | "info"
    message: str
    locus: str = ""      # focus node / path / json pointer
    json_path: str = ""  # location in the source JSON, e.g. $["@graph"][0].name
    rule: str = ""       # e.g. "mlcroissant Rule 2"
    suggestion: str = "" # advisory hint (never auto-applied)


def _order(f: Finding) -> tuple:
    return (SEVERITY_ORDER.get(f.severity, 9), SOURCE_ORDER.get(f.source, 9), f.source,
            _natural(f.json_path), _natural(f.locus), f.rule, f.message, f.suggestion)


@dataclass
class Report:
    target: str
    spec_version: str
    scope: str                       # "full" or comma-joined sub-schema names
    shacl_conforms: Optional[bool] = None
    croissant_ok: Optional[bool] = None
    meta_ok: Optional[bool] = None
    governance_ok: Optional[bool] = None
    addresses_ok: Optional[bool] = None
    files_ok: Optional[bool] = None
    findings: list[Finding] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return (self.shacl_conforms is not False
                and self.croissant_ok is not False
                and self.meta_ok is not False
                and self.governance_ok is not False
                and self.addresses_ok is not False
                and self.files_ok is not False)

    def add(self, f: Finding) -> None:
        self.findings.append(f)

    def sorted_findings(self) -> list[Finding]:
        """By severity, then by check, then by where they point in the JSON. A full order:
        pyshacl reports its results in an order that changes from run to run."""
        return sorted(self.findings, key=_order)

    def render(self) -> str:
        icon = {"violation": "✗", "warning": "!", "info": "i"}
        lines = [
            f"FAIR² validation report",
            f"  target:  {self.target}",
            f"  spec:    {self.spec_version}",
            f"  scope:   {self.scope}",
        ]
        if self.shacl_conforms is not None:
            lines.append(f"  SHACL:   {'CONFORMS' if self.shacl_conforms else 'FAILED'}")
        if self.croissant_ok is not None:
            lines.append(f"  Croissant: {'LOADS' if self.croissant_ok else 'FAILED'}")
        if self.meta_ok is not None:
            lines.append(f"  _meta:   {'OK' if self.meta_ok else 'FAILED'}")
        if self.governance_ok is not None:
            lines.append(f"  Governance: {'OK' if self.governance_ok else 'FAILED'}")
        if self.addresses_ok is not None:
            lines.append(f"  Addresses: {'PUBLIC' if self.addresses_ok else 'FAILED'}")
        if self.files_ok is not None:
            lines.append(f"  Files:   {'OK' if self.files_ok else 'FAILED'}")
        lines.append("")
        if not self.findings:
            lines.append("  No issues found. ✅")
            return "\n".join(lines)
        for f in self.sorted_findings():
            lines.append(f"  {icon.get(f.severity, '?')} [{f.source}] {f.message}")
            if f.locus:
                lines.append(f"      at: {f.locus}")
            if f.json_path:
                lines.append(f"      json: {f.json_path}")
            if f.rule:
                lines.append(f"      rule: {f.rule}")
            if f.suggestion:
                lines.append(f"      hint: {f.suggestion}")
        lines.append("")
        lines.append(f"  {len(self.findings)} finding(s).")
        return "\n".join(lines)
