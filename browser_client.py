import json
import os
import subprocess
import time
from typing import Any, Dict, Optional

import requests

PINCHTAB_URL = os.environ.get("PINCHTAB_URL", "http://127.0.0.1:9867").rstrip("/")
PINCHTAB_CONFIG_PATH = os.environ.get("PINCHTAB_CONFIG", "/root/.pinchtab/config.json")
PINCHTAB_SERVICE = "/usr/local/bin/pinchtab-service"

_ACTIVE_TABS: Dict[str, str] = {}
_LAST_VOCAB: Dict[str, str] = {}


def _load_token() -> str:
    env_token = os.environ.get("PINCHTAB_TOKEN", "").strip()
    if env_token:
        return env_token
    try:
        with open(PINCHTAB_CONFIG_PATH, "r", encoding="utf-8") as f:
            return str(json.load(f).get("server", {}).get("token", "")).strip()
    except Exception:
        return ""


def _headers(session_key: str) -> Dict[str, str]:
    headers = {
        "Content-Type": "application/json",
        "X-Agent-Id": f"tg-bot-{session_key}",
    }
    token = _load_token()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _ensure_server() -> Optional[str]:
    """Ensure PinchTab server is reachable, attempting a local start if needed."""
    try:
        resp = requests.get(f"{PINCHTAB_URL}/health", headers=_headers("health"), timeout=3)
        if resp.status_code == 200:
            return None
    except requests.RequestException:
        pass

    if os.path.isfile(PINCHTAB_SERVICE) and os.access(PINCHTAB_SERVICE, os.X_OK):
        try:
            subprocess.run([PINCHTAB_SERVICE, "start"], capture_output=True, text=True, timeout=20)
            resp = requests.get(f"{PINCHTAB_URL}/health", headers=_headers("health"), timeout=5)
            if resp.status_code == 200:
                return None
        except Exception as exc:
            return f"Не удалось запустить PinchTab: {exc}"

    return "Сервер PinchTab недоступен на 127.0.0.1:9867."


def _request(method: str, path: str, session_key: str, **kwargs: Any) -> requests.Response:
    url = f"{PINCHTAB_URL}{path}"
    kwargs.setdefault("timeout", 45)
    headers = _headers(session_key)
    if "headers" in kwargs:
        headers.update(kwargs.pop("headers"))
    return requests.request(method, url, headers=headers, **kwargs)


def _close_tab(tab_id: str, session_key: str) -> None:
    if not tab_id:
        return
    try:
        _request("POST", f"/tabs/{tab_id}/close", session_key, timeout=5)
    except Exception:
        pass


def _navigate(url: str, session_key: str) -> Dict[str, Any]:
    prev_tab = _ACTIVE_TABS.pop(session_key, "")
    _LAST_VOCAB.pop(session_key, None)
    if prev_tab:
        _close_tab(prev_tab, session_key)

    resp = _request("POST", "/navigate", session_key, json={"url": url, "timeout": 45})
    data = resp.json() if resp.headers.get("content-type", "").startswith("application/json") else {"raw": resp.text}
    if resp.status_code >= 400:
        raise RuntimeError(data.get("error") or data.get("message") or resp.text or f"HTTP {resp.status_code}")

    tab_id = data.get("tabId", "")
    if tab_id:
        _ACTIVE_TABS[session_key] = tab_id
    return data


def _format_snapshot(data: Dict[str, Any]) -> str:
    title = data.get("title", "")
    url = data.get("url", "")
    header = f"URL: {url}\nTitle: {title}\n" if (url or title) else ""

    if isinstance(data.get("compact"), str) and data["compact"].strip():
        body = data["compact"].strip()
    elif isinstance(data.get("text"), str) and data["text"].strip():
        body = data["text"].strip()
    else:
        nodes = data.get("nodes") or []
        lines = []
        for n in nodes[:80]:
            ref = n.get("ref", "")
            role = n.get("role", "")
            name = (n.get("name") or n.get("text") or "").replace("\n", " ").strip()
            val = n.get("value")
            line = f"{ref} [{role}] {name!r}" if name else f"{ref} [{role}]"
            if val:
                line += f" value={val!r}"
            lines.append(line)
        body = "\n".join(lines) if lines else "(интерактивные элементы не найдены)"

    notice = data.get("idpiNotice") or data.get("idpiWarning")
    if notice:
        header += f"IDPI: {notice}\n"
    return (header + "\n" + body)[:7000]


def _get_text(tab_id: str, session_key: str, header_prefix: str = "") -> str:
    resp = _request("GET", f"/tabs/{tab_id}/text", session_key)
    data = resp.json() if resp.headers.get("content-type", "").startswith("application/json") else {"text": resp.text}
    if resp.status_code >= 400:
        raise RuntimeError(data.get("error") or data.get("message") or resp.text or f"HTTP {resp.status_code}")
    text = (data.get("text") or "").strip()
    route = data.get("route") or {}
    provider = route.get("usedProvider", "")
    meta = header_prefix
    if provider:
        meta += f"Provider: {provider}\n"
    if data.get("idpiWarning"):
        meta += f"IDPI Warning: {data['idpiWarning']}\n"
    return (meta + "\n" + text)[:7500] if meta else text[:7500]


