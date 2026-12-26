#!/usr/bin/env python3
"""
AINE.WS Autonomous Newsroom Wire Ingestion Pipeline
--------------------------------------------------
Multi-source breaking AI news pipeline with built-in Auto-Repair Engine.
Monitors primary frontier AI feeds (OpenAI, Google, Anthropic wire, Techmeme,
Hugging Face, Reddit AI RSS). When a story breaks, the Auto-Repair Engine
automatically fixes missing fields, sanitizes malformed titles, resolves HTML entities,
normalizes slugs, formats valid AP journalism, and guarantees 100% Google indexing compliance.

Zero external pip dependencies: Pure Python standard library.

Usage:
  python3 scripts/newsroom_wire.py [--dry-run] [--limit N]
"""

import sys
import os
import json
import re
import ssl
import html
import sqlite3
import hashlib
import urllib.request
import urllib.parse
import urllib.error
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PUBLIC_DIR = os.path.join(BASE_DIR, "public")

# ── SSL Context Setup ────────────────────────────────────────────────────────
_SSL_CTX = ssl.create_default_context()
try:
    _UNVERIFIED_CTX = ssl._create_unverified_context()
except AttributeError:
    _UNVERIFIED_CTX = _SSL_CTX

FINEST_API_URL = 'https://gateway.finest.so/gateway/openai/v1/chat/completions'
YOU_RESEARCH_URL = 'https://api.you.com/v1/research'
OPENROUTER_API_URL = 'https://openrouter.ai/api/v1/chat/completions'

OPENROUTER_FREE_MODELS = [
    'openrouter/free',
    'nvidia/nemotron-3.5-lightning:free',
    'baidu/ernie-5.5-flash-preview:free',
    'google/gemma-4-31b-it:free',
]

OLLAMA_PREFERRED_MODELS = [
    'hermes3:8b',
    'huihui_ai/qwen3-abliterated:8b',
    'dolphin3:8b',
    'qwen2.5-coder:7b',
    'llama3.2:latest',
]

# Process-wide circuit-breaker: providers hitting HTTP 401/402 or unreachable local endpoints
# are disabled immediately for the rest of the run so a single dead provider never stalls the wire.
_DISABLED_PROVIDERS: set[str] = set()
_FREELMMAPI_VERIFIED: set[str] = set()
_OLLAMA_MODEL_CACHE: dict[str, str] = {}


def _trip_provider(provider: str, reason: str) -> None:
    if provider not in _DISABLED_PROVIDERS:
        _DISABLED_PROVIDERS.add(provider)
        print(f"[circuit-breaker] Disabled provider '{provider}' for remainder of run ({reason}).")


def _urlopen_json(req: urllib.request.Request, timeout: int):
    """Execute a JSON HTTP request, retrying with unverified SSL only on SSL certificate errors."""
    try:
        with urllib.request.urlopen(req, context=_SSL_CTX, timeout=timeout) as resp:
            return json.loads(resp.read().decode('utf-8'))
    except urllib.error.HTTPError:
        raise
    except urllib.error.URLError as e:
        if isinstance(e.reason, ssl.SSLError):
            with urllib.request.urlopen(req, context=_UNVERIFIED_CTX, timeout=timeout) as resp:
                return json.loads(resp.read().decode('utf-8'))
        raise
    except ssl.SSLError:
        with urllib.request.urlopen(req, context=_UNVERIFIED_CTX, timeout=timeout) as resp:
            return json.loads(resp.read().decode('utf-8'))


def _clean_generated_html(txt: str) -> str:
    txt = (txt or '').strip()
    # Strip reasoning model <think>...</think> blocks cleanly
    txt = re.sub(r'<think>[\s\S]*?</think>', '', txt, flags=re.IGNORECASE).strip()
    if txt.lower().startswith('<think>'):
        return ''
    txt = re.sub(r'^```(?:html|json)?\s*', '', txt, flags=re.IGNORECASE)
    txt = re.sub(r'\s*```$', '', txt)
    body_match = re.search(r'<body[^>]*>([\s\S]*?)</body>', txt, flags=re.IGNORECASE)
    if body_match:
        txt = body_match.group(1).strip()
    txt = re.sub(r'<!--[\s\S]*?-->', '', txt)
    # Remove any inline numeric citation brackets emitted by research endpoints (e.g. [[1]], [[1, 2]])
    txt = re.sub(r'\s*\[\[\d+(?:,\s*\d+)*\]\]', '', txt)
    txt = txt.replace('\u2014', ', ').replace('--', ', ')
    return txt.strip()


def _ask_openrouter_free(system_prompt: str, user_prompt: str, max_tokens: int, min_chars: int):
    """Tier 1 ($0 Cloud): OpenRouter :free model waterfall (GitHub Actions & NUC)."""
    if 'openrouter' in _DISABLED_PROVIDERS:
        return None
    openrouter_key = (os.environ.get('OPENROUTER_API_KEY') or '').strip()
    if not openrouter_key:
        return None

    models = list(OPENROUTER_FREE_MODELS)
    if os.environ.get('ALLOW_PAID_OPENROUTER') == '1':
        models.append('google/gemini-2.5-flash')

    headers = {
        'Authorization': f'Bearer {openrouter_key}',
        'Content-Type': 'application/json',
        'HTTP-Referer': 'https://aine.ws',
        'X-Title': 'AINE.WS',
        'User-Agent': 'AINE-Newsroom/1.0',
    }

    for model in models:
        if 'openrouter' in _DISABLED_PROVIDERS:
            return None
        payload = {
            'model': model,
            'messages': [
                {'role': 'system', 'content': system_prompt},
                {'role': 'user', 'content': user_prompt},
            ],
            'max_tokens': max_tokens,
        }
        req = urllib.request.Request(
            OPENROUTER_API_URL,
            data=json.dumps(payload).encode('utf-8'),
            headers=headers,
        )
        try:
            res = _urlopen_json(req, timeout=75)
            msg = ((res.get('choices') or [{}])[0].get('message') or {})
            raw_content = msg.get('content') or ''
            cleaned = _clean_generated_html(raw_content)
            if len(cleaned) >= min_chars:
                routed_model = res.get('model') or model
                print(f"[✓] Story drafted via OpenRouter $0 Tier 1 ({model} -> {routed_model}).")
                return cleaned
            print(f"[!] OpenRouter ({model}) returned short/empty output ({len(cleaned)} chars < {min_chars}); trying next free model.")
        except urllib.error.HTTPError as e:
            if e.code in (401, 402):
                _trip_provider('openrouter', f'HTTP {e.code}')
                return None
            print(f"[!] OpenRouter ({model}) returned HTTP {e.code}; advancing to next model.")
        except Exception as e:
            print(f"[!] OpenRouter ({model}) attempt failed: {e}")

    return None


def _ask_freellmapi(system_prompt: str, user_prompt: str, max_tokens: int, min_chars: int):
    """Tier 2 ($0 Local/NUC): FreeLLMAPI OpenAI-compatible router."""
    if 'freellmapi' in _DISABLED_PROVIDERS:
        return None

    base = (
        os.environ.get('FREELMMAPI_BASE_URL')
        or os.environ.get('FREELLMAPI_BASE_URL')
        or 'http://127.0.0.1:3001/v1'
    ).strip().rstrip('/')
    api_key = (
        os.environ.get('FREELMMAPI_API_KEY')
        or os.environ.get('FREELLMAPI_API_KEY')
        or ''
    ).strip()

    headers = {
        'Content-Type': 'application/json',
        'User-Agent': 'AINE-Newsroom/1.0',
    }
    if api_key:
        headers['Authorization'] = f'Bearer {api_key}'

    # Fast 2-second reachability probe once per run
    if base not in _FREELMMAPI_VERIFIED:
        probe_req = urllib.request.Request(f"{base}/models", headers=headers)
        try:
            with urllib.request.urlopen(probe_req, context=_SSL_CTX, timeout=2):
                pass
            _FREELMMAPI_VERIFIED.add(base)
        except urllib.error.HTTPError as e:
            if e.code in (401, 402):
                _trip_provider('freellmapi', f'probe HTTP {e.code}')
                return None
            # Non-auth HTTP responses (e.g. 404/405 on /models) still confirm the server is listening
            _FREELMMAPI_VERIFIED.add(base)
        except Exception as e:
            _trip_provider('freellmapi', f'unreachable probe: {e}')
            return None

    payload = {
        'model': 'auto',
        'messages': [
            {'role': 'system', 'content': system_prompt},
            {'role': 'user', 'content': user_prompt},
        ],
        'max_tokens': max_tokens,
    }
    req = urllib.request.Request(
        f"{base}/chat/completions",
        data=json.dumps(payload).encode('utf-8'),
        headers=headers,
    )
    try:
        res = _urlopen_json(req, timeout=90)
        msg = ((res.get('choices') or [{}])[0].get('message') or {})
        cleaned = _clean_generated_html(msg.get('content') or '')
        if len(cleaned) >= min_chars:
            print("[✓] Story drafted via FreeLLMAPI $0 Tier 2 (model=auto).")
            return cleaned
        print(f"[!] FreeLLMAPI returned short/empty output ({len(cleaned)} chars < {min_chars}).")
    except urllib.error.HTTPError as e:
        if e.code in (401, 402):
            _trip_provider('freellmapi', f'HTTP {e.code}')
            return None
        print(f"[!] FreeLLMAPI returned HTTP {e.code}.")
    except Exception as e:
        print(f"[!] FreeLLMAPI attempt failed: {e}")

    return None


