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


class Malformed(Transient):
    """A 200 whose body is not exactly the documented shape. It was billed all the same: `usage` is the reported usage when that
    could be read, else None and the caller charges the estimate. Retried like a server error; nothing from it is ever stored."""


class WrongDimension(Malformed):
    """Well-formed except that a vector has the wrong length: the caller turns it into a hard stop after charging the usage."""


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
    """Returns '' when fine, else a short reason ('dimensions', 'non_finite', 'norm'). Never raises, whatever v is: a value that is
    not a list of plain finite numbers is 'non_finite' (or 'dimensions' when it is not a list of the right length)."""
    if type(v) is not list or len(v) != dims:
        return "dimensions"
    try:
        if not all((type(x) is float and math.isfinite(x)) or (type(x) is int and -1_000_000 <= x <= 1_000_000) for x in v):
            return "non_finite"
        n = norm(v)
    except (TypeError, ValueError, OverflowError):
        return "non_finite"
    if not (lo <= n <= hi):
        return "norm"
    return ""


MAX_BODY = 32 * 1024 * 1024      # a full batch (96 x 1024 numbers) is about 2 MB; anything near this is not an embeddings response
MAX_USAGE = 10 ** 12


def _reject_constant(name):
    raise ValueError(name)       # NaN / Infinity / -Infinity are not JSON


def _num(x):
    """A plain finite number, as a float; bool, str, None, list, dict, nan, inf and absurdly large ints are refused."""
    t = type(x)
    if t is float and math.isfinite(x):
        return x
    if t is int and -1_000_000 <= x <= 1_000_000:
        return float(x)
    raise Malformed("embedding element is not a finite number")


def _usage_of(res):
    u = res.get("usage") if type(res) is dict else None
    t = u.get("total_tokens") if type(u) is dict else None
    return t if type(t) is int and 0 <= t <= MAX_USAGE else None


def parse_response(body, n, dims=DIM):
    """The ONLY reader of an embeddings response. Returns a Response of exactly n validated vectors, or raises Malformed
    (WrongDimension when only the length is wrong) carrying the usage the response reported when that was readable, else None.
    The schema is an allow-list: a JSON object with `model` (str), `usage.total_tokens` (plain int, 0..10**12) and `data`, a list of
    exactly n objects whose `index` is a plain int, unique, covering exactly 0..n-1 (any order), each with an `embedding` that is a
    list of `dims` plain finite numbers. Extra keys are ignored. Nothing else raises, whatever the body is."""
    usage = None
    try:
        try:
            res = json.loads(body, parse_constant=_reject_constant)
        except ValueError:               # NaN/Infinity somewhere: not valid, but the usage may still be readable and was billed
            res = json.loads(body)
            usage = _usage_of(res)
            raise Malformed("body is not strict JSON", usage=usage) from None
        u = res.get("usage") if type(res) is dict else None
        t = u.get("total_tokens") if type(u) is dict else None
        if type(t) is int and 0 <= t <= MAX_USAGE:
            usage = t
        if type(res) is not dict:
            raise Malformed("not a JSON object", usage=usage)
        if usage is None:
            raise Malformed("usage.total_tokens is not a whole number >= 0", usage=None)
        model = res.get("model")
        if type(model) is not str:
            raise Malformed("model is not a string", usage=usage)
        data = res.get("data")
        if type(data) is not list or len(data) != n:
            raise Malformed("data is not a list of one entry per input", usage=usage)
        by_index = {}
        for d in data:
            if type(d) is not dict:
                raise Malformed("data entry is not an object", usage=usage)
            ix = d.get("index")
            if type(ix) is not int or not 0 <= ix < n or ix in by_index:
                raise Malformed("index values are not the unique whole numbers 0..n-1", usage=usage)
            emb = d.get("embedding")
            if type(emb) is not list:
                raise Malformed("embedding is not a list", usage=usage)
            by_index[ix] = emb
        if any(len(by_index[i]) != dims for i in range(n)):
            raise WrongDimension("embedding has the wrong number of dimensions", usage=usage)
        vectors = []
        for i in range(n):
            try:
                vectors.append([_num(x) for x in by_index[i]])
            except Malformed as e:
                raise Malformed(str(e), usage=usage) from None
        return Response(vectors, model, usage, "")
    except Malformed:
        raise
    except Exception:             # RecursionError, MemoryError, UnicodeDecodeError, anything json can throw: still billed
        raise Malformed("unreadable response body", usage=usage) from None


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
            except (TypeError, ValueError, OverflowError, OSError, IndexError):
                pass
    return None


class AzureClient:
    """Azure OpenAI embeddings. The key comes from the caller (environment) and is never put into an exception or a log line.
    The URL must be https (allow_insecure exists only for tests against a local server); redirects are never followed."""

    def __init__(self, url, key, timeout=180, allow_insecure=False):
        u = urllib.parse.urlparse(url)
        if u.scheme != "https" and not (allow_insecure and u.scheme == "http"):
            raise Refused("AZ_URL must be an https URL")
        if not isinstance(key, str) or not key or not key.isascii() or not key.isprintable() or any(c.isspace() for c in key):
            raise Refused("AZ_KEY must be non-empty printable ASCII without whitespace")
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
                    raw = r.read(MAX_BODY + 1)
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
        except (urllib.error.URLError, http.client.HTTPException, OSError) as e:
            if isinstance(e, TimeoutError) or isinstance(getattr(e, "reason", None), TimeoutError):
                # a request that timed out may still have been processed and billed: charge the estimate, never less
                raise Transient("timeout", usage=estimate) from None
            raise Transient("network") from None        # refused, unreachable, DNS: nothing was sent that could be billed
        if len(raw) > MAX_BODY:
            raise Malformed("response body too large", usage=estimate)
        try:
            resp = parse_response(raw, len(inputs), dims)
        except Malformed as e:                          # billed all the same: the usage the response reported, else the estimate
            e.usage = estimate if e.usage is None else e.usage
            raise
        resp.request_id = rid
        return resp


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
