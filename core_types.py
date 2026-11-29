"""Lightweight request context for OMP Studio (decoupled from peanut)."""
from __future__ import annotations

from dataclasses import dataclass


@dataclass
class Ctx:
    user_id: str
    conv_id: str = "omp-studio"
    persona: str = "default"
    is_admin: bool = True
    trace_id: str = ""
