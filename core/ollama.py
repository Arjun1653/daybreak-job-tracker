"""Structured requests to the local Ollama server."""

import json
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from django.conf import settings


class OllamaError(Exception):
    pass


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def structured_chat(system, content, schema, *, timeout, max_tokens):
    base_url = settings.DAYBREAK_OLLAMA_URL
    try:
        url = urlsplit(base_url)
        port = url.port
    except ValueError as exc:
        raise OllamaError("Configure a local Ollama address.") from exc
    if (url.scheme != "http" or url.hostname not in {"localhost", "127.0.0.1", "::1", "host.docker.internal"}
            or port == 0 or url.username or url.password or url.path.rstrip("/") or url.query or url.fragment):
        raise OllamaError("Configure a local Ollama address.")
    payload = {
        "model": settings.DAYBREAK_OLLAMA_MODEL, "stream": False, "format": schema,
        "options": {"temperature": 0, "num_ctx": 4096, "num_predict": max_tokens},
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": json.dumps(content, ensure_ascii=False)},
        ],
    }
    request = Request(base_url.rstrip("/") + "/api/chat", data=json.dumps(payload).encode(),
                      headers={"Content-Type": "application/json"})
    opener = build_opener(ProxyHandler({}), NoRedirects())
    try:
        with opener.open(request, timeout=timeout) as response:
            reply = json.loads(response.read(128 * 1024))
        if reply["done_reason"] != "stop":
            raise ValueError("Incomplete response")
        return json.loads(reply["message"]["content"])
    except HTTPError as exc:
        raise OllamaError(f"Ollama returned HTTP {exc.code}. Check that the configured model is installed.") from exc
    except (OSError, HTTPException) as exc:
        raise OllamaError("Ollama is unavailable or timed out. Check that the local server is running.") from exc
    except (ValueError, KeyError, TypeError) as exc:
        raise OllamaError("Ollama returned an incomplete or unreadable response.") from exc