def _get_snapshot(tab_id: str, session_key: str) -> str:
    resp = _request(
        "GET",
        f"/tabs/{tab_id}/snapshot",
        session_key,
        params={"filter": "interactive", "format": "compact", "maxTokens": 2000},
    )
    data = resp.json() if resp.headers.get("content-type", "").startswith("application/json") else {"text": resp.text}
    if resp.status_code >= 400:
        raise RuntimeError(data.get("error") or data.get("message") or resp.text or f"HTTP {resp.status_code}")
    vocab = resp.headers.get("X-PinchTab-Vocab") or data.get("vocabularyToken")
    if vocab:
        _LAST_VOCAB[session_key] = vocab
    return _format_snapshot(data)


def browser_action(
    action: str = "read",
    url: str = "",
    target: str = "",
    text: str = "",
    session_key: str = "default",
) -> str:
    """Execute a PinchTab browser action (read, snap, click, fill, type, press, scroll, close)."""
    err = _ensure_server()
    if err:
        return f"❌ {err}"

    act = (action or "read").strip().lower()
    url = (url or "").strip()
    target = (target or "").strip()
    text = text or ""

    try:
        if act == "close":
            tab_id = _ACTIVE_TABS.pop(session_key, "")
            _LAST_VOCAB.pop(session_key, None)
            if not tab_id:
                return "Активная вкладка уже закрыта."
            _close_tab(tab_id, session_key)
            return f"✅ Вкладка {tab_id} закрыта."

        nav_info = ""
        if url:
            if not url.startswith(("http://", "https://")):
                url = "https://" + url
            if any(h in url.lower() for h in ("://127.0.0.1:9867", "://localhost:9867", "://[::1]:9867")):
                return "❌ Навигация на порт управления PinchTab запрещена."
            nav = _navigate(url, session_key)
            route = nav.get("route") or {}
            nav_info = (
                f"URL: {nav.get('url', url)}\n"
                f"Title: {nav.get('title', '')}\n"
                f"Tab: {nav.get('tabId', '')} (route: {route.get('usedProvider', 'ghost-chrome')}, escalated={route.get('escalated')})\n"
            )

        tab_id = _ACTIVE_TABS.get(session_key, "")
        if not tab_id:
            return "❌ Нет открытой вкладки. Передай url и action='read' или action='snap'."

        if act == "read":
            content = _get_text(tab_id, session_key, header_prefix=nav_info)
            if url:
                _ACTIVE_TABS.pop(session_key, None)
                _LAST_VOCAB.pop(session_key, None)
                _close_tab(tab_id, session_key)
            return content

        if act == "snap":
            return _get_snapshot(tab_id, session_key)

        if act in ("click", "fill", "type", "press", "scroll"):
            payload: Dict[str, Any] = {"kind": act}
            if act == "press":
                payload["key"] = text.strip() or target or "Enter"
            elif act == "scroll":
                if target:
                    payload["selector"] = target
                else:
                    try:
                        payload["scrollY"] = int(text.strip()) if text.strip() else 600
                    except ValueError:
                        payload["scrollY"] = 600
            else:
                if not target:
                    return f"❌ Для action='{act}' нужен параметр target (например, 'e5' или CSS-селектор)."
                payload["selector"] = target
                if act in ("fill", "type"):
                    payload["text"] = text
                if session_key in _LAST_VOCAB and target.startswith("e"):
                    payload["vocab"] = _LAST_VOCAB[session_key]

            resp = _request("POST", f"/tabs/{tab_id}/action", session_key, json=payload)
            data = resp.json() if resp.headers.get("content-type", "").startswith("application/json") else {"raw": resp.text}
            if resp.status_code >= 400:
                err_msg = str(data.get("error") or data.get("message") or resp.text)
                if act == "click" and "unexpected page navigation" in err_msg.lower():
                    _LAST_VOCAB.pop(session_key, None)
                    time.sleep(0.7)
                    return f"✅ {act} выполнен (переход на новую страницу).\n\n" + _get_snapshot(tab_id, session_key)
                return f"❌ Ошибка {act}: {err_msg}"

            if resp.headers.get("X-PinchTab-Vocab"):
                _LAST_VOCAB[session_key] = resp.headers["X-PinchTab-Vocab"]

            time.sleep(0.5)
            return f"✅ {act} выполнен.\n\n" + _get_snapshot(tab_id, session_key)

        return f"❌ Неизвестный action '{act}'. Доступны: read, snap, click, fill, type, press, scroll, close."
    except Exception as exc:
        return f"❌ Ошибка браузера PinchTab: {exc}"
