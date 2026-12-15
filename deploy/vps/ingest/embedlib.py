"""Building blocks for the incremental embedding job (embed.py). Standard library only; no database, no secrets in messages.

The input preparation, dimensions and float16 handling deliberately mirror seed_embed.py and the 2026-12-15 backfill, so a vector
produced here is comparable with the 459,773 existing ones.
"""
import email.utils
import http.client
import json
import math
import random
import struct
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field

DIM = 1024
MAX_CHARS = 20000            # same cut as seed_embed.py (about 5k tokens, far below the 8191-token input limit)
CHARS_PER_TOKEN = 3.785      # measured on the 4,349-chunk backfill: 3,291,783 chars = 869,602 tokens


class EmbedError(Exception):
    pass


class RateLimited(EmbedError):
    def __init__(self, retry_after=None):
        super().__init__("rate limited")
        self.retry_after = retry_after


class Transient(EmbedError):
    """A retryable failure. `usage` is the number of tokens the failed attempt may have been billed for (the usage the API
    reported, or a conservative estimate when a response arrived but could not be read); None when nothing was billed."""
    def __init__(self, msg="", usage=None):
        super().__init__(msg)
        self.usage = usage


class BadRequest(EmbedError):
    pass


class Fatal(EmbedError):
    """Authentication / not found: retrying cannot help."""


class HardStop(EmbedError):
    """Wrong dimensions, or a deployment / response model that is not the expected one."""


class RetriesExhausted(EmbedError):
    pass


class CapReached(EmbedError):
    pass


class CircuitOpen(EmbedError):
    pass


class Refused(EmbedError):
    """Configuration refused before any call (for example an AZ_URL that is not https)."""


@dataclass
class Response:
    vectors: list                 # list of list[float], in input order
    model: str                    # `model` field of the response (recorded for every run)
    tokens: int                   # usage.total_tokens
    request_id: str = ""


@dataclass
class RetryPolicy:
    max_attempts: int = 5
    base_s: float = 2.0
    max_sleep_s: float = 120.0
    jitter: float = 0.25


def prepare_input(text):
    """Same order as seed_embed.py: cut at 20,000 characters, then a blank text becomes '.'."""
    t = text[:MAX_CHARS]
    return t if t.strip() else "."


def estimate_tokens(chars):
    return int(math.ceil(chars / CHARS_PER_TOKEN))


def usd(tokens, price_per_m):
    return tokens * price_per_m / 1e6


def to_f16(x):
    return struct.unpack("<e", struct.pack("<e", x))[0]


def vec_literal(v):
    """pgvector text form of the float16-rounded vector, formatted like load_vectors.py does."""
    return "[" + ",".join(f"{to_f16(x):.5g}" for x in v) + "]"


def parse_vec(s):
    return [float(x) for x in s.strip()[1:-1].split(",")]


def norm(v):
    return math.sqrt(sum(x * x for x in v))


def cosine(a, b):
    na, nb = norm(a), norm(b)
    return sum(x * y for x, y in zip(a, b)) / (na * nb) if na and nb else 0.0


def valid_vector(v, dims=DIM, lo=0.98, hi=1.02):
    """Returns '' when fine, else a short reason. Dimension errors are handled separately as a hard stop."""
    if len(v) != dims:
        return "dimensions"
    if not all(math.isfinite(x) for x in v):
        return "non_finite"
    n = norm(v)
    if not (lo <= n <= hi):
        return "norm"
    return ""


