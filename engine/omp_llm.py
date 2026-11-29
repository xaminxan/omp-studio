#!/usr/bin/env python3
"""Shared OpenAI-compatible LLM client for OMP Studio."""
from __future__ import annotations
import json
import os
import re
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
DEFAULT_ENV_JSON = os.path.join(HERE, "env.json")
SOFT_ERR_PREFIXES = ("三方请求失败", "上游请求失败", "upstream error", "Invalid model")


def _read_dotenv_var(var_name: str, env_file: str | None = None) -> str:
    raw_file = env_file or ".env"
    path = os.path.expandvars(os.path.expanduser(str(raw_file)))
    if not os.path.isabs(path):
        path = os.path.join(ROOT, path)
    if not os.path.exists(path):
        return ""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            txt = f.read()
    except OSError:
        return ""
    m = re.search(r"^(?:export\s+)?" + re.escape(var_name) + r'\s*=\s*["\']?([^\n"\'#]+)', txt, re.M)
    if m:
        return m.group(1).strip()
    return ""


def load_engine_config(path: str = DEFAULT_ENV_JSON) -> dict:
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    return {}


def resolve_api_key(cfg: dict) -> str:
    target_var = cfg.get("llm_api_key_env") or "OMP_LLM_API_KEY"
    for env_name in dict.fromkeys(["OMP_LLM_API_KEY", target_var]):
        v = os.environ.get(env_name, "").strip()
        if v:
            return v
    if cfg.get("llm_api_key"):
        return str(cfg["llm_api_key"]).strip()
    raw_file = cfg.get("llm_api_key_file") or ".env"
    key_file = os.path.expandvars(os.path.expanduser(str(raw_file)))
    if not os.path.isabs(key_file):
        key_file = os.path.join(ROOT, key_file)
    if os.path.exists(key_file):
        with open(key_file, encoding="utf-8", errors="replace") as f:
            txt = f.read()
        for env_name in dict.fromkeys(["OMP_LLM_API_KEY", target_var]):
            m = re.search(r"^(?:export\s+)?" + re.escape(env_name) + r'\s*=\s*["\']?([^\s"\'#]+)', txt, re.M)
            if m:
                return m.group(1).strip()
        lines = [ln.strip() for ln in txt.splitlines() if ln.strip() and not ln.strip().startswith("#")]
        if len(lines) == 1 and "=" not in lines[0]:
            return lines[0]
    raise RuntimeError("No LLM API key found in env or %s" % key_file)


def _resolve_base_url(cfg: dict) -> str:
    val = (
        os.environ.get("OMP_LLM_BASE_URL", "").strip()
        or str(cfg.get("llm_base_url") or "").strip()
        or _read_dotenv_var("OMP_LLM_BASE_URL", cfg.get("llm_api_key_file"))
    )
    if not val:
        raise RuntimeError(
            "No LLM base URL configured. Set OMP_LLM_BASE_URL in .env or llm_base_url in engine/env.json"
        )
    return val.rstrip("/")


def _resolve_models(cfg: dict, override: list[str] | None) -> list[str]:
    if override:
        return list(override)
    env_models = (
        os.environ.get("OMP_LLM_MODELS", "").strip()
        or _read_dotenv_var("OMP_LLM_MODELS", cfg.get("llm_api_key_file"))
    )
    if env_models:
        parsed = [m.strip() for m in env_models.split(",") if m.strip()]
        if parsed:
            return parsed
    cfg_models = cfg.get("llm_models")
    if isinstance(cfg_models, list) and cfg_models:
        return [str(m).strip() for m in cfg_models if str(m).strip()]
    raise RuntimeError(
        "No LLM models configured. Set OMP_LLM_MODELS in .env or llm_models in engine/env.json"
    )


def chat_completion(
    messages: list[dict],
    *,
    models: list[str] | None = None,
    temperature: float | None = None,
    max_tokens: int | None = None,
    timeout: int | None = None,
    cfg: dict | None = None,
) -> tuple[str, str]:
    cfg = cfg if cfg is not None else load_engine_config()
    base_url = _resolve_base_url(cfg)
    api_key = resolve_api_key(cfg)
    model_chain = _resolve_models(cfg, models)
    temp = cfg.get("temperature", 0.1) if temperature is None else temperature
    mtok = cfg.get("max_tokens", 4096) if max_tokens is None else max_tokens
    tout = int(cfg.get("timeout", 180) if timeout is None else timeout)

    url = base_url + "/chat/completions"
    errors = []
    for model in model_chain:
        body = {
            "model": model,
            "messages": messages,
            "temperature": temp,
            "max_tokens": mtok,
        }
        req = urllib.request.Request(
            url,
            data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers={
                "Authorization": "Bearer " + api_key,
                "Content-Type": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=tout) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
            choice0 = (data.get("choices") or [{}])[0]
            finish_reason = str(choice0.get("finish_reason") or "").strip()
            content = choice0.get("message", {}).get("content", "")
            content_str = str(content or "").strip()
            if not content_str:
                errors.append(f"{model}: empty content (finish={finish_reason})")
                continue
            if any(content_str.startswith(p) for p in SOFT_ERR_PREFIXES):
                errors.append(f"{model}: soft error: {content_str[:120]}")
                continue
            if finish_reason == "length":
                errors.append(f"{model}: truncated (finish_reason=length, len={len(content_str)})")
                continue
            return content_str, model
        except urllib.error.HTTPError as e:
            detail = ""
            try:
                detail = e.read().decode("utf-8", errors="replace")[:140]
            except Exception:
                pass
            errors.append(f"{model}: HTTP {e.code} {detail}")
        except Exception as e:
            errors.append(f"{model}: {e}")
    raise RuntimeError("All LLM models failed: " + " | ".join(errors))