---
type: reference
title: Tie-breaker rubric
updated: 2026-12-08
---

# Tie-breaker rubric

How disagreements between the Large and GLM profile cards are settled. Applied by
`.tools/resolve_api_key.py` (keyword tier) and `.tools/resolve_api_key_llm.py` (strict Large pass),
then merged by `.tools/merge_profiles.py`. Each resolved plugin carries `api_key_resolution`.

## Field: `needs_api_key`

Order of evidence, stop at the first that decides:

1. **Models agree** -> accept.
2. **README keyword tier**
   - No key/token/credential/login/sign-up/API term anywhere -> `false`.
   - Two or more explicit "need/enter/provide ... key/token" statements and no "optional" wording -> `true`.
3. **Strict Large pass** using the definition below.

### Definition

`true` only when the plugin's **core function** cannot work unless the user supplies their own API key,
token, or a registered/paid account for an external service.

| Situation | Answer |
|---|---|
| Key, token or account only for an optional or extra feature (AI add-on, optional sync, Pro license) | `false` |
| A local-model path (Ollama, LM Studio, etc.) is documented, so core AI works with no key | `false` |
| Login, subscription or account for a hosted service is required (sync service, SaaS notebook, cloud drive) | `true` |
| Free key required for the core data (TMDB, OMDb) | `true` (free does not mean none) |
| Only your own server is needed and no key or token is mentioned | `false` |
| Core AI function and only hosted providers or API keys are supported | `true` |
| Plugin drives a local AI CLI that needs a signed-in paid account and has no local-model path | `true` (default, see open point) |
| Plugin drives a local AI CLI and a local-model path exists | `false` |
| Plugin only talks to the vault or a local app | `false` |

### Open point

The CLI-wrapper rows are a default I chose, not a confirmed decision. About 7 of the 11 plugins
I could not label by hand were CLI wrappers. Changing the rule affects roughly 100-200 plugins.

### Tri-state (current, supersedes the boolean)

`requirements.api_key` is `required`, `optional` or `none`; `needs_api_key` is true only for `required`.
Written by `.tools/resolve_api_key_mode.py`: plugins with no key/token/account/login/subscription/API-key
wording in the README are `none` for free; the rest get one Large pass on the key-related README lines.

- `required`: core cannot work without the user's own key, token or registered/paid account. Includes hosted logins,
  free keys for core data, CLI wrappers needing a signed-in account with no local-model path.
- `optional`: supported but core works without it. Includes optional AI/sync add-ons, Pro license keys, and either-key-or-local-model setups.
- `none`: nothing involved, or only your own server with no key mentioned.

Result over 11,219 plugins: none 8,800, optional 741, required 1,678. Against my 69 decided hand labels
(required vs not): 67 agree (97%). Known miss: `zync` (S3 credentials never named as a key, so the free filter said `none`).
Three plugins were unclassified (`musescorer`, `safi-site-audit`, `sage`) and keep the older boolean.

## Field: `readme_quality`

Disagreements (673) are not resolved. They do not affect search. Large's value is kept.

## Field: `desktop_only`

Always taken from the manifest `isDesktopOnly`, never from a model.

## Measured accuracy

Two blind samples of 40 (strict pass only; hand labels from README excerpts, not ground truth):

| Sample | Decided | Agree | Disagree | Unsure |
|---|---|---|---|---|
| 1 | 36 | 32 | 4 | 4 |
| 2 | 33 | 32 | 1 | 7 |
| Total | 69 | 64 (93%) | 5 | 11 |

Disagreements: `sillage`, `ai-cloze-review`, `watchlog`, `self-hosted-vault-sync`, `reel`.
Patterns: free keys counted as optional, and own-server versus key confusion.

## Not done

- The strict prompt in `resolve_api_key_llm.py` does not yet contain the table rows above.
- The 389 strict-pass answers have not been re-run under this rubric.