def ask_you_research_generator(system_prompt, user_prompt, min_chars=1):
    """Tier 3a (Optional Funded Cloud - Env-Only): You.com Research API."""
    if 'you' in _DISABLED_PROVIDERS:
        return None
    you_key = (os.environ.get('YOU_API_KEY') or os.environ.get('YDC_API_KEY') or '').strip()
    if not you_key:
        return None

    combined_input = (
        f"SYSTEM INSTRUCTIONS:\n{system_prompt}\n\n"
        f"EDITORIAL ASSIGNMENT:\n{user_prompt}\n\n"
        "OUTPUT FORMAT: Return the complete article HTML strictly inside the JSON field 'html_body'. "
        "Do NOT include markdown fences or citation bracket markers like [[1]]."
    )
    schema = {
        "type": "object",
        "properties": {
            "html_body": {"type": "string"}
        },
        "required": ["html_body"],
        "additionalProperties": False,
    }

    for effort in ('exhaustive', 'deep'):
        if 'you' in _DISABLED_PROVIDERS:
            return None
        payload = {
            "input": combined_input,
            "research_effort": effort,
            "output_schema": schema,
        }
        req = urllib.request.Request(
            YOU_RESEARCH_URL,
            data=json.dumps(payload).encode('utf-8'),
            headers={
                'X-API-Key': you_key,
                'Content-Type': 'application/json',
                'User-Agent': 'AINE-Newsroom/1.0',
            },
        )
        try:
            res = _urlopen_json(req, timeout=150)
            content = (res.get('output') or {}).get('content')
            if isinstance(content, dict):
                html_out = _clean_generated_html(content.get('html_body', ''))
            else:
                html_out = _clean_generated_html(str(content or ''))
            if len(html_out) >= min_chars:
                print(f"[✓] Story drafted via You.com Research Tier 3 ({effort} tier).")
                return html_out
        except urllib.error.HTTPError as e:
            if e.code in (401, 402):
                _trip_provider('you', f'HTTP {e.code}')
                return None
            print(f"[!] You.com Research ({effort}) returned HTTP {e.code}.")
        except Exception as e:
            print(f"[!] You.com Research ({effort}) attempt failed: {e}")
    return None


def _ask_finest_env_gateway(system_prompt: str, user_prompt: str, max_tokens: int, min_chars: int):
    """Tier 3b (Optional Funded Cloud - Env-Only): Finest API gateway."""
    if 'finest' in _DISABLED_PROVIDERS:
        return None
    raw_keys = (os.environ.get('FINEST_API_KEY') or '').strip()
    if not raw_keys:
        return None

    keys = [k.strip() for k in raw_keys.split(',') if k.strip()]
    for idx, key in enumerate(keys, start=1):
        if 'finest' in _DISABLED_PROVIDERS:
            return None
        headers = {
            'Content-Type': 'application/json',
            'Authorization': f'Bearer {key}',
            'User-Agent': 'AINE-Newsroom/1.0',
        }
        data = {
            'model': 'claude-sonnet-5',
            'messages': [
                {'role': 'system', 'content': system_prompt},
                {'role': 'user', 'content': user_prompt},
            ],
            'max_tokens': max_tokens,
        }
        req = urllib.request.Request(
            FINEST_API_URL,
            data=json.dumps(data).encode('utf-8'),
            headers=headers,
        )
        try:
            res = _urlopen_json(req, timeout=60)
            msg = ((res.get('choices') or [{}])[0].get('message') or {})
            cleaned = _clean_generated_html(msg.get('content') or '')
            if len(cleaned) >= min_chars:
                print("[✓] Story drafted via Finest Gateway Tier 3.")
                return cleaned
        except urllib.error.HTTPError as e:
            if e.code in (401, 402):
                _trip_provider('finest', f'HTTP {e.code}')
                return None
            print(f"[!] Finest API attempt {idx} returned HTTP {e.code}.")
        except Exception as e:
            print(f"[!] Finest API attempt {idx} failed: {e}")
    return None


def _ask_ollama_local(system_prompt: str, user_prompt: str, max_tokens: int, min_chars: int):
    """Tier 4 ($0 Guaranteed Offline Fallback): Local NUC Ollama."""
    if 'ollama' in _DISABLED_PROVIDERS:
        return None

    base = (os.environ.get('OLLAMA_BASE_URL') or 'http://127.0.0.1:11434').strip().rstrip('/')
    selected_model = _OLLAMA_MODEL_CACHE.get(base)

    if not selected_model:
        tags_req = urllib.request.Request(
            f"{base}/api/tags",
            headers={'User-Agent': 'AINE-Newsroom/1.0'},
        )
        try:
            tags_data = _urlopen_json(tags_req, timeout=2)
        except urllib.error.HTTPError as e:
            _trip_provider('ollama', f'tags probe HTTP {e.code}')
            return None
        except Exception as e:
            _trip_provider('ollama', f'unreachable probe: {e}')
            return None

        installed = [
            (m.get('name') or '').strip()
            for m in (tags_data.get('models') or [])
            if (m.get('name') or '').strip()
        ]
        if not installed:
            _trip_provider('ollama', 'no installed models returned by /api/tags')
            return None

        for preferred in OLLAMA_PREFERRED_MODELS:
            if preferred in installed:
                selected_model = preferred
                break
        if not selected_model:
            selected_model = installed[0]
        _OLLAMA_MODEL_CACHE[base] = selected_model

    payload = {
        'model': selected_model,
        'messages': [
            {'role': 'system', 'content': system_prompt},
            {'role': 'user', 'content': user_prompt},
        ],
        'stream': False,
        'options': {
            'num_predict': max_tokens,
        },
    }
    req = urllib.request.Request(
        f"{base}/api/chat",
        data=json.dumps(payload).encode('utf-8'),
        headers={
            'Content-Type': 'application/json',
            'User-Agent': 'AINE-Newsroom/1.0',
        },
    )
    try:
        res = _urlopen_json(req, timeout=180)
        raw_content = ((res.get('message') or {}).get('content') or '')
        cleaned = _clean_generated_html(raw_content)
        if len(cleaned) >= min_chars:
            print(f"[✓] Story drafted via Local Ollama $0 Tier 4 ({selected_model}).")
            return cleaned
        print(f"[!] Local Ollama ({selected_model}) returned short/empty output ({len(cleaned)} chars < {min_chars}).")
    except urllib.error.HTTPError as e:
        if e.code in (401, 402):
            _trip_provider('ollama', f'HTTP {e.code}')
            return None
        print(f"[!] Local Ollama ({selected_model}) returned HTTP {e.code}.")
    except Exception as e:
        print(f"[!] Local Ollama ({selected_model}) attempt failed: {e}")

    return None


def ask_editorial_generator(system_prompt, user_prompt, max_tokens=4500):
    """
    4-Tier $0 Editorial Generator Waterfall with HTTP 401/402 circuit-breaker:
      Tier 1 ($0 Cloud): OpenRouter :free models
      Tier 2 ($0 Local/NUC): FreeLLMAPI
      Tier 3 (Optional Funded Cloud, Env-Only): You.com Research -> Finest Gateway
      Tier 4 ($0 Offline Fallback): Local NUC Ollama
    """
    min_chars = 120 if max_tokens >= 2500 else 1

    # Tier 1: OpenRouter :free ($0 Cloud)
    out = _ask_openrouter_free(system_prompt, user_prompt, max_tokens=max_tokens, min_chars=min_chars)
    if out:
        return out

    # Tier 2: FreeLLMAPI ($0 Local/NUC)
    out = _ask_freellmapi(system_prompt, user_prompt, max_tokens=max_tokens, min_chars=min_chars)
    if out:
        return out

    # Tier 3: Optional Funded Cloud (Env-Only)
    out = ask_you_research_generator(system_prompt, user_prompt, min_chars=min_chars)
    if out:
        return out

    out = _ask_finest_env_gateway(system_prompt, user_prompt, max_tokens=max_tokens, min_chars=min_chars)
    if out:
        return out

    # Tier 4: Local NUC Ollama ($0 Guaranteed Offline Fallback)
    out = _ask_ollama_local(system_prompt, user_prompt, max_tokens=max_tokens, min_chars=min_chars)
    if out:
        return out

    return None


ask_finest_generator = ask_editorial_generator

def record_publishing_ledger(title, slug, words, status="SUCCESS", error=None, category="ai-tools"):
    base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    ledger_path = os.path.join(base_dir, "WIRE_PUBLISHING_LEDGER.md")
    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    
    if not os.path.exists(ledger_path):
        with open(ledger_path, "w", encoding="utf-8") as f:
            f.write("# AINE.WS Autonomous Newsroom Publishing Ledger\n\n")
            f.write("| Timestamp (UTC) | Story Title | Slug | Words | Status | Link |\n")
            f.write("|---|---|---|---|---|---|\n")

    if status == "SUCCESS":
        link = f"https://aine.ws/news/{category}/{slug}"
        entry = f"| {now_str} | {title} | `{slug}` | **{words} words** | `PASSED` | [View Live]({link}) |\n"
    else:
        entry = f"| {now_str} | {title} | `{slug}` | {words} words | `ALERT: {error}` | - |\n"

    with open(ledger_path, "a", encoding="utf-8") as f:
        f.write(entry)
    print(f"[Ledger] Recorded: {title} ({words} words, status={status})")

BANNED_WORDS_LIST = [
    "unlock", "embark", "landscape", "delve", "tapestry", "vibrant", "realm",
    "excels", "vital", "comprehensive", "intricate", "pivotal", "moreover",
    "arguably", "notably", "beacon", "revolutionize", "dive into",
    "telemetry", "proximity wall", "decay cliff", "algorithmic velocity",
    "coordinate stacking", "multi-entity mesh", "it's important to note",
    "it's important to remember", "navigating the complexities of",
    "a testament to", "in today's fast-paced digital world"
]

EDITORIAL_REPLACEMENTS = {
    r'[\u2014\u2013]': ', ',
    r'\s*--\s*': ', ',
    r'\bdelve into\b': 'examine',
    r'\bdive into\b': 'look at',
    r'\bdelve\b': 'dig',
    r'\bdelving\b': 'digging',
    r'\bdelves\b': 'digs',
    r'\bcomprehensive\b': 'complete',
    r'\bvital\b': 'key',
    r'\brevolutionize\b': 'transform',
    r'\brevolutionizes\b': 'transforms',
    r'\brevolutionizing\b': 'transforming',
    r'\brevolutionized\b': 'transformed',
    r'\blandscape\b': 'market',
    r'\blandscapes\b': 'markets',
    r'\bintricate\b': 'complex',
    r'\bpivotal\b': 'critical',
    r'\bmoreover\b': 'also',
    r'\barguably\b': '',
    r'\bnotably\b': 'specifically',
    r'\bbeacon\b': 'standard',
    r'\btelemetry\b': 'metrics',
    r'\bproximity wall\b': 'ranking boundary',
    r'\bdecay cliff\b': 'traffic drop',
    r'\balgorithmic velocity\b': 'ranking speed',
    r'\bcoordinate stacking\b': 'pin grouping',
    r'\bmulti-entity mesh\b': 'network',
    r"\bit's important to note that\b": '',
    r"\bit's important to remember that\b": '',
    r"\bit's important to note\b": '',
    r"\bit's important to remember\b": '',
    r'\bnavigating the complexities of\b': 'handling',
    r'\ba testament to\b': 'proof of',
    r"\bin today's fast-paced digital world\b": 'today',
    r'\bunlock\b': 'open',
    r'\bunlocks\b': 'opens',
    r'\bunlocking\b': 'opening',
    r'\bembark\b': 'start',
    r'\bembarks\b': 'starts',
    r'\bembarking\b': 'starting',
    r'\btapestry\b': 'mix',
    r'\bvibrant\b': 'active',
    r'\brealm\b': 'space',
    r'\bexcels\b': 'stands out',
    r'\bholistic\b': 'overall',
    r'\bparadigm\b': 'model',
    r'\bsynergy\b': 'cooperation',
    r'\bmultifaceted\b': 'detailed',
    r'\bnuanced\b': 'precise',
    r'\bseamlessly\b': 'smoothly',
}

def clean_editorial_text(text: str) -> str:
    """Deterministic, zero-cost cleanup of em dashes and banned words in memory."""
    if not text:
        return text or ""
    text = text.replace('\u2014', ', ').replace('\u2013', ', ')
    text = re.sub(r'\s*--\s*', ', ', text)
    for pat, rep in EDITORIAL_REPLACEMENTS.items():
        def _repl(m, r=rep):
            if not r:
                return ''
            orig = m.group(0)
            if orig.isupper():
                return r.upper()
            if orig[0].isupper():
                return r.capitalize()
            return r.lower()
        text = re.sub(pat, _repl, text, flags=re.IGNORECASE)
    text = re.sub(r',\s*,+', ',', text)
    text = re.sub(r'\.\s*,+', '.', text)
    text = re.sub(r'\s{2,}', ' ', text)
    return text.strip()

class GuardrailViolationError(Exception):
    pass

def find_guardrail_violations(text):
    clean = re.sub(r'<[^>]+>', ' ', text or '')
    found = []
    if '\u2014' in clean or '--' in clean:
        found.append("em-dash/double-hyphen")
    for bw in BANNED_WORDS_LIST:
        if re.search(r'\b' + re.escape(bw) + r'\b', clean, re.IGNORECASE):
            found.append(bw)
    return found


# ── Multi-Source Feed Matrix ─────────────────────────────────────────────────
FEED_SOURCES = [
    {
        "id": "openai-official",
        "name": "OpenAI Official News",
        "url": "https://openai.com/news/rss.xml",
        "category": "ai-tools",
        "authorId": "justin-davis",
        "dateline": "SAN FRANCISCO",
        "type": "rss"
    },
    {
        "id": "google-ai-keyword",
        "name": "Google AI News",
        "url": "https://blog.google/technology/ai/rss/",
        "category": "search-ai",
        "authorId": "justin-davis",
        "dateline": "MOUNTAIN VIEW, Calif.",
        "type": "rss"
    },
    {
        "id": "theverge-ai",
        "name": "The Verge AI Wire",
        "url": "https://www.theverge.com/rss/ai-artificial-intelligence/index.xml",
        "category": "ai-tools",
        "authorId": "justin-davis",
        "dateline": "NEW YORK",
        "type": "atom"
    },
    {
        "id": "arstechnica-tech",
        "name": "Ars Technica Technology Lab",
        "url": "https://feeds.arstechnica.com/arstechnica/technology-lab",
        "category": "ai-tools",
        "authorId": "justin-davis",
        "dateline": "SAN FRANCISCO",
        "type": "rss"
    },
    {
        "id": "anthropic-wire",
        "name": "Anthropic Wire (Google News 1h)",
        "url": "https://news.google.com/rss/search?q=Anthropic+when:1h&hl=en-US&gl=US&ceid=US:en",
        "category": "ai-tools",
        "authorId": "justin-davis",
        "dateline": "SAN FRANCISCO",
        "type": "rss"
    },
    {
        "id": "frontier-models-wire",
        "name": "Frontier AI Models Wire (Google News 1h)",
        "url": "https://news.google.com/rss/search?q=%22GPT-5%22+OR+%22Claude%22+OR+%22Gemini+Flash%22+OR+%22Gemini+Pro%22+OR+%22Llama+4%22+OR+%22Mistral%22+when:1h&hl=en-US&gl=US&ceid=US:en",
        "category": "ai-tools",
        "authorId": "justin-davis",
        "dateline": "SAN FRANCISCO",
        "type": "rss"
    },
    {
        "id": "techmeme-breaking",
        "name": "Techmeme AI Wire",
        "url": "https://www.techmeme.com/feed.xml",
        "category": "search-ai",
        "authorId": "justin-davis",
        "dateline": "NEW YORK",
        "type": "rss"
    },
    {
        "id": "huggingface-blog",
        "name": "Hugging Face Research",
        "url": "https://huggingface.co/blog/feed.xml",
        "category": "ai-tools",
        "authorId": "justin-davis",
        "dateline": "NEW YORK",
        "type": "atom"
    },
    {
        "id": "google-search-central",
        "name": "Google Search Central",
        "url": "https://feeds.feedburner.com/blogspot/amDG",
        "category": "search-ai",
        "authorId": "elena-chen",
        "dateline": "MOUNTAIN VIEW, Calif.",
        "type": "rss"
    },
    {
        "id": "seroundtable-main",
        "name": "Search Engine Roundtable",
        "url": "https://www.seroundtable.com/index.xml",
        "category": "local-business",
        "authorId": "molly-perkins",
        "dateline": "NEW YORK",
        "type": "rss"
    },
    {
        "id": "google-gbp-wire",
        "name": "Google Business Profile Breaking Wire",
        "url": "https://news.google.com/rss/search?q=%22Google+Business+Profile%22+OR+%22Google+Maps%22+local+when:24h&hl=en-US&gl=US&ceid=US:en",
        "category": "local-business",
        "authorId": "molly-perkins",
        "dateline": "MOUNTAIN VIEW, Calif.",
        "type": "rss"
    },
    {
        "id": "google-local-pack-wire",
        "name": "Local SEO & Map Pack Wire",
        "url": "https://news.google.com/rss/search?q=%22Local+SEO%22+OR+%22Local+Pack%22+OR+%22Local+Services+Ads%22+when:24h&hl=en-US&gl=US&ceid=US:en",
        "category": "local-business",
        "authorId": "molly-perkins",
        "dateline": "SAN FRANCISCO",
        "type": "rss"
    }
]

# ── Visual Diversity Image Pools (Categorized) ───────────────────────────────
IMAGE_POOLS = {
    "ai-tools": [
        "/news/mcp-agent-architecture.jpg",
        "/news/voice-ai-latency.jpg",
        "/news/contractor-video-seo.jpg",
        "/news/crm-automation-blueprint.jpg"
    ],
    "search-ai": [
        "/news/barcelona-search-conference.jpg",
        "/news/google-core-update.jpg",
        "/news/google-ai-overview-local.jpg",
        "/news/geo-entity-optimization.jpg",
        "/news/schema-graph-entity.jpg"
    ],
    "voice-lead-response": [
        "/news/telephony-speed-to-lead.jpg",
        "/news/cloud-voip-telecom.jpg",
        "/news/local-whisper-telecom.jpg"
    ],
    "local-business": [
        "/news/local-citation-audit.jpg",
        "/news/ai-review-analysis.jpg",
        "/news/programmatic-seo-guidelines.jpg"
    ]
}

# ── AI Entity Relevance Whitelist ────────────────────────────────────────────
AI_KEYWORDS_REGEX = re.compile(
    r'\b(OpenAI|Anthropic|Google|DeepMind|Gemini|Claude|GPT|GPT-4|GPT-5|'
    r'Llama|Mistral|Hugging Face|Transformer|Weights|Benchmark|Reasoning|'
    r'Search Central|Algorithm|Core Update|Voice AI|Speed-to-Lead|'
    r'Telephony|LLM|Agentic|Fine-Tuning|Multimodal|Sora|DeepSeek|Qwen|NVIDIA|'
    r'Google Business Profile|GBP|Google Maps|Local SEO|Local Pack|Map Pack|'
    r'Local Services Ads|AEO|GEO|Perplexity|SearchGPT|Generative Engine)\b',
    re.IGNORECASE
)

# Block retail stock-picking clickbait and off-topic political stories
WIRE_SPAM_BLOCK_REGEX = re.compile(
    r'(the motley fool|should you buy|winning ai stocks|dip-buy zone|'
    r'stock will be worth|stocks to double up|stock\'s price in 1 year|'
    r'buybacks at a rate|news\.com\.au|\balbo\b|buy alphabet stock|'
    r'buy anthropic near)',
    re.IGNORECASE
)

# ── Auto-Repair & Sanitization Engine ────────────────────────────────────────
def auto_repair_title(raw_title, feed_name=""):
    """Repairs messy feed titles into clean, journalistic AP headlines."""
    if not raw_title:
        return "Frontier AI Operational Intelligence and Performance Benchmarks"

    # 1. Unescape all HTML entities (&amp;, &lt;, &#39;, etc.) and strip zero-width chars
    t = html.unescape(raw_title).replace('\u200b', '').replace('\ufeff', '')
    # 2. Strip HTML tags
    t = re.sub(r'<[^>]+>', ' ', t)
    # 3. Normalize quotes and dashes
    t = t.replace('’', "'").replace('‘', "'").replace('“', '"').replace('”', '"').replace('\u2014', ' - ').replace('\u2013', ' - ')
    # 4. Strip noise prefixes e.g. [Breaking], [News], (Update), PSA:
    t = re.sub(r'^(?:\[[^\]]+\]|\([^\)]+\)|psa:\s*|review:\s*)\s*', '', t, flags=re.IGNORECASE)
    # 5. Strip publication trailing suffixes (e.g. " - The Verge", " | TechCrunch", " - OpenAI")
    t = re.sub(r'\s*[-\u2013\u2014|]\s*(The Verge|TechCrunch|VentureBeat|OpenAI|Google Blog|Hacker News|Reddit|Ars Technica|Wired|Reuters|Bloomberg|Search Engine Land|Search Engine Roundtable)\s*$', '', t, flags=re.IGNORECASE)
    # 6. Strip trailing ellipses/truncated words and leading/trailing punctuation
    t = re.sub(r'(\s+(and|or|of|the|a|in|for|with|to))?\s*\.{2,}$', '', t, flags=re.IGNORECASE)
    t = re.sub(r'\s*-\s*[A-Za-z0-9\s]{1,25}\s+Blog\s*$', '', t, flags=re.IGNORECASE)
    t = re.sub(r'^[\[\(\"\'\s]+|[\]\)\"\'\s]+$', '', t)
    t = ' '.join(t.split())

    # 7. Check if title ends with a question mark; if so, convert from question to journalistic report
    if t.endswith('?'):
        t = re.sub(r'^(Why|How|What|Can|Does|Is|Will|Should)\s+', '', t, flags=re.IGNORECASE)
        t = t.rstrip('?').strip()
        t = f"Analysis: {t.capitalize()}"

    # 8. Ensure length is between 25 and 115 characters
    if len(t) < 25:
        t = f"{t}: Architecture and Benchmark Analysis"
    if len(t) > 115:
        cutoff = t[:112].rfind(' ')
        t = t[:cutoff if cutoff > 70 else 112].strip()

    return t

def auto_repair_deck(raw_summary, title, source_name):
    """Auto-repairs summary into a clean 100-180 character deck."""
    s = html.unescape(raw_summary or '')
    s = re.sub(r'<[^>]+>', ' ', s)
    s = s.replace('’', "'").replace('‘', "'").replace('“', '"').replace('”', '"')
    s = ' '.join(s.split())

    # Discard non-informative teasers
    lowered = s.lower()
    if len(s) < 40 or lowered.startswith(('read more', 'click here', 'continue reading', 'submitted by', 'view comments')):
        s = f"Official operational release from {source_name} detailing {title} and its performance benchmarks across commercial AI systems."

    if len(s) > 180:
        cutoff = s[:175].rfind(' ')
        s = s[:cutoff if cutoff > 120 else 172] + "..."

    return s

def auto_repair_slug(title, existing_slugs):
    """Generates guaranteed valid, unique, lowercase alphanumeric-hyphen slug."""
    t = title.replace("'", "").replace('"', "")
    s = re.sub(r'[^a-z0-9\s-]', '', t.lower())
    s = re.sub(r'[\s-]+', '-', s).strip('-')
    if len(s) < 12:
        s = f"ai-update-{s}"
    s = s[:55].rstrip('-')
    base = s
    count = 2
    while s in existing_slugs:
        s = f"{base[:48]}-v{count}"
        count += 1
    return s

def auto_repair_date(raw_date):
    """Parses any date format into compliant ISO 8601 string; falls back to now."""
    if raw_date:
        for fmt in (
            '%Y-%m-%dT%H:%M:%SZ',
            '%Y-%m-%dT%H:%M:%S%z',
            '%a, %d %b %Y %H:%M:%S %Z',
            '%a, %d %b %Y %H:%M:%S %z',
            '%Y-%m-%d %H:%M:%S',
            '%Y-%m-%d'
        ):
            try:
                dt = datetime.strptime(raw_date.strip(), fmt)
                if not dt.tzinfo:
                    dt = dt.replace(tzinfo=timezone.utc)
                return dt.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
            except Exception:
                continue
    return datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')

def tokenize_title(title):
    words = re.findall(r'[a-z0-9]+', title.lower())
    stopwords = {'the', 'a', 'an', 'in', 'on', 'of', 'to', 'for', 'and', 'or', 'is', 'are', 'with', 'by', 'at', 'from', 'as', 'new', 'ai'}
    return set(w for w in words if w not in stopwords and len(w) > 2)

def jaccard_similarity(set_a, set_b):
    if not set_a or not set_b:
        return 0.0
    return len(set_a & set_b) / len(set_a | set_b)

