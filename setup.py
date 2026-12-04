"""Interactive setup: python setup.py

Asks for your free AI keys, tests each one, picks a working model for each provider,
sets your Obsidian vault and (optionally) GitHub repos for issues, and writes .env and
config.yaml for you. Keys are typed hidden and stored only in .env.
"""
import getpass
import os
import re
import sys
from pathlib import Path

import httpx
import yaml

ROOT = Path(__file__).resolve().parent
ENV_PATH = ROOT / ".env"
CONFIG_PATH = ROOT / "config.yaml"

PROVIDERS = {
    "nvidia": ("NVIDIA_API_KEY", "https://integrate.api.nvidia.com/v1", "build.nvidia.com -> Get API Key"),
    "gemini": ("GEMINI_API_KEY", "https://generativelanguage.googleapis.com/v1beta/openai/", "aistudio.google.com -> Get API key"),
    "groq": ("GROQ_API_KEY", "https://api.groq.com/openai/v1", "console.groq.com -> API Keys"),
    "openrouter": ("OPENROUTER_API_KEY", "https://openrouter.ai/api/v1", "openrouter.ai/keys"),
}

# Preference order when picking a model automatically from a provider's /models list.
MODEL_HINTS = {
    "nvidia": ["nemotron-3-ultra", "nemotron-3-super", "nemotron"],
    "gemini": ["flash-lite", "flash"],
    "groq": ["llama-3.3-70b", "llama", "qwen", "gpt-oss"],
    "openrouter": [":free"],
}


def ask(prompt, secret=False, default=""):
    suffix = f" [{default}]" if default and not secret else ""
    value = (getpass.getpass if secret else input)(f"{prompt}{suffix}: ").strip()
    return value or default


def pick_model(provider, model_ids):
    """Choose the best-matching model id for a provider, or None."""
    ids = sorted(m for m in model_ids if m)
    if provider == "openrouter":
        free = [m for m in ids if m.endswith(":free")]
        for pref in ("nemotron", "llama", "qwen", "gemma", "deepseek"):
            for m in free:
                if pref in m:
                    return m
        return free[0] if free else None
    for hint in MODEL_HINTS.get(provider, []):
        matches = [m for m in ids if hint in m.lower() and "embed" not in m.lower()
                   and "vision" not in m.lower() and "image" not in m.lower()]
        if matches:
            return matches[0]
    return None


def list_models(base_url, key):
    resp = httpx.get(base_url.rstrip("/") + "/models", headers={"Authorization": f"Bearer {key}"}, timeout=30)
    resp.raise_for_status()
    return [m.get("id", "").replace("models/", "") for m in resp.json().get("data", [])]


def test_chat(base_url, key, model):
    resp = httpx.post(
        base_url.rstrip("/") + "/chat/completions",
        headers={"Authorization": f"Bearer {key}"},
        json={"model": model, "messages": [{"role": "user", "content": "Reply with the word OK."}],
              "max_tokens": 20},
        timeout=90,
    )
    resp.raise_for_status()
    return True


def setup_github(env, cfg):
    print("\n== 3. GitHub issues (optional) ==")
    print("Radar can also open its ideas as GitHub issues on a project's repo, so cloud coding agents")
    print("(Kilo, Codex, Copilot) can pick them up as tasks. Skip this to keep ideas in Obsidian only.")
    token = ask("Fine-grained GitHub token with Issues: read and write (hidden, Enter to skip)", secret=True)
    if not token:
        return
    for p in cfg.get("projects", []):
        repo = ask(f"  Repo for '{p['name']}' as owner/name (Enter to skip)", default=p.get("github_repo", ""))
        if repo and re.fullmatch(r"[\w.-]+/[\w.-]+", repo):
            p["github_repo"] = repo
    env["GITHUB_TOKEN"] = token
    print("  Saved. Up to max_issues_per_day issues per repo, labelled 'radar'.")


def setup_llms(env, cfg):
    print("\n== 1. Free AI keys (add at least one; press Enter to skip any) ==")
    providers = {p["name"]: p for p in cfg["llm"]["providers"]}
    for name, (env_key, base, where) in PROVIDERS.items():
        key = ask(f"{name} key  ({where})  (hidden)", secret=True) or env.get(env_key, "")
        if not key:
            continue
        try:
            current = providers[name].get("model", "")
            model = current if current and "COPY_" not in current else None
            if not model:
                model = pick_model(name, list_models(base, key))
            if not model:
                print(f"  {name}: key works but no suitable model found; set one in config.yaml.")
                env[env_key] = key
                continue
            test_chat(base, key, model)
            providers[name]["model"] = model
            env[env_key] = key
            print(f"  {name}: OK, using {model}")
        except Exception as exc:
            print(f"  {name}: test failed ({str(exc)[:120]}). Key not saved.")
    if not any(env.get(v[0]) for v in PROVIDERS.values()):
        print("  No AI keys saved: Radar will run in keyword-only mode.")


def setup_vault(cfg):
    print("\n== 2. Obsidian vault (where your AI agents read the ideas) ==")
    current = (cfg.get("vault") or {}).get("path", "")
    path = ask("Path to your Obsidian vault folder (Enter to skip)", default=current if "MyVault" not in current else "")
    if path and Path(path).expanduser().is_dir():
        cfg.setdefault("vault", {})["path"] = path
        print(f"  Notes will go to {Path(path).expanduser() / 'Radar'}")
    elif path:
        print("  That folder doesn't exist; skipped.")
        cfg.pop("vault", None)
    else:
        cfg.pop("vault", None)


def read_env():
    env = {}
    if ENV_PATH.exists():
        for line in ENV_PATH.read_text().splitlines():
            if "=" in line and not line.strip().startswith("#"):
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip()
    return env


def write_env(env):
    lines = ["# Written by setup.py. Keep this file private."]
    lines += [f"{k}={v}" for k, v in env.items() if v]
    ENV_PATH.write_text("\n".join(lines) + "\n")
    try:
        os.chmod(ENV_PATH, 0o600)
    except OSError:
        pass


def main():
    if not CONFIG_PATH.exists():
        CONFIG_PATH.write_text((ROOT / "config.example.yaml").read_text())
    raw = CONFIG_PATH.read_text()
    cfg = yaml.safe_load(raw)
    env = read_env()
    print("Radar setup. Your keys are typed hidden and saved only to .env on this machine.")
    setup_llms(env, cfg)
    setup_vault(cfg)
    setup_github(env, cfg)
    tz = ask("\nYour timezone (e.g. Asia/Dubai, Europe/London)", default=cfg.get("timezone", "UTC"))
    if re.fullmatch(r"[A-Za-z_]+(/[A-Za-z_]+)*", tz):
        cfg["timezone"] = tz
    write_env(env)
    CONFIG_PATH.write_text(yaml.safe_dump(cfg, sort_keys=False, allow_unicode=True))
    print("\nDone. Edit your projects in config.yaml, then start Radar with:  python radar.py")
    print("To generate ideas straight away:  python radar.py --ideas-now")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit("\nSetup cancelled.")
