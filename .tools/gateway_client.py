"""Client for the model gateway (POST to the endpoint in GATEWAY_URL). Standard library only.

Endpoint and credentials come from the environment and are never printed or logged (nothing is hard-coded: this file is public):
  GATEWAY_URL                                    full endpoint URL of the gateway
  CF_ACCESS_CLIENT_ID, CF_ACCESS_CLIENT_SECRET   Cloudflare Access service token (edge)
  GATEWAY_TOKEN                                  project bearer token (the Worker checks its SHA-256)

Differences from common.http(), on purpose:
  * a 401/403 is an auth failure, never retried (retrying an Access rejection only hammers it);
  * `degraded: true` (HTTP 200, extractive text instead of a model answer) is an error, not a result;
  * 429 / 5xx / network errors back off, honouring Retry-After. Cooldowns inside the gateway are shared by every caller.
"""
import json, os, sys, time, urllib.error, urllib.request

URL = ""                                   # override (tests); normally GATEWAY_URL is read at call time
UA = "plugin-index-pipeline/1"
NEEDED = ("GATEWAY_URL", "CF_ACCESS_CLIENT_ID", "CF_ACCESS_CLIENT_SECRET", "GATEWAY_TOKEN")


class GatewayError(Exception):
    pass


class AuthError(GatewayError):
    """401/403: credentials wrong, expired or blocked at the edge. Fatal for the run."""


class Degraded(GatewayError):
    """The gateway exhausted its model chain and answered with extractive text."""


def configured():
    """Names of the missing environment variables (empty = ready)."""
    return [n for n in NEEDED if not os.environ.get(n) and not (n == "GATEWAY_URL" and URL)]


def _headers():
    miss = configured()
    if miss:
        raise AuthError(f"missing environment variables: {', '.join(miss)}")
    return {"Content-Type": "application/json", "User-Agent": UA,
            "CF-Access-Client-Id": os.environ["CF_ACCESS_CLIENT_ID"],
            "CF-Access-Client-Secret": os.environ["CF_ACCESS_CLIENT_SECRET"],
            "Authorization": "Bearer " + os.environ["GATEWAY_TOKEN"]}


def complete(messages, max_tokens=4000, exclude=None, provider=None, model=None, attempts=3, timeout=150):
    """Return {"result", "provider", "model", "id", "fallback_used"} from the first model that answered."""
    body = {"messages": messages, "max_tokens": min(int(max_tokens), 4000)}
    if exclude:
        body["exclude"] = list(exclude)
    if provider:
        body["provider"] = provider
    if model:
        body["model"] = model
    data = json.dumps(body).encode()
    hdr = _headers()
    url = URL or os.environ["GATEWAY_URL"]
    last = None
    for n in range(attempts):
        req = urllib.request.Request(url, data=data, headers=hdr, method="POST")
        wait = min(5 * 3 ** n, 90)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                out = json.loads(r.read())
        except urllib.error.HTTPError as e:
            raw = e.read()[:200].decode("utf-8", "replace")
            if e.code in (401, 403):
                raise AuthError(f"HTTP {e.code} from the gateway/edge (check Access token, bearer token, WAF rules): {raw[:120]!r}") from None
            if e.code in (429, 500, 502, 503, 504):
                last = GatewayError(f"HTTP {e.code}: {raw[:120]!r}")
                try:
                    wait = max(wait, min(int(e.headers.get("Retry-After", 0)), 300))
                except ValueError:
                    pass
            else:
                raise GatewayError(f"HTTP {e.code}: {raw[:120]!r}") from None
        except (urllib.error.URLError, TimeoutError, ConnectionError, json.JSONDecodeError) as e:
            last = GatewayError(f"{type(e).__name__}: {str(e)[:120]}")
        else:
            if out.get("degraded"):
                raise Degraded(f"model chain exhausted: {json.dumps(out.get('attempts'))[:300]}")
            if not isinstance(out.get("result"), str) or not out["result"].strip():
                last = GatewayError("empty result")
            else:
                return {k: out.get(k) for k in ("result", "provider", "model", "id", "fallback_used")}
        if n < attempts - 1:
            time.sleep(wait)
    raise last or GatewayError("no attempt made")


if __name__ == "__main__":      # smoke test: python gateway_client.py "Say OK"
    r = complete([{"role": "user", "content": " ".join(sys.argv[1:]) or "Reply with the single word OK."}], max_tokens=50)
    print(r["id"], "|", r["result"].strip()[:200])