def retry_call(fn, policy=None, sleep=time.sleep, rng=None):
    """Run fn(); retry RateLimited (honouring Retry-After) and Transient errors with exponential backoff and jitter."""
    policy = policy or RetryPolicy()
    rng = rng or random.Random()
    last = None
    for attempt in range(policy.max_attempts):
        try:
            return fn()
        except RateLimited as e:
            last = e
            wait = e.retry_after if e.retry_after is not None else policy.base_s * (2 ** attempt)
        except Transient as e:
            last = e
            wait = policy.base_s * (2 ** attempt)
        if attempt == policy.max_attempts - 1:
            break
        sleep(min(policy.max_sleep_s, wait * (1 + rng.uniform(0, policy.jitter))))
    raise RetriesExhausted(f"gave up after {policy.max_attempts} attempts: {type(last).__name__}")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow a redirect: the api-key header must only ever go to the host in AZ_URL."""

    def redirect_request(self, *a, **k):
        return None


def parse_retry_after(headers):
    """Seconds to wait from the response headers: retry-after-ms (Azure) first, then Retry-After as seconds or an HTTP date."""
    ms = headers.get("retry-after-ms")
    if ms:
        try:
            v = float(ms)
            if v >= 0 and math.isfinite(v):
                return v / 1000.0
        except ValueError:
            pass
    ra = headers.get("Retry-After")
    if ra:
        try:
            v = float(ra)
            if v >= 0 and math.isfinite(v):
                return v
        except ValueError:
            try:
                dt = email.utils.parsedate_to_datetime(ra)
                return max(0.0, dt.timestamp() - time.time())
            except (TypeError, ValueError):
                pass
    return None


class AzureClient:
    """Azure OpenAI embeddings. The key comes from the caller (environment) and is never put into an exception or a log line.
    The URL must be https (allow_insecure exists only for tests against a local server); redirects are never followed."""

    def __init__(self, url, key, timeout=180, allow_insecure=False):
        u = urllib.parse.urlparse(url)
        if u.scheme != "https" and not (allow_insecure and u.scheme == "http"):
            raise Refused("AZ_URL must be an https URL")
        self._url, self._key, self.timeout = url, key, timeout
        self._opener = urllib.request.build_opener(_NoRedirect)
        if not u.hostname:
            raise Refused("AZ_URL has no host")
        parts = u.path.split("/")                      # raw split: an empty segment after /deployments/ is a missing deployment
        if "deployments" not in parts or parts.index("deployments") + 1 >= len(parts) or not parts[parts.index("deployments") + 1]:
            raise Refused("AZ_URL must contain /deployments/<deployment name>/")
        self.deployment = parts[parts.index("deployments") + 1]
        self.api_version = urllib.parse.parse_qs(u.query).get("api-version", [""])[0]
        if not self.api_version:
            raise Refused("AZ_URL must carry ?api-version=<version>")

    def embed(self, inputs, dims=DIM):
        body = json.dumps({"input": inputs, "dimensions": dims}).encode()
        req = urllib.request.Request(self._url, body, {"api-key": self._key, "Content-Type": "application/json"})
        estimate = estimate_tokens(sum(len(t) for t in inputs))
        try:
            with self._opener.open(req, timeout=self.timeout) as r:
                try:
                    raw = r.read()
                except (http.client.HTTPException, OSError):
                    # the service answered 200 and then the body broke off: it may have been billed. Charge the estimate.
                    raise Transient("response body not received", usage=estimate) from None
                rid = r.headers.get("apim-request-id", "") or r.headers.get("x-request-id", "")
        except urllib.error.HTTPError as e:
            code = e.code
            if code == 429:
                raise RateLimited(parse_retry_after(e.headers)) from None
            if code in (500, 502, 503, 504):
                raise Transient(f"http {code}") from None
            if code == 400:
                raise BadRequest(e.read()[:200].decode("utf-8", "replace").replace(chr(10), " ")) from None
            raise Fatal(f"http {code}") from None
        except (urllib.error.URLError, http.client.HTTPException, OSError):       # no usable response: nothing to charge
            raise Transient("network") from None
        usage = None
        try:                                           # a 200 that is not the documented shape is retried like a server error
            res = json.loads(raw)
            reported = res["usage"]["total_tokens"]
            if type(reported) is not int or reported < 0:      # a float, bool, string, null or negative count is not a usable charge
                raise ValueError
            usage = reported
            data = res["data"]
            if not isinstance(data, list) or len(data) != len(inputs):
                raise ValueError
            by_index = {}
            for d in data:                             # the indices must be the whole numbers 0..n-1, each exactly once
                ix = d["index"]
                if type(ix) is not int or not 0 <= ix < len(inputs) or ix in by_index:
                    raise ValueError
                by_index[ix] = d["embedding"]
            vectors = [by_index[i] for i in range(len(inputs))]
            tokens = usage
            model = res.get("model", "")
            if not isinstance(model, str) or not all(isinstance(v, list) for v in vectors):
                raise ValueError
        except (ValueError, KeyError, TypeError, AttributeError):
            # billed all the same: charge the usage the response reported, else the estimate
            raise Transient("malformed response", usage=estimate if usage is None else usage) from None
        return Response(vectors, model, tokens, rid)


@dataclass
class Cfg:
    model_key: str = "azure-text-embedding-3-large-1024"      # embeddings.model, same as ingest_state.embed_model
    expect_deployment: str = "text-embedding-3-large"
    expect_models: tuple = ("text-embedding-3-large",)
    dims: int = DIM
    batch: int = 96
    max_hashes: int = 20000
    max_tokens: int = 5_000_000
    max_usd: float = 1.0
    price_per_m: float = 0.13
    allow_large: bool = False
    dry_run: bool = False
    breaker: int = 5                       # consecutive failed batches before the run stops
    quarantine_hours: int = 24
    canary_n: int = 10
    drift_action: str = "warn"             # 'warn' (default) or 'stop'; 'stop' only takes effect with an active calibration
    ingest_wait_s: float = 600.0
    lock_id: int = 7_300_002
    ingest_lock_id: int = 7_300_001
    retry: RetryPolicy = field(default_factory=RetryPolicy)
    norm_lo: float = 0.98
    norm_hi: float = 1.02


# Directory names that mark working notes (plans, research, archives, records), matched at ANY depth of the file's directory
# path, case-insensitively, never on the file name itself. Embedded after ordinary documentation. adr, design, spec, specs and
# qa are deliberately not listed. Until the build emits doc_files.doc_class = 'working' the same rule is applied to the path here.
WORKING_DIRS = ("plans", "research", "superpowers", "execution", "archive", "completed", "planning", "validation-runs",
                "validation", "issues", "xdd", "changes")


def calibration_stats(rows, floor=0.90, min_margin=0.002, sigmas=3.0):
    """rows: list of cosine similarities between a freshly repeated embedding and the stored vector of the same text.
    Proposed threshold = min(observed) - max(sigmas * stdev, min_margin), and never below `floor` (default 0.90: a calibration whose
    spread is wider than that is reported at the floor, not at a lower value, and is not an error). A nan or inf cosine raises
    ValueError: it would otherwise silently decide the minimum."""
    if any(not math.isfinite(x) for x in rows):
        raise ValueError("non-finite cosine in the calibration observations")
    n = len(rows)
    mean = sum(rows) / n
    sd = math.sqrt(sum((x - mean) ** 2 for x in rows) / (n - 1)) if n > 1 else 0.0
    lo = min(rows)
    margin = max(sigmas * sd, min_margin)
    return {"n": n, "min": lo, "mean": mean, "stdev": sd, "margin": margin, "threshold": max(floor, lo - margin)}


def pct(sorted_values, q):
    """Linear-interpolated percentile (q in 0..100) of an ascending list."""
    if not sorted_values:
        return None
    k = (len(sorted_values) - 1) * q / 100.0
    lo = int(math.floor(k))
    hi = min(lo + 1, len(sorted_values) - 1)
    return sorted_values[lo] + (sorted_values[hi] - sorted_values[lo]) * (k - lo)


def dist_stats(values):
    """Plain distribution summary of cosine similarities (no threshold): n, min, p1, p50, max, mean, stdev."""
    n = len(values)
    if not n:
        return {"n": 0, "min": None, "p1": None, "p50": None, "max": None, "mean": None, "stdev": None}
    v = sorted(values)
    mean = sum(v) / n
    sd = math.sqrt(sum((x - mean) ** 2 for x in v) / (n - 1)) if n > 1 else 0.0
    return {"n": n, "min": v[0], "p1": pct(v, 1), "p50": pct(v, 50), "max": v[-1], "mean": mean, "stdev": sd}