def canonical_url_hash(url):
    parsed = urllib.parse.urlparse(url)
    q_pairs = urllib.parse.parse_qsl(parsed.query)
    clean_pairs = [(k, v) for k, v in q_pairs if not k.startswith('utm_') and k not in ('fbclid', 'gclid', 'ocid')]
    clean_query = urllib.parse.urlencode(clean_pairs)
    clean_url = urllib.parse.urlunparse((parsed.scheme, parsed.netloc, parsed.path, parsed.params, clean_query, ''))
    return hashlib.md5(clean_url.strip().lower().encode('utf-8')).hexdigest()

# ── SQLite Persistent Dedup Engine ───────────────────────────────────────────
class DedupDatabase:
    def __init__(self, db_path):
        self.db_path = db_path
        self._init_db()

    def _init_db(self):
        with sqlite3.connect(self.db_path) as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS seen_articles (
                    url_hash TEXT PRIMARY KEY,
                    raw_url TEXT,
                    title TEXT,
                    normalized_title TEXT,
                    source_name TEXT,
                    first_seen_at TEXT,
                    published_to_site INTEGER DEFAULT 0
                )
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_norm_title ON seen_articles(normalized_title)")
            conn.commit()

    def is_duplicate(self, url, title):
        url_hash = canonical_url_hash(url)
        title_tokens = tokenize_title(title)
        norm_title = re.sub(r'[^a-z0-9]', '', title.lower())

        with sqlite3.connect(self.db_path) as conn:
            cur = conn.cursor()
            # 1. Exact URL hash match
            cur.execute("SELECT 1 FROM seen_articles WHERE url_hash = ?", (url_hash,))
            if cur.fetchone():
                return True, "Exact URL match"

            # 2. Exact normalized title match
            cur.execute("SELECT 1 FROM seen_articles WHERE normalized_title = ?", (norm_title,))
            if cur.fetchone():
                return True, "Exact title match"

            # 3. Fuzzy Jaccard token overlap against recently published articles
            cur.execute("SELECT title FROM seen_articles WHERE published_to_site = 1 ORDER BY first_seen_at DESC LIMIT 50")
            for (seen_title,) in cur.fetchall():
                seen_tokens = tokenize_title(seen_title)
                score = jaccard_similarity(title_tokens, seen_tokens)
                if score >= 0.65:
                    return True, f"Fuzzy title overlap ({int(score*100)}% with '{seen_title[:40]}...')"

        return False, None

    def record_seen(self, url, title, source_name, published=False):
        url_hash = canonical_url_hash(url)
        norm_title = re.sub(r'[^a-z0-9]', '', title.lower())
        now_iso = datetime.now(timezone.utc).isoformat()
        with sqlite3.connect(self.db_path) as conn:
            conn.execute("""
                INSERT OR REPLACE INTO seen_articles (url_hash, raw_url, title, normalized_title, source_name, first_seen_at, published_to_site)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (url_hash, url, title, norm_title, source_name, now_iso, 1 if published else 0))
            conn.commit()

    def seed_from_existing_articles(self, articles_ts_content):
        slug_matches = re.findall(r"slug:\s*['\"]([^'\"]+)['\"]", articles_ts_content)
        title_matches = re.findall(r"title:\s*['\"]([^'\"]+)['\"]", articles_ts_content)
        count = 0
        for slug, title in zip(slug_matches, title_matches):
            dummy_url = f"https://aine.ws/news/{slug}"
            self.record_seen(dummy_url, title, "existing-archive", published=True)
            count += 1
        return count

# ── Feed Network Fetcher ─────────────────────────────────────────────────────
def fetch_feed(url):
    req = urllib.request.Request(
        url,
        headers={
            'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'
        }
    )
    for ctx in (_SSL_CTX, _UNVERIFIED_CTX):
        try:
            with urllib.request.urlopen(req, timeout=10, context=ctx) as response:
                return response.read()
        except Exception:
            continue
    return None

def parse_feed_items(raw_xml):
    items = []
    if not raw_xml:
        return items
    try:
        root = ET.fromstring(raw_xml)
        # Check standard RSS channel
        channel = root.find('channel')
        if channel is not None:
            for item in channel.findall('item'):
                title = item.findtext('title') or ''
                link = item.findtext('link') or ''
                description = item.findtext('description') or ''
                pubDate = item.findtext('pubDate') or ''
                if title and link:
                    items.append({
                        'title': title.strip(),
                        'link': link.strip(),
                        'summary': description.strip(),
                        'published': pubDate.strip()
                    })
            return items

        # Check Atom format
        for entry in root.findall('{http://www.w3.org/2005/Atom}entry'):
            title = entry.findtext('{http://www.w3.org/2005/Atom}title') or ''
            link_tag = entry.find('{http://www.w3.org/2005/Atom}link')
            link = link_tag.attrib.get('href', '') if link_tag is not None else ''
            summary = entry.findtext('{http://www.w3.org/2005/Atom}summary') or entry.findtext('{http://www.w3.org/2005/Atom}content') or ''
            pubDate = entry.findtext('{http://www.w3.org/2005/Atom}published') or entry.findtext('{http://www.w3.org/2005/Atom}updated') or ''
            if title and link:
                items.append({
                    'title': title.strip(),
                    'link': link.strip(),
                    'summary': summary.strip(),
                    'published': pubDate.strip()
                })
    except Exception as e:
        print(f"Warning: XML parsing error: {e}", file=sys.stderr)
    return items

# ── You.com Real-Time News API Fetcher ───────────────────────────────────────
def fetch_you_news(query, limit=5):
    """
    Fetches real-time breaking news stories directly from the You.com Search API.
    Uses freshness: day to surface breaking developments across Bloomberg, WSJ, and Reuters.
    Gracefully returns [] if YOU_API_KEY/YDC_API_KEY is absent or tripped on HTTP 401/402.
    """
    if "you" in _DISABLED_PROVIDERS:
        return []
    api_key = (os.environ.get("YOU_API_KEY") or os.environ.get("YDC_API_KEY") or "").strip()
    if not api_key:
        return []

    url = "https://ydc-index.io/v1/search"
    payload = {
        "query": query,
        "count": limit,
        "freshness": "day"
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "X-API-Key": api_key,
            "Content-Type": "application/json",
            "User-Agent": "AINE-Newsroom/1.0"
        }
    )
    items = []
    try:
        res_payload = _urlopen_json(req, timeout=12)
        results = res_payload.get("results", {}).get("web", [])
        for r in results:
            title = r.get("title", "").strip()
            link = r.get("url", "").strip()
            desc = r.get("description", "") or r.get("snippet", "")
            pub = r.get("page_age") or datetime.now(timezone.utc).isoformat()
            if title and link:
                items.append({
                    "title": title,
                    "link": link,
                    "summary": desc.strip(),
                    "published": str(pub)
                })
        return items
    except urllib.error.HTTPError as e:
        if e.code in (401, 402):
            _trip_provider("you", f"Search API HTTP {e.code}")
        else:
            print(f"Notice: You.com Search API HTTP {e.code} for '{query}'", file=sys.stderr)
    except Exception as e:
        print(f"Notice: You.com Search API attempt failed for '{query}': {e}", file=sys.stderr)
    return items

# ── Hacker News Real-Time AI Firehose ─────────────────────────────────────────
def fetch_hn_ai_news(limit=5, min_points=25):
    """
    Fetches high-signal AI discussions upvoted by the Hacker News community.
    Guarantees stories have verified human reader interest before ingestion.
    """
    url = f"https://hn.algolia.com/api/v1/search_by_date?tags=story&query=OpenAI+OR+Anthropic+OR+LLM+OR+AI&numericFilters=points>{min_points}&hitsPerPage={limit}"
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "AINE-Newsroom/1.0"
        }
    )
    items = []
    for ctx in (_SSL_CTX, _UNVERIFIED_CTX):
        try:
            with urllib.request.urlopen(req, timeout=10, context=ctx) as response:
                payload = json.loads(response.read().decode("utf-8"))
                hits = payload.get("hits", [])
                for h in hits:
                    title = h.get("title", "").strip()
                    link = h.get("url") or f"https://news.ycombinator.com/item?id={h.get('objectID')}"
                    pts = h.get("points", 0)
                    summary = f"Community discussion with {pts} upvotes on Hacker News regarding {title}."
                    pub = h.get("created_at") or datetime.now(timezone.utc).isoformat()
                    if title and link:
                        items.append({
                            "title": title,
                            "link": link,
                            "summary": summary,
                            "published": str(pub)
                        })
                return items
        except Exception as e:
            print(f"Notice: Hacker News API fetch failed: {e}", file=sys.stderr)
            continue
    return items

# ── Visual Diversity Image Selector ──────────────────────────────────────────
def pick_diverse_image(category, recent_images, story_title=""):
    editorial_dir = os.path.join(PUBLIC_DIR, "news", "editorial")
    all_editorial = []
    if os.path.exists(editorial_dir):
        all_editorial = [f"/news/editorial/{f}" for f in os.listdir(editorial_dir) if f.endswith(('.jpg', '.png'))]
    
    base_pool = IMAGE_POOLS.get(category, IMAGE_POOLS['ai-tools'])
    full_pool = all_editorial + base_pool
    recent_set = set(recent_images[:30])
    
    # Try topic keyword match first from unused images
    words = re.findall(r'[a-z0-9]+', (story_title or "").lower())
    for w in words:
        if len(w) > 4:
            matched = [img for img in full_pool if w in img.lower() and img not in recent_set]
            if matched:
                return matched[0]
                
    # Fallback to any unused candidate
    candidates = [img for img in full_pool if img not in recent_set]
    if candidates:
        return candidates[0]
    return base_pool[0]

# ── Auto-Repair Article Synthesizer ──────────────────────────────────────────
def synthesize_and_repair_article(item, feed_source, existing_slugs, recent_images):
    """
    Transforms any raw, broken, or unformatted feed story into a 100% compliant,
    fully validated NewsArticle object ready for immediate Google indexing.
    """
    # 1. Auto-repair title
    repaired_title = auto_repair_title(item['title'], feed_source['name'])

    # 2. Auto-repair deck
    repaired_deck = auto_repair_deck(item['summary'], repaired_title, feed_source['name'])

    # 3. Auto-repair slug
    repaired_slug = auto_repair_slug(repaired_title, existing_slugs)

    # 4. Auto-repair date
    repaired_date = auto_repair_date(item.get('published'))

    # 5. Pick diverse, non-adjacent image
    chosen_image = pick_diverse_image(feed_source['category'], recent_images, repaired_title)

    dateline = feed_source.get('dateline', 'WILMINGTON, Del.')
    source_name = feed_source['name']

    # 6. Generate 3 informative, story-specific takeaways
    repaired_title = re.sub(r'\s+-\s+(?:WSJ|Reuters|Bloomberg|TechCrunch|CNBC|The Verge|Wikipedia)$', '', repaired_title).strip()
    takeaways = [
        f"Primary reporting tracked by AINE.WS Newsroom ({source_name}).",
        f"Key focus: {repaired_deck[:110]}...",
        "Full technical documentation and release notes are linked in the primary sources below."
    ]

    # 7. Determine Editorial Tier & Angle
    slug_hash = abs(hash(repaired_slug))
    is_opinion = (slug_hash % 6 == 0) and not any(term in repaired_title.lower() for term in ['roundup', 'announces', 'releases'])
    if is_opinion and not repaired_title.startswith(("Analysis:", "Perspective:", "Opinion:")):
        repaired_title = f"Analysis: {repaired_title}"

    is_deep_topic = any(k in repaired_title.lower() for k in ['audit', 'vs', 'comparison', 'architecture', 'breakdown', 'report', 'benchmark', 'study'])
    is_tier_2 = is_deep_topic or is_opinion or feed_source.get('id') in ['google-search-central', 'seroundtable-main', 'arstechnica-tech']
    
    tier_label = "Tier 2 (Deep Dive)" if is_tier_2 else "Tier 1 (Breaking Wire)"
    min_word_target = 1000 if is_tier_2 else 550
    word_prompt_guidance = "Write a complete, deeply researched 1,100 to 1,400 word technical deep dive" if is_tier_2 else "Write a complete, tight 650 to 850 word breaking news report"

    opinion_prompt_note = ""
    if is_opinion:
        opinion_prompt_note = """
EDITORIAL PERSPECTIVE: This is an analytical opinion column. Take a sharp, reasoned, contrarian stance. Question marketing hype, examine hidden economic friction or vendor lock-in, and present a pragmatic counter-intuitive perspective. Strictly avoid political, religious, or cultural topics: stay strictly focused on business, software architecture, engineering, and economics.
"""

    system_prompt = f"""You are an investigative tech reporter at AI News (aine.ws).
Voice: Authoritative, practical, direct (Stratechery meets Reuters).
STRICT RULES:
1. NEVER use em dashes or double hyphens anywhere. Use colons, commas, parentheses, or separate sentences.
2. ABSOLUTE FACTUAL INTEGRITY: Strictly zero made up data, fake quotes, imaginary research studies, fictional benchmarks, or invented statistics. Ground every claim in the provided source material and documented industry realities.
3. ANTI-REPETITION MANDATE: Strictly avoid formulaic, canned boilerplate phrasing. If pricing, release dates, or benchmark metrics are unknown or absent from the source, do NOT repeat generic formulas like 'The company has not yet published official pricing'. Instead, vary phrasing naturally across stories: 'Enterprise licensing terms remain undisclosed', 'Contract rates are currently negotiated behind closed doors', 'Public pricing has not been detailed in official release notes', 'Procurement costs will depend on volume agreements', or 'Commercial terms remain under wraps'.
4. NEVER use banned words: unlock, embark, delve, tapestry, vibrant, realm, excels, vital, comprehensive, intricate, pivotal, moreover, arguably, notably, beacon, revolutionize, dive into, 64-node, 81-node, 121-node, proximity wall, decay cliff, algorithmic velocity, coordinate stacking, multi-entity mesh.
5. Every <h2> and <h3> must be a clear question ending with a question mark (?).
6. Immediately after every <h2> or <h3> question heading, the first <p> MUST start with a standalone 2-sentence answer that Google AI Overviews, Perplexity, and ChatGPT can quote directly.
7. Include an HTML <table> or structured specification box.
8. Required depth: {word_prompt_guidance}. Fully finish all sections and close all HTML tags cleanly.
{opinion_prompt_note}
"""
    user_prompt = f"""{word_prompt_guidance} on '{repaired_title}'.
Source: {source_name}
Link: {item['link']}
Context / Deck: {repaired_deck}
Dateline: {dateline}
Follow the 6-point completeness foundation:
1) Direct lead (who, what, when).
2) Catalyst (why now).
3) Core verified evidence.
4) Operational impact (who wins, who loses).
5) Skeptical reality check (hurdles or trade-offs).
6) Outlook and primary source context.
Close all HTML tags cleanly."""

    generated_html = ask_finest_generator(system_prompt, user_prompt)
    if not generated_html:
        # Retry with direct prompt on fallback
        generated_html = ask_finest_generator(system_prompt, f"{word_prompt_guidance} on: {repaired_title}. Context: {repaired_deck}. Output clean HTML.")

    if not generated_html:
        raise ValueError(f"Failed to generate story content for '{repaired_title}' after multiple attempts.")

    dangling_patterns = [
        r'<p>\s*(?:Here(?: is|\'s) the (?:sequence|build order|structure|breakdown)[^<]*)\s*</p>\s*$',
        r'<p>\s*(?:The structure that works every time:?)\s*</p>\s*$'
    ]
    for pat in dangling_patterns:
        generated_html = re.sub(pat, '', generated_html, flags=re.IGNORECASE)

    content_html = generated_html.strip()
    clean_words = len(re.sub(r'<[^>]+>', ' ', content_html).split())

    # AUTONOMOUS CONTINUATION LOOP: Ensure completeness according to Tier
    if clean_words < min_word_target:
        print(f"[*] Story '{repaired_title}' is {clean_words} words (target: {min_word_target}+ for {tier_label}). Triggering Expansion Pass...")
        if is_tier_2:
            continuation_prompt = f"""Here is our journalistic tech report on '{repaired_title}' so far ({clean_words} words):
{content_html[-1200:]}

Continue seamlessly from where this left off. Add:
1) An HTML <table> comparing technical architectures, operational trade-offs, or cost structures
2) In-depth enterprise implementation hurdles, data governance, and compliance considerations
3) Concrete 12-month industry outlook and tactical guidance for operators
4) Concluding summary
Close all HTML tags cleanly. Output only continuation HTML. No em dashes."""
        else:
            continuation_prompt = f"""Here is our breaking wire report on '{repaired_title}' so far ({clean_words} words):
{content_html[-1000:]}

Continue seamlessly from where this left off. Ensure the story is completely finished with:
1) Concrete operational impact for businesses and engineers
2) Forward outlook and primary source reference
Close all HTML tags cleanly. Output only continuation HTML. No em dashes."""

        cont_html = ask_finest_generator(system_prompt, continuation_prompt)
        if cont_html:
            cont_clean = re.sub(r'^```html\s*', '', cont_html).replace('```', '').strip()
            content_html = content_html + "\n\n" + cont_clean
            clean_words = len(re.sub(r'<[^>]+>', ' ', content_html).split())
            print(f"[✓] Auto-Expanded Story: Successfully reached {clean_words} words ({tier_label})!")

    # Auto-Balance and Close any open HTML tags cleanly
    from html.parser import HTMLParser
    class TagValidator(HTMLParser):
        def __init__(self):
            super().__init__()
            self.stack = []
        def handle_starttag(self, tag, attrs):
            if tag not in ['img', 'br', 'hr', 'input']:
                self.stack.append(tag)
        def handle_endtag(self, tag):
            if tag in ['img', 'br', 'hr', 'input']: return
            if self.stack and self.stack[-1] == tag:
                self.stack.pop()

    validator = TagValidator()
    validator.feed(content_html)
    while validator.stack:
        tag_to_close = validator.stack.pop()
        content_html += f"</{tag_to_close}>"

    # Ensure clean ending block tag
    if not any(content_html.endswith(end) for end in ['</p>', '</table>', '</ul>', '</ol>', '</article>', '</div>']):
        content_html += "</p>"

    # Deterministic editorial clean: 0 API credits, 0 extra LLM calls, 100% reliable
    repaired_title = clean_editorial_text(repaired_title)
    repaired_deck = clean_editorial_text(repaired_deck)
    content_html = clean_editorial_text(content_html)
    clean_words = len(re.sub(r'<[^>]+>', ' ', content_html).split())

    # Check for any persistent banned terms; purge deterministically without calling LLM
    violations = find_guardrail_violations(repaired_title + " " + repaired_deck + " " + content_html)
    if violations:
        print(f"[*] Deterministic fallback cleaning flagged terms {violations} on '{repaired_title}'")
        for v in violations:
            if v != "em-dash/double-hyphen":
                content_html = re.sub(r'\b' + re.escape(v) + r'\b', '', content_html, flags=re.IGNORECASE)
                repaired_title = re.sub(r'\b' + re.escape(v) + r'\b', '', repaired_title, flags=re.IGNORECASE)
                repaired_deck = re.sub(r'\b' + re.escape(v) + r'\b', '', repaired_deck, flags=re.IGNORECASE)
        content_html = clean_editorial_text(content_html)
        clean_words = len(re.sub(r'<[^>]+>', ' ', content_html).split())
        violations = find_guardrail_violations(repaired_title + " " + repaired_deck + " " + content_html)

    if violations:
        # Ultimate fallback for any stubborn em dashes or hyphens
        content_html = content_html.replace('\u2014', ', ').replace('\u2013', ', ').replace('--', ', ')
        violations = find_guardrail_violations(repaired_title + " " + repaired_deck + " " + content_html)

    if violations:
        raise GuardrailViolationError(f"Editorial guardrail violation persisted ({violations}) on '{repaired_title}'")
    if clean_words < (min_word_target - 100):
        raise GuardrailViolationError(f"Word count guardrail failed ({clean_words} < {min_word_target}) on '{repaired_title}'")

    reading_time = max(4, round(clean_words / 225))

    article = {
        "id": f"wire-{int(datetime.now().timestamp())}",
        "slug": repaired_slug,
        "title": repaired_title,
        "deck": repaired_deck,
        "category": feed_source['category'],
        "authorId": feed_source['authorId'],
        "publishedAt": repaired_date,
        "updatedAt": repaired_date,
        "readingTimeMinutes": reading_time,
        "featuredImage": chosen_image,
        "featuredImageCaption": f"AINE.WS Newsroom analysis referencing {source_name}.",
        "isBreaking": True,
        "isFeatured": False,
        "keyTakeaways": takeaways,
        "contentHtml": content_html,
        "sources": [
            {
                "name": source_name,
                "url": item['link'],
                "context": "Primary wire disclosure."
            }
        ]
    }

    article["_clean_words"] = clean_words
    return article

def format_article_ts(art):
    takeaways_json = json.dumps(art["keyTakeaways"], indent=6)
    takeaways_formatted = takeaways_json.replace('\n', '\n    ')
    sources_str = "[\n" + ",\n".join(
        f"""      {{ name: {json.dumps(s['name'])}, url: {json.dumps(s['url'])}, context: {json.dumps(s['context'])} }}"""
        for s in art["sources"]
    ) + "\n    ]"
    safe_html = art["contentHtml"].replace("\\", "\\\\").replace("`", "\\`").replace("${", "\\${")
    return f"""  {{
    id: {json.dumps(art["id"])},
    slug: {json.dumps(art["slug"])},
    title: {json.dumps(art["title"])},
    deck: {json.dumps(art["deck"])},
    category: {json.dumps(art["category"])},
    authorId: {json.dumps(art["authorId"])},
    publishedAt: {json.dumps(art["publishedAt"])},
    updatedAt: {json.dumps(art["updatedAt"])},
    readingTimeMinutes: {art["readingTimeMinutes"]},
    featuredImage: {json.dumps(art["featuredImage"])},
    featuredImageCaption: {json.dumps(art["featuredImageCaption"])},
    isBreaking: {str(art["isBreaking"]).lower()},
    isFeatured: {str(art["isFeatured"]).lower()},
    keyTakeaways: {takeaways_formatted},
    contentHtml: `{safe_html}`,
    sources: {sources_str}
  }}"""

# ── Instant Multi-Engine Search Indexing ──────────────────────────────────────
def push_search_engine_indexing(new_articles):
    if not new_articles:
        return
    host = "aine.ws"
    key = "e4b98c3641774d8bb23a5cfc02b38914"
    url_list = [f"https://{host}/news/{art['category']}/{art['slug']}" for art in new_articles] + [
        f"https://{host}/",
        f"https://{host}/news-sitemap.xml",
        f"https://{host}/sitemap.xml"
    ]
    payload = json.dumps({
        "host": host,
        "key": key,
        "keyLocation": f"https://{host}/{key}.txt",
        "urlList": url_list
    }).encode('utf-8')

    # 1. IndexNow API (Bing, Yandex, Seznam, Naver)
    endpoints = [
        "https://api.indexnow.org/indexnow",
        "https://www.bing.com/indexnow"
    ]
    for ep in endpoints:
        req = urllib.request.Request(
            ep,
            data=payload,
            headers={"Content-Type": "application/json; charset=utf-8", "User-Agent": "AINE.WS Indexing Bot/1.0"}
        )
        try:
            with urllib.request.urlopen(req, timeout=5, context=_UNVERIFIED_CTX) as resp:
                print(f"IndexNow notification sent to {ep}: HTTP {resp.status} for {len(url_list)} URLs.")
        except Exception as e:
            print(f"Notice: IndexNow ping to {ep} skipped: {e}")

    # 2. Google Sitemap Pings
    sitemaps = [f"https://{host}/news-sitemap.xml", f"https://{host}/sitemap.xml"]
    for sm in sitemaps:
        ping_url = f"https://www.google.com/ping?sitemap={urllib.parse.quote(sm)}"
        try:
            req = urllib.request.Request(ping_url, headers={"User-Agent": "AINE.WS Indexing Bot/1.0"})
            with urllib.request.urlopen(req, timeout=5, context=_UNVERIFIED_CTX) as resp:
                print(f"Google sitemap ping sent for {sm}: HTTP {resp.status}")
        except Exception as e:
            print(f"Notice: Google sitemap ping for {sm}: {e}")

# ── Main Orchestration ───────────────────────────────────────────────────────
def main():
    dry_run = "--dry-run" in sys.argv
    limit = 2
    for i, arg in enumerate(sys.argv):
        if arg == "--limit" and i + 1 < len(sys.argv):
            limit = int(sys.argv[i + 1])

    print(f"==> AINE.WS Newsroom Wire Initialized (Dry-Run: {dry_run}, Ingestion Limit: {limit})")

    script_dir = os.path.dirname(os.path.abspath(__file__))
    repo_root = os.path.abspath(os.path.join(script_dir, ".."))
    articles_ts_path = os.path.join(repo_root, "src", "data", "articles.ts")
    db_path = os.path.join(script_dir, "news_dedup.db")

    if not os.path.exists(articles_ts_path):
        print(f"Error: articles.ts not found at {articles_ts_path}", file=sys.stderr)
        sys.exit(1)

    with open(articles_ts_path, "r", encoding="utf-8") as f:
        articles_content = f.read()

    # Initialize Dedup Database
    db = DedupDatabase(db_path)
    with sqlite3.connect(db_path) as conn:
        count = conn.execute("SELECT count(*) FROM seen_articles").fetchone()[0]
    if count == 0:
        seeded = db.seed_from_existing_articles(articles_content)
        print(f"Seeded SQLite Dedup Database with {seeded} existing articles.")

    # Get recent images and slugs
    recent_images = re.findall(r"featuredImage:\s*['\"]([^'\"]+)['\"]", articles_content)
    existing_slugs = set(re.findall(r"slug:\s*['\"]([^'\"]+)['\"]", articles_content))
    print(f"Audited recent image memory: {recent_images[:3]}")

    new_articles = []
    errors = []
    guardrail_failures = []
    health_file = os.path.join(script_dir, "wire_health_status.json")

    def write_health_status(status, note=""):
        payload = {
            "last_run_utc": datetime.now(timezone.utc).isoformat(),
            "status": status,
            "published_count": len(new_articles),
            "errors": errors[:10],
            "guardrail_failures": guardrail_failures[:10],
            "note": note
        }
        try:
            with open(health_file, "w", encoding="utf-8") as hf:
                json.dump(payload, hf, indent=2)
        except Exception:
            pass

    # 1. Real-Time You.com News API Ingestion (Env-Only, circuit-breaker protected)
    you_api_key = (os.environ.get("YOU_API_KEY") or os.environ.get("YDC_API_KEY") or "").strip()
    if you_api_key and "you" not in _DISABLED_PROVIDERS:
        print("\n[You.com Search API] Scanning live breaking daily news...")
        you_queries = [
            {
                "query": "Google Business Profile algorithm update OR Google Maps local search rankings",
                "name": "Local Search Desk",
                "category": "local-business",
                "authorId": "molly-perkins",
                "dateline": "MOUNTAIN VIEW, Calif."
            },
            {
                "query": "Frontier AI models OpenAI Anthropic Google breaking news",
                "name": "AI Industry Desk",
                "category": "ai-tools",
                "authorId": "justin-davis",
                "dateline": "SAN FRANCISCO"
            }
        ]
        for y_src in you_queries:
            if len(new_articles) >= limit or "you" in _DISABLED_PROVIDERS:
                break
            print(f"  -> Querying You.com for: '{y_src['query'][:45]}...'")
            y_items = fetch_you_news(y_src["query"], limit=3)
            for item in y_items:
                if len(new_articles) >= limit:
                    break
                if any(bad in (item.get("link", "") + " " + item.get("title", "")).lower() for bad in ["wikipedia.org", "wikipedia", "elfsight.com", "widget"]):
                    continue
                full_text = f"{item['title']} {item['summary']}"
                if not AI_KEYWORDS_REGEX.search(full_text) or WIRE_SPAM_BLOCK_REGEX.search(full_text):
                    continue
                is_dup, _ = db.is_duplicate(item['link'], item['title'])
                if is_dup:
                    continue
                try:
                    article_obj = synthesize_and_repair_article(item, y_src, existing_slugs, recent_images)
                    new_articles.append(article_obj)
                    recent_images.insert(0, article_obj['featuredImage'])
                    existing_slugs.add(article_obj['slug'])
                    if not dry_run: db.record_seen(item['link'], article_obj['title'], y_src['name'], published=True)
                    print(f"  + [INGESTED via You.com] {article_obj['title']} ({article_obj['slug']})")
                except GuardrailViolationError as ge:
                    print(f"  [!] GUARDRAIL FAILURE (You.com): {ge}")
                    guardrail_failures.append(str(ge))
                except Exception as e:
                    print(f"  -> Error repairing You.com story: {e}")
                    errors.append(f"You.com: {e}")

    # 2. Hacker News High-Signal AI Discussions (25+ Upvotes)
    if len(new_articles) < limit:
        print("\n[Hacker News API] Scanning community-verified AI discussions (25+ upvotes)...")
        hn_items = fetch_hn_ai_news(limit=4, min_points=25)
        hn_src = {
            "name": "Hacker News AI Community",
            "category": "ai-tools",
            "authorId": "justin-davis",
            "dateline": "SAN FRANCISCO",
            "id": "hn-ai-firehose"
        }
        for item in hn_items:
            if len(new_articles) >= limit:
                break
            is_dup, _ = db.is_duplicate(item['link'], item['title'])
            if is_dup:
                continue
            try:
                article_obj = synthesize_and_repair_article(item, hn_src, existing_slugs, recent_images)
                new_articles.append(article_obj)
                recent_images.insert(0, article_obj['featuredImage'])
                existing_slugs.add(article_obj['slug'])
                if not dry_run: db.record_seen(item['link'], article_obj['title'], hn_src['name'], published=True)
                print(f"  + [INGESTED via Hacker News] {article_obj['title']} ({article_obj['slug']})")
            except GuardrailViolationError as ge:
                print(f"  [!] GUARDRAIL FAILURE (Hacker News): {ge}")
                guardrail_failures.append(str(ge))
            except Exception as e:
                print(f"  -> Error repairing Hacker News story: {e}")
                errors.append(f"HN: {e}")

    # 3. Multi-Source RSS & Google News Wire Ingestion
    for feed in FEED_SOURCES:
        if len(new_articles) >= limit:
            break
        print(f"\n[Scanning] {feed['name']}...")
        raw_xml = fetch_feed(feed['url'])
        if not raw_xml:
            print(f"  -> Warning: Could not fetch {feed['name']}, skipping gracefully.")
            continue

        items = parse_feed_items(raw_xml)
        print(f"  -> Found {len(items)} feed items.")

        for item in items:
            # Check relevance
            full_text = f"{item['title']} {item['summary']}"
            if not AI_KEYWORDS_REGEX.search(full_text) or WIRE_SPAM_BLOCK_REGEX.search(full_text):
                continue

            # Check duplication
            is_dup, dup_reason = db.is_duplicate(item['link'], item['title'])
            if is_dup:
                continue

            try:
                # Run through the Auto-Repair Engine
                article_obj = synthesize_and_repair_article(item, feed, existing_slugs, recent_images)
                new_articles.append(article_obj)

                # Update local tracking
                recent_images.insert(0, article_obj['featuredImage'])
                existing_slugs.add(article_obj['slug'])
                if not dry_run: db.record_seen(item['link'], article_obj['title'], feed['name'], published=True)

                print(f"  [+] AUTO-REPAIRED & QUALIFIED: {article_obj['title']}")
                print(f"      Slug: {article_obj['slug']}")
                print(f"      Image: {article_obj['featuredImage']}")
                print(f"      Deck:  {article_obj['deck']}")
                break  # Advance to next feed for cross-source diversity

            except GuardrailViolationError as ge:
                print(f"  [!] GUARDRAIL FAILURE on '{item['title'][:30]}...': {ge}")
                guardrail_failures.append(str(ge))
                continue
            except Exception as e:
                print(f"  -> Notice: Candidate auto-repair error on '{item['title'][:30]}...': {e}")
                errors.append(f"{feed['name']}: {e}")
                continue

    if not new_articles:
        if guardrail_failures:
            write_health_status("GUARDRAIL_FAILURE", "Zero stories published due to editorial guardrail rejections.")
            print("\n[ALERT] CRITICAL: Zero stories published due to guardrail blocks!", file=sys.stderr)
            sys.exit(2)
        if errors:
            write_health_status("PIPELINE_ERROR", "Zero stories published due to runtime errors.")
            print("\n[ALERT] CRITICAL: Pipeline errors prevented all stories from publishing!", file=sys.stderr)
            sys.exit(1)
        write_health_status("OK_NO_NEW", "All monitored feeds are up to date. Zero duplicates detected.")
        print("\nAll monitored feeds are up to date. Zero duplicates detected.")
        return

    print(f"\nSuccessfully prepared and auto-repaired {len(new_articles)} new breaking story(ies).")

    if dry_run:
        print("\n[DRY RUN ACTIVE] Skipping disk write and git commit.")
        for art in new_articles:
            print(f"  - Title: {art['title']}")
            print(f"    Slug:  {art['slug']}")
            print(f"    Image: {art['featuredImage']}")
            print(f"    Deck:  {art['deck']}")
        return

    # Format and insert new articles at the top of articles.ts
    formatted_ts_chunks = [format_article_ts(art) for art in new_articles]
    insertion_block = ",\n".join(formatted_ts_chunks) + ",\n"

    marker = "export const ARTICLES: NewsArticle[] = [\n"
    if marker not in articles_content:
        write_health_status("PIPELINE_ERROR", "Target marker not found in articles.ts")
        print(f"Error: Target marker '{marker.strip()}' not found in articles.ts", file=sys.stderr)
        sys.exit(1)

    updated_content = articles_content.replace(marker, marker + insertion_block, 1)

    with open(articles_ts_path, "w", encoding="utf-8") as f:
        f.write(updated_content)

    for art in new_articles:
        record_publishing_ledger(art['title'], art['slug'], art.get('_clean_words', 700), "SUCCESS", category=art['category'])

    write_health_status("OK", f"Published {len(new_articles)} article(s) cleanly.")
    print(f"Published {len(new_articles)} auto-repaired article(s) to {articles_ts_path}!")

    # Push real-time indexing notifications to search engines
    push_search_engine_indexing(new_articles)

if __name__ == '__main__':
    main()
