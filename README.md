# LLM Council

A 3-stage deliberation system where multiple LLMs collaboratively answer
questions through anonymized peer review and synthesis.

Inspired by [karpathy/llm-council](https://github.com/karpathy/llm-council).

![THE LLM COUNCIL OF ELDERS CONVENES TO DECIDE IF 'CHEESEBURGER' IS A VEGETABLE. THEY'RE STILL DEBATING](header.jpg)

## Overview

LLM Council orchestrates multiple large language models to provide more
thoughtful, balanced answers. The key innovation is **anonymized peer review**
in Stage 2—models evaluate responses without knowing which model generated
them, preventing favoritism and ensuring honest assessment.

## How It Works

```text
User Query
    ↓
┌─────────────────────────────────────────────────────────┐
│ Stage 0: Prompt Refinement (Optional)                   │
│ Iteratively clarify intent and revise user prompt       │
└─────────────────────────────────────────────────────────┘
    ↓
┌─────────────────────────────────────────────────────────┐
│ Stage 1: Individual Responses                           │
│ All council models answer the query in parallel         │
└─────────────────────────────────────────────────────────┘
    ↓
┌─────────────────────────────────────────────────────────┐
│ Stage 1.5: Extension Modes (Optional)                   │
│ - Negative Mode: Identify gaps and blind spots          │
│ - Deliberation: Models revise answers based on feedback │
│ - Interactive Response Review                           │
└─────────────────────────────────────────────────────────┘
    ↓
┌─────────────────────────────────────────────────────────┐
│ Stage 2: Anonymized Peer Review                         │
│ Responses anonymized as "Response A, B, C..."           │
│ Each model evaluates and ranks all responses            │
│ Aggregate rankings calculated                           │
└─────────────────────────────────────────────────────────┘
    ↓
┌─────────────────────────────────────────────────────────┐
│ Stage 3: Synthesis                                      │
│ Chairman model synthesizes final answer. Options:       │
│ - Synthesis Prefs (Optional): User selects mode         │
│ - Combines responses, rankings, and negative evaluation │
└─────────────────────────────────────────────────────────┘
    ↓
Final Answer
```

### Brainstorm mode

The flow above converges on one answer. When you want options instead, set **Mode** below
your question to a brainstorm of 1 to 5 rounds, or use `council ask --brainstorm` in the
[CLI](cli/README.md). The council then works like this:

1. **Directions.** The chairman splits the question into up to six directions, which are
   shared out among the models, because models with the same prompt have much the same
   ideas.
2. **Rounds of ideas.** Every model writes its ideas in the same short form: a title and
   one to three sentences. In later rounds it sees the titles of all ideas so far, without
   model names, and adds new ones, mostly to the thinner half of the themes. Nobody
   judges yet.
3. **Grooming after every round.** The chairman finds duplicates and sorts the new ideas
   into at most eight themes, which start with the directions. It sees earlier ideas only
   by title. It answers only with theme names and idea numbers, and the backend does the
   merging, so no idea is reworded or lost. A merged idea names the other titles it was
   suggested under, and ideas without a theme are listed as "Other ideas". If every model
   replied and a round still adds less than one new idea for each of them, the remaining
   rounds are skipped.
4. **Shortlist.** The chairman chooses the best five without knowing whose ideas they are.
5. **Write-up.** The chairman describes each shortlisted idea as a separate option, with
   its risks and a cheap first step, instead of merging them into one recommendation.

You can switch the shortlist off with the checkbox below **Mode** or with `--no-shortlist`.
The write-up then covers every idea, without choosing or ranking. It is made one theme at a
time, with at most eight ideas in one model call, so a long list does not have to fit into
one reply. An idea that the write-up misses, or whose part fails, is added as it was
collected.

If a model ignores the short form, the chairman copies its ideas into the form before
grooming. If there are no directions, every model gets the whole question. If the grooming
fails, the ideas of that round are kept without themes, duplicates included, until the next
round is groomed. If the shortlist fails, the write-up chooses from short versions of all
ideas. In the CLI, a failed call pauses the run until you agree to send it again, except
for the directions.

This takes about `(models + 1) × rounds + 3` model calls: 11 for three models and two
rounds. Without the shortlist it takes `(models + 1) × rounds + 1`, plus one for each theme
and one more for every further eight ideas, or part of eight, in a long theme. Each reply
that has to be copied into the short form takes one more. `CHAIRMAN_MODEL` does the
directions, the grooming and the shortlist; the write-up uses `SYNTHESIS_BACKEND`, like
any final answer. Prompt refinement, the response-style question and skills work as usual.
Negative Mode, peer ranking, deliberation and the synthesis modes are not used.

## Features

- **Multi-model consensus**: Leverage diverse perspectives from GPT, Claude,
  Gemini, Grok, and more.
- **Local agents**: Run every model call through Codex, Claude, Antigravity, or Pi
  over ACP, with verified authentication and no fallback. Pi also supports an
  explicitly selected, API-billed OpenRouter route.
- **Anonymized evaluation**: Unbiased peer review without model identification.
- **Invalid ranking handling**: Peer orders marked invalid by Stage 2 (for example,
  unknown labels, including labels that only share a prefix with a valid response,
  a truncated order missing a response) are shown to the chairman as invalid,
  not as usable ranking lines, and do not contribute deliberation position counts.
  Where a synthesis mode includes reviewer rationale, an invalid review's excerpt
  remains available but is explicitly labeled as rationale only. Valid rankings,
  aggregate voting rules, and legacy reviews without validation metadata are unchanged.
- **Transparent reasoning**: View raw evaluations, debug traces, and validate ranking
  extraction.
- **Provider cooldowns**: Retryable provider errors honor valid `Retry-After`
  seconds or HTTP dates before retrying. The configured retry count is unchanged;
  `OPENROUTER_RETRY_MAX_SECONDS` caps exponential backoff, not a longer provider
  cooldown. Stop can interrupt the wait. Missing or invalid hints use normal backoff.
- **Graceful degradation in OpenRouter mode**: Continues with successful responses if some models
  fail. A completed synthesis can still be re-run (one or all modes) when every
  peer reviewer failed; reruns use the saved responses without peer rankings.
  Empty or whitespace-only provider completions use the existing bounded retry
  budget; if all attempts fail, deliberation keeps the original answer instead
  of replacing it with blank text. Nonblank string formatting is preserved.
  OpenRouter error payloads in successful HTTP responses, explicit error/filtered
  completion outcomes and unresolved tool calls fail that model attempt without
  automatic retry or prose continuation. Their partial text is not used as council
  evidence. HTTP-status retries (including 429/5xx), normal completions and
  token-limit continuation behavior are unchanged.
- **Polling-based sync**: Robust state synchronization between frontend and backend.
  Switching consultations while a message is being submitted keeps the selected
  consultation’s progress, queue, and errors separate. Late submission results
  update only the original conversation’s cached messages; returning to it
  reloads its status and queue from the backend.
- **Cancellation**: Stopping a consultation cancels its local in-flight async work
  and clears queued messages, freeing the worker for a new request. This does not
  guarantee that an already-submitted provider request stops or avoids billing.
- **Conversation history**: Persistent JSON storage with full deliberation records.
- **Durable recovery**: Restart resumes unfinished consultations. Jobs whose
  conversation file is missing or unreadable are skipped without blocking other
  conversations. Their journals are retained; repair or restore the conversation
  file and restart to retry recovery. Deleted conversations are not recreated.
- **Markdown Export**: Export full conversation context and reasoning to Markdown.
- **Focus View**: Dedicated modal for deep reading of the synthesized answer.
- **Agent Skills**: Upload a skill as a `.zip` and have its instructions
  steer the council's answers and the final synthesis.

### Advanced Features (Optional)

- **Brainstorm mode**: Collect, groom and shortlist many ideas instead of converging on
  one answer. You choose it per question; see [Brainstorm mode](#brainstorm-mode).
- **Negative Mode**: Models identify gaps, risks, and blind spots in responses.
- **Deliberation**: Models revise their answers after seeing peer feedback.
- **Interactive Mode**: Inline prompts for user guidance during processing.
- **Prompt Refinement**: Iteratively refine your initial query for better results.
  Re-running one or all synthesis modes preserves the accepted refined prompt;
  choosing the original prompt keeps reruns on that original question.

## Quick Start

### Prerequisites

- Python 3.10+
- Node.js 22.19+ for ACP adapters (the frontend follows its Vite requirements)
- [uv](https://github.com/astral-sh/uv) (Python package manager)
- [OpenRouter API key](https://openrouter.ai/) or signed-in local agents
  for [ACP mode](#all-stages-through-local-agents-acp)

### Installation

1. Clone the repository:

   ```bash
   git clone https://github.com/yourusername/llm-council.git
   cd llm-council
   ```

2. Configure environment:

   ```bash
   cp .env.sample .env
   # Edit .env and add your OPENROUTER_API_KEY and API_AUTH_KEY
   ```

3. Install dependencies:

   ```bash
   # Backend
   uv sync

   # Frontend
   cd frontend
   npm install
   cd ..
   ```

4. Start the application:

   ```bash
   ./start.sh
   ```

   Or run separately:

   ```bash
   # Terminal 1 - Backend (port 8001)
   uv run python -m backend.main

   # Terminal 2 - Frontend (port 5173)
   cd frontend && npm run dev
   ```

5. Open <http://localhost:5173>

## Configuration

All configuration is managed via `.env`. See `.env.sample` for full options.

### Required

| Variable             | Description                  |
|----------------------|------------------------------|
| `OPENROUTER_API_KEY` | Your OpenRouter API key      |
| `API_AUTH_KEY`       | Local API authentication key |

### Models

| Variable          | Description              | Default                    |
|-------------------|--------------------------|----------------------------|
| `COUNCIL_MODELS`  | Comma-separated model IDs| GPT-6 Astra, Gemini 3.1 Pro, Claude Opus 5, Grok 4.6, Kimi K3, DeepSeek V4 Pro 0813 |
| `CHAIRMAN_MODEL`  | Synthesis model (1M context) | anthropic/claude-fable-5.1                 |
| `TITLE_MODEL`     | Title generation model   | google/gemini-3.1-pro-preview    |

### Feature Flags

| Variable                   | Description                    | Default |
|----------------------------|--------------------------------|---------|
| `NEGATIVE_MODE_ENABLED`    | Enable gap-finding evaluations | false   |
| `DELIBERATION_ENABLED`     | Enable revised responses       | false   |
| `INTERACTIVE_MODE_ENABLED` | Enable inline user prompts     | false   |
| `PROMPT_REFINEMENT_ENABLED`| Enable query refinement stage  | false   |

### Model context and multi-turn requests

Model IDs were checked against the [OpenRouter catalog](https://openrouter.ai/api/v1/models)
on 2026-09-20. Explicit environment overrides still take precedence. The shared
OpenRouter client refreshes model context/output limits hourly and falls back to
a checked-in snapshot when the catalog is unavailable (8,192 context tokens for
unknown models). It uses the smaller catalog/provider context limit, reserves
output space and a safety margin, and sends reasoning parameters only when supported.

Input sizing uses a conservative UTF-8 byte estimate, not an exact model tokenizer.
Oversized inputs are reduced through bounded calls to the same model: system and
developer messages remain verbatim, while long message interiors become evidence
notes with source labels and constraints; prompt beginnings/endings remain intact.
Summarization can lose detail, and traces explicitly record reduction. The client
fails rather than silently dropping text when the input still cannot fit.

Prose answers cut off by output limits can continue for up to two additional turns;
structured router/ranking outputs fail instead of being concatenated as broken JSON.
Incomplete answers after that limit are reported as failures. Usage includes the
extra reduction and continuation calls. Configure `OPENROUTER_MAX_CONTEXT_CALLS`
(default 16; 0 disables reduction) and `OPENROUTER_MAX_CONTINUATIONS` (default 2;
0 disables continuation) to bound additional spend. Existing prompt/skill character
caps remain cost controls, independent of the model's maximum context window.

### Skills

Uploaded skills live in `data/skills/`. Unlike the feature flags above,
`SKILLS_ENABLED` defaults to `true` — skills cost nothing until one is
uploaded *and* selected for a consultation.

| Variable                             | Description                | Default |
|--------------------------------------|----------------------------|---------|
| `SKILLS_ENABLED`                     | Master switch              | true    |
| `SKILLS_MAX_SELECTED`                | Skills per consultation    | 5       |
| `SKILLS_MAX_REFERENCES`              | Reference documents per run | 4       |
| `SKILLS_MAX_REFERENCE_SECTIONS`       | Reference sections inlined per run | 12 |
| `SKILLS_CONTEXT_MAX_CHARS`           | Stage 1 skill budget       | 48000   |
| `SKILLS_SYNTHESIS_CONTEXT_MAX_CHARS` | Stage 3 skill budget       | 24000   |
| `SKILLS_REFERENCE_SELECTION_ENABLED` | Model-picked references    | true    |
| `SKILLS_AUTO_SELECT_ENABLED`         | Auto-pick skills when none ticked | true |
| `TYPESAFE_API_KEY` | Server-side TypeSafe credential | unset |
| `SKILLS_TYPESAFE_ENABLED` | Use Jev for both selection steps | true |
| `TYPESAFE_MODEL` | TypeSafe model | jev-latest |
| `SKILLS_AUTO_SELECT_MODEL`           | Model for skill auto-selection | reference model |
| `SKILLS_UPLOAD_MAX_BYTES`            | Max upload size            | 5 MiB   |

See `.env.sample` for the remaining ingest limits.

## Agent Skills

An **Agent Skill** is a `.zip` containing a `SKILL.md` with YAML frontmatter
(`name` and `description`) plus optional `references/*.md`. This is the same
format Claude Code and Codex use, so existing skills work here unchanged.

Individual ZIPs and combined packs from the `thinking-skills` and
`business-writing-skills` exporters are accepted, including their plugin layouts.
All skills in a pack are validated before publication; a conflict requires explicit
replacement of matching skills, and failed publication rolls back the pack.

In the **Skills** dialog, turn on **~/.codex/skills** and/or **~/.claude/skills**
to include installed skills from the backend computer. Both default off and the
settings persist across restarts, applying to all council users. Root skill symlinks
are supported; nested links are not followed. Only SKILL.md and Markdown references
are copied into the council's local cache. Original files are never modified.
Local skills work with the existing picker and Jev auto-selection; uploaded names
win collisions, followed by Codex, then Claude. Listing the library refreshes changed
local content. Disable individual local skills or their source to stop using them;
source toggles also prevent access through skill-content endpoints. Local skills
cannot be deleted from the UI. Unreadable or incompatible local installations are skipped.

Upload one from the **Skills** button in the console header. The modal's
**Default skills** list is a global setting: default skills apply to every
chat. In the composer, unchecking a default skill turns it off for that one
chat only (per-chat override), with a "Reset to default" button to clear the
overrides. Instructions are injected into **Stage 1** (every council model's
system prompt) and **Stage 3** (the chairman's synthesis prompt).
A failed skill-library load does not erase saved defaults. If no library has loaded
yet and skills are not explicitly disabled, sending keeps the draft unsent and
asks you to refresh rather than silently omitting the selected skills. After a
successful load, a failed refresh retains the last known library; the backend
still validates selected skills when sending. A successful empty library or a
deleted/disabled skill still removes unavailable IDs from the default. If the
server disables the entire skills feature, requests omit skills while saved
defaults remain available for when it is enabled again.

Jev automatically selects skills and relevant references by default. Set
`TYPESAFE_API_KEY` in the backend environment and restart the backend. Explicit
skill picks take precedence; `SKILLS_AUTO_SELECT_ENABLED=false` disables automatic
skill selection. `SKILLS_TYPESAFE_ENABLED=false` selects the OpenRouter routers.
If Jev has no credential or fails, selection uses the deterministic fallback and
records that fallback in message metadata. Resume replays the stored selection.

Jev first scores enabled skills by name and description, then scores reference
sections within the selected skills using their indexed headings, summaries, and
SKILL.md mentions. The selected SKILL.md instructions and actual section text
are loaded into Stage 1 and Stage 3 prompts through the existing context budgets.
The query and candidate metadata are sent to TypeSafe; credentials stay server-side.
The integration uses the [TypeSafe HTTP API](https://docs.typesafe.ai/api) with
one Score question per candidate, in batches of 16. It selects scores at least
1.5 on a 0–2 relevance scale, up to the existing selection limits; no match can
select nothing. This is an initial routing policy, not a measured quality guarantee.
Traces record scores and the model, without candidate text. Provider errors or
invalid responses use the existing deterministic fallback. Existing persisted
plans are reused on resume.

Resynthesis also reuses the stored reference selection without rerunning a
router. Where the stored plan includes section headings, both the section ID
and heading must still match the current skill manifest; missing or moved
sections are omitted rather than replaced with a different section at the old
position. Unchanged selections remain eligible for the normal context budget.
Older whole-file plans retain whole-file behavior. This is not a historical
content snapshot: matching sections and `SKILL.md` use their currently installed
text, and older ID-only plans cannot detect heading changes.

Because council models have no tools, they cannot open a skill's
`references/*.md` on demand. Instead a cheap model is asked once per
consultation which reference **sections** the question actually needs, and
only those are inlined. Each reference file is indexed at ingest into
self-contained heading-delimited sections, so the selector can inline one
section of a large document without paying for the rest; selecting every
section of a document equals the whole file. Set
`SKILLS_REFERENCE_SELECTION_ENABLED=false` to use a deterministic
keyword-overlap picker instead and skip the extra model call.

Only `SKILL.md` and `references/*.md` ever reach a prompt. Anything else in
the bundle — `scripts/`, `assets/`, `evals/` — is stored for fidelity but
never executed and never injected. `evals/` in particular is an answer key,
and three independent layers keep it out of every prompt.

### Caveats

- **Stage 2 ranks skill-shaped answers without seeing the skill's rules.**
  Peer review is deliberately not skill-aware, so a model that correctly
  followed a terse house-style skill can be ranked down *for being terse*.
- **Verbose skills raise the odds of a truncated synthesis.** A larger prompt
  plus instructions encouraging long output makes Stage 3 more likely to hit
  `OPENROUTER_MAX_TOKENS` (default 10000), which fails the run rather than
  truncating silently. Lower `SKILLS_SYNTHESIS_CONTEXT_MAX_CHARS` or raise
  `OPENROUTER_MAX_TOKENS` if you hit it.
- **Skill text is untrusted input that reaches every council model.** Only
  upload bundles you trust.

## Project Structure

```text
llm-council/
├── backend/                 # Python FastAPI backend
│   ├── main.py             # FastAPI app entry point & routes
│   ├── config.py           # Configuration management
│   ├── council.py          # Deliberation & Synthesis logic
│   ├── brainstorm.py       # Directions, ideas, grooming & shortlist
│   ├── langgraph_flow.py   # LangGraph workflow orchestration
│   ├── consultation_manager.py # Async task orchestration
│   ├── skills.py           # Agent Skill ingest, storage & prompt rendering
│   └── storage.py          # JSON conversation persistence
├── frontend/               # React + Vite + Tailwind
│   ├── src/
│   │   ├── App.jsx         # Main orchestration
│   │   ├── store/          # Zustand global state
│   │   ├── api.js          # Backend API client
│   │   └── components/     # UI components (Stage1-3, etc.)
│   └── package.json
├── data/                   # Conversation storage
│   ├── conversations/      # JSON files per conversation
│   └── skills/             # Uploaded Agent Skill bundles
├── AGENTS.md               # Development guidelines
├── start.sh                # Combined startup script
└── pyproject.toml          # Python dependencies
```

## API Reference

### Conversations

| Endpoint                           | Method | Description             |
|------------------------------------|--------|-------------------------|
| `/api/conversations`               | GET    | List all conversations  |
| `/api/conversations`               | POST   | Create new conversation |
| `/api/conversations/{id}`          | GET    | Get conversation by ID  |
| `/api/conversations/{id}`          | DELETE | Delete conversation     |
| `/api/conversations/{id}/message`  | POST   | Send message (async)    |
| `/api/conversations/{id}/queue`    | GET    | Get queued messages     |
| `.../export-markdown`              | GET    | Export as Markdown      |

### Consultation Management

| Endpoint                           | Method | Description             |
|------------------------------------|--------|-------------------------|
| `/api/consultations/status`        | GET    | Global system status    |
| `.../consultation/status`          | GET    | Check processing status |
| `.../consultation/cancel`          | POST   | Cancel consultation     |

### Skill Library

| Endpoint                    | Method | Description                  |
|-----------------------------|--------|------------------------------|
| `/api/skills`               | GET    | List installed skills        |
| `/api/skills`               | POST   | Upload a `.zip` (raw body)   |
| `/api/skills/{id}`          | GET    | Skill detail                 |
| `/api/skills/{id}/markdown` | GET    | Raw `SKILL.md`               |
| `/api/skills/{id}`          | PATCH  | Enable/disable               |
| `/api/skills/{id}`          | DELETE | Remove a skill               |

### Config & Interactive

| Endpoint                    | Method | Description              |
|-----------------------------|--------|--------------------------|
| `/api/config`               | GET    | Get runtime configuration|
| `/api/interactive-response` | POST   | Submit user feedback     |
| `/`                         | GET    | Health check             |

## Architecture

- **Backend**: FastAPI with async orchestration via `consultation_manager`.
- **Workflow**: LangGraph for complex 3-stage deliberation state management.
- **Frontend**: React 19, Vite 7, Tailwind CSS 4, and Zustand.
- **Storage**: Lightweight JSON file persistence in `data/conversations/`.
- **Sync**: Cursor-based long-polling replaces SSE - full state snapshots with
  near-instant updates and nothing lost on dropped connections.

## Backend Regression Checks

```bash
uv run python -m unittest discover -s tests -v
```

Provider-response tests use mocked HTTPX responses with the real client and
council stages. They cover blank-completion retry recovery, exhaustion, failure
status, and deliberation fallback. They make no live provider calls or claims
about model quality. Retries do not increase the token budget or change reasoning
settings; a provider that repeatedly returns empty text may still fail and bill
for its attempts.

Ranking-validity regressions exercise real Stage 2 validation and capture the
chairman's request across all four synthesis modes with provider calls mocked.
They verify that declared-invalid orders stay diagnostic, qualitative rationale
is qualified, and invalid votes do not inflate deliberation position counts.
These checks establish prompt construction, not improved live-model answer quality.

## Frontend Regression Checks

Selected-conversation status checks and polling ignore responses from obsolete
navigation effects, so a slow previous conversation cannot replace the current
status, queue, or interactive prompt through those effects. Slow polling requests
do not overlap within an active effect.

Stop requests are tracked per conversation: stopping one conversation does not
disable another conversation's controls. Late Stop responses and local errors
are scoped to their conversation, while its saved transcript is still refreshed.
Repeated Stop clicks for the same pending request are ignored.

A delayed single-conversation deletion removes only its target from the latest
sidebar list and cache. It preserves another selected conversation, newly added
list entries, and a newer delete-confirmation dialog. If the deleted conversation
is selected when deletion finishes, selection is cleared. Delete failures retain
local conversation data and keep the existing global error handling. Clear-all
and other mutation flows are unchanged.

```bash
node --test frontend/tests/*.test.mjs
cd frontend && npm run lint && npm run build
```

The dependency-free tests execute the production polling/selection effects and
Stop/Send/Delete callbacks with controlled promises and store/API seams. They cover
navigation, cleanup, late responses, independent and duplicate Stop requests,
Send rollback/cache ownership, delayed deletion/list/dialog ownership, and
current-request controls, not rendered browser UI.

### Optional rendered send/navigation regression test

After installing frontend dependencies, run the real UI against synthetic,
intercepted API responses. Supply an installed Playwright Core module and a
sandbox-capable Chromium executable; this does not download a browser or change
production dependencies:

```bash
cd frontend
PLAYWRIGHT_MODULE=/absolute/path/to/playwright-core/index.mjs \
CHROMIUM_EXECUTABLE=/absolute/path/to/chrome-headless-shell \
node tests/send-navigation.browser.mjs
```

The script starts and stops a local Vite server on port 5197 and launches Chromium
with its sandbox enabled. At desktop and mobile viewport sizes it types and sends
a question in A, selects idle or active B through the sidebar, then releases A's
delayed started, queued, or failed response. It verifies B's selected conversation,
loading indicator, consultation status, queue, error, and send-button label remain
unchanged. These are API-mocked UI checks, not live-provider or backend integration
tests; no real API key or paid provider request is used.

### Optional rendered deletion/navigation regression test

With the same Playwright and sandbox-capable Chromium prerequisites above:

```bash
cd frontend
PLAYWRIGHT_MODULE=/absolute/path/to/playwright-core/index.mjs \
CHROMIUM_EXECUTABLE=/absolute/path/to/chrome-headless-shell \
node tests/delete-navigation.browser.mjs
```

This script owns local Vite port 5198 and verifies desktop/mobile delayed deletion:
selecting B while A is being deleted, creating C and opening a newer B confirmation,
deleting still-selected A, and a failed deletion retaining A. Requests are synthetic
and intercepted; no provider calls are made. Node tests additionally exercise the
real selection callback when starting with no selection and selecting A before its
deletion finishes. Neither suite verifies live network/provider integration.

### Optional rendered interactive-reply regression test

With the same Playwright and sandbox-capable Chromium prerequisites above:

```bash
cd frontend
PLAYWRIGHT_MODULE=/absolute/path/to/playwright-core/index.mjs \
CHROMIUM_EXECUTABLE=/absolute/path/to/chrome-headless-shell \
node tests/interactive-navigation.browser.mjs
```

Delayed Submit or Skip responses only dismiss the prompt they answered. A newer
conversation, session, or refinement round keeps its prompt and error state; an
authentication failure still reaches the global authentication handler. Polling
refreshes of the same logical prompt do not prevent normal dismissal. The tests
use intercepted synthetic API responses, not live model providers. Node callback
regressions additionally verify logical prompt identity and retryable failures.

### Optional rendered side-chat lifecycle regression test

With the same Playwright and sandbox-capable Chromium prerequisites above:

```bash
cd frontend
PLAYWRIGHT_MODULE=/absolute/path/to/playwright-core/index.mjs \
CHROMIUM_EXECUTABLE=/absolute/path/to/chrome-headless-shell \
node tests/side-chat-navigation.browser.mjs
```

Closing a side chat ends that modal's local UI session. An already submitted
request may still finish and save to its original thread, but cannot replace the
thread, draft, or error in another source’s newly opened side chat. Model selection
is unavailable while opening a thread, as it already is while sending a follow-up.
These lifecycle
checks use synthetic intercepted API responses on desktop/mobile; they do not
verify live provider behavior or cancel server-side work.

### Optional rendered new-consultation recovery regression test

With the same Playwright and sandbox-capable Chromium prerequisites above:

```bash
cd frontend
PLAYWRIGHT_MODULE=/absolute/path/to/playwright-core/index.mjs \
CHROMIUM_EXECUTABLE=/absolute/path/to/chrome-headless-shell \
node tests/creation-recovery.browser.mjs
```

When New Consultation removes an empty consultation, that successful deletion is
reflected immediately. If creating its replacement fails, retry can create a new
consultation without trying to delete the missing one again. A different
consultation selected while deletion is pending stays selected if creation fails.
Desktop/mobile browser checks cover retry, navigation, failed deletion, and normal
creation with synthetic API responses. Node callback tests additionally verify
that populated conversations are retained. These checks do not call live providers.

## Documentation

- [AGENTS.md](AGENTS.md) - Development guidelines and project standards.
- [.env.sample](.env.sample) - Configuration reference and templates.

### Synthesis navigation regression check

Synthesis controls belong to their conversation and assistant message. Switching
cached consultations keeps their loading, error, and version-tab state separate;
a pending result still updates its originating conversation. Returning to that
conversation before completion retains its busy controls.

The optional sandboxed browser check uses synthetic intercepted API responses,
including delayed success/failure and same-conversation control recovery. No model
provider is contacted. From `frontend/`, run:

```bash
PLAYWRIGHT_MODULE=/absolute/path/to/playwright-core/index.mjs \
CHROMIUM_EXECUTABLE=/absolute/path/to/chrome-headless-shell \
node tests/synthesis-navigation.browser.mjs
```

Use an installed sandbox-capable Chromium; do not disable its sandbox. This
checks desktop/mobile UI isolation, not live-provider or model-answer quality.

### Draft preservation during submission

The question and optional Negative Mode instructions remain in memory for their
conversation until the server accepts the submission (started or queued). A
failed submission leaves both fields available for editing and manual retry.
There is no automatic retry: a lost network response does not prove that the
backend rejected the original request, so check the conversation before resending.

While the initial submission is pending, another send for that conversation is
disabled, but its draft remains editable. A late success clears only the exact
submitted draft, never newer edits or another conversation's draft. Navigating
between consultations keeps their drafts separate. Drafts are not persisted to
browser storage and do not survive a page reload.

The optional rendered regression uses intercepted synthetic APIs and the same
sandbox-capable browser setup described above:

```bash
cd frontend
PLAYWRIGHT_MODULE=/absolute/path/to/playwright-core/index.mjs \
CHROMIUM_EXECUTABLE=/absolute/path/to/chrome-headless-shell \
node tests/draft-submission.browser.mjs
```

### Optional rendered IME submission regression test

The main and negative-prompt composers leave IME confirmation Enter events alone;
a later ordinary Enter still submits, and Shift+Enter inserts a newline.

```bash
cd frontend
CHROMIUM_EXECUTABLE=/path/to/chrome-headless-shell \
PLAYWRIGHT_MODULE=/path/to/playwright/index.mjs \
node tests/composition-submit.browser.mjs
```

This desktop/mobile Chromium test dispatches composition-marked keyboard events
and intercepts all API requests. It verifies our event handler, not a native OS
IME or cross-browser input-method behavior. No real provider calls are made.
The guard follows [MDN's IME keydown guidance](https://developer.mozilla.org/en-US/docs/Web/API/Element/keydown_event#keydown_events_with_ime).

## License

MIT

### Optional rendered system-theme regression test

With no saved theme preference, the interface follows operating-system color-scheme
changes while open. The theme button's label and next click follow the same current
scheme; choosing a theme explicitly keeps that preference across system changes
and reloads. React subscribes to the browser media query so context and page styles
stay in sync ([React browser API subscription guidance](https://react.dev/reference/react/useSyncExternalStore)).

```bash
cd frontend
CHROMIUM_EXECUTABLE=/path/to/chrome-headless-shell \
PLAYWRIGHT_MODULE=/path/to/playwright-core/index.mjs \
node tests/system-theme.browser.mjs
```

This sandboxed desktop/mobile check uses emulated system color preferences and
synthetic API responses. It covers both transition directions, button labels and
one-click reversal, repeated system changes, and saved manual preferences. It does
not verify physical OS scheduling, other browser engines, or live model providers.

### Authentication probe recovery

Concurrent API requests share the first authentication probe. A temporary network
failure releases that failed probe so a later request can retry without a page
reload or re-entering the key. Invalid-key and rate-limit responses still latch;
this does not retry automatically or bypass their cooldown. A late network-failed probe
cannot evict a newer probe started after an explicit authentication reset.

Run `node --test frontend/tests/authProbe.test.mjs` for controlled concurrency,
reset and cooldown regressions. With the browser variables above, run
`node frontend/tests/auth-probe-recovery.browser.mjs` for real Chromium transport
checks at desktop/mobile viewport sizes. The latter imports the real API module
with synthetic responses; it is not a rendered UI or live-provider evaluation.
See [Fetch rejection behavior](https://developer.mozilla.org/en-US/docs/Web/API/Window/fetch).

Authentication resets also fence outstanding probes and requests. Delayed responses
from the previous credential generation cannot clear a replacement key, latch its
session as invalid/rate-limited, or send queued work under that replacement key.
Explicitly clearing credentials invalidates outstanding work even when the same
key is later entered again. Obsolete requests reject as `AbortError`, without an
authentication notification or automatic mutation retry. Current-session failures
still retain the existing latch and cooldown behavior.

Run `node frontend/tests/auth-replacement.browser.mjs` with the browser variables
above for the rendered desktop/mobile replacement regression. These synthetic
checks do not exercise real credentials or providers. The ownership fence acts at
response arrival; it does not cancel server-side work already accepted, nor does
it fence response-body parsing that began before credentials changed.
See [React's guidance on ignoring obsolete asynchronous results](https://react.dev/reference/react/useEffect#fetching-data-with-effects).

### All stages through local agents (ACP)

Set `MODEL_BACKEND=acp` to use the official ACP Python SDK and pinned local
Codex/Claude adapters, Google's official Antigravity runtime, and a text-only ACP
bridge to Pi's native SDK. This covers individual answers, negative reviews, peer
ranking, deliberation, synthesis, titles, prompt refinement, skill/reference
selection, and model side chats. The application's OpenRouter key is unused in this mode;
the separate paid TypeSafe skill router is disabled even if its flag is enabled.

```bash
uv sync
npm ci --prefix agent-adapters
./agent-adapters/node_modules/.bin/codex login
claude auth login
```

The Claude login command requires the native Claude Code CLI to be installed.

Merge [.env.acp.sample](.env.acp.sample) into your `.env`, preserving your real
`API_AUTH_KEY`, then restart the backend. Every model override must use
`codex/<native-model-id>`, `claude/<native-model-id>`, `agy/<native-model-id>`, or
`pi/<provider>/<native-model-id>`; old OpenRouter IDs fail
validation. `codex/default,claude/default` uses the defaults reported by those
agents. Select only agents you have signed in to. An explicit model must appear
in the agent's advertised model list and be confirmed by it; no substitute is
selected. Traces record the actual model used for `default`.

For Antigravity on macOS, install version 1.4.5 from the
[official ACP registry](https://github.com/agentclientprotocol/registry/blob/main/antigravity-acp/agent.json).
Place the executable `agy_acp_server.par` and its matching `localharness_external`
helper in `data/agent-runtimes/antigravity/`, or set `ANTIGRAVITY_ACP_DIR` to their
directory. Sign in to your Google AI Pro or Ultra account using the native
Antigravity application first. Calls reuse macOS account storage through an
isolated profile, disable AI-credit spending, and require the session to report
the subscription tier. The client never initiates interactive authentication.

For Pi, run `./agent-adapters/node_modules/.bin/pi` and use `/login`. For example, set
`COUNCIL_MODELS=codex/default,pi/openai-codex/gpt-5.6-sol` to pair Codex with Pi
using its OpenAI OAuth login. Pi can also be the chairman or any helper model.
Pi requires an explicit provider and model; `pi/default` is rejected. The bridge
uses the pinned Pi SDK's built-in model catalog and native credential storage
(`~/.pi/agent`, or `PI_CODING_AGENT_DIR`), including locked OAuth refresh. Only
providers Pi marks as subscription-backed, with a current OAuth login, are
accepted, except for the explicit `pi/openrouter/<model-id>` route. That route
requires Pi's own stored OpenRouter API key and incurs API charges; an environment
key or OAuth login cannot replace it. The bridge verifies the resolved credential
source immediately before generation. Custom `models.json` routes, saved default
settings, extensions, tools, and session history are not loaded. Pi's SDK integration
is separate from the community `pi-acp` package.

For Antigravity, Codex, and Pi/DeepSeek consultation with Codex synthesis:

```dotenv
MODEL_BACKEND=acp
COUNCIL_MODELS=agy/gemini-3.8-flash,codex/gpt-6-astra,pi/openrouter/deepseek/deepseek-v4.1-flash-1017
CHAIRMAN_MODEL=codex/gpt-6-astra
```

The DeepSeek member uses the versioned
[DeepSeek V4.1 Flash 1017 model](https://openrouter.ai/deepseek/deepseek-v4.1-flash-1017).
The sample also sets all helper models to Codex, replacing stale API model IDs.

`CHAIRMAN_MODEL` also selects ACP synthesis. In this mode `SYNTHESIS_BACKEND`
is always `acp`; the legacy `SYNTHESIS_AGENT_MODEL` and effort settings do not
apply. Existing per-call timeouts still apply, and
`SYNTHESIS_AGENT_TIMEOUT_SECONDS` bounds synthesis and the chairman's other calls in a
brainstorm.

Each call gets its own process and temporary session directory. Children receive
an allowlisted environment without API keys or cloud/gateway routing variables.
The client verifies account authentication before sending a prompt, or stored
API-key authentication for an explicit Pi/OpenRouter model, and rejects changes
to another authentication route. It does not start
interactive login. Missing authentication, unavailable models, quota errors,
timeouts, empty answers, and incomplete output fail the call and stop sibling
calls in that stage. There is no fallback to the application's OpenRouter transport, TypeSafe, another agent,
or a different model. Account-side extra usage/credits remain governed by your
provider settings; verified account login is not a guarantee of zero charges.

ACP filesystem and terminal callbacks are unavailable and permission requests
are denied. Claude runs with no tools/settings sources in safe mode; Codex uses
read-only permissions with native shell, browser, computer, plugin, and MCP tools
disabled. These controls are not an OS sandbox for the adapter process itself.
Antigravity receives an empty enabled-tool list. Pi performs one text completion
through its model runtime, with no tool loop.
Only trusted users should have the backend API key.

Synthesis still exports complete evidence under `data/synthesis/` and saves
`result.md`, but supplies all evidence as prompt text instead of allowing file
access. Input/output is bounded at 10 MB; oversized input fails without truncation.
The agent may have a smaller model context limit. Selected skills retain their
existing context budgets. Cancellation and timeouts terminate the agent process
group. Raw vendor stderr is drained and discarded to avoid retaining credentials;
errors and safe request metadata appear in the normal trace.
Native agents may retain their own session data in their usual user directories.

This implementation supports Codex, Claude, Pi, and Antigravity. Standalone Gemini and Grok
need separate authentication/permission integrations before they can be enabled;
an arbitrary ACP command is not accepted as a subscription-safe provider.
Process-group isolation currently requires macOS or Linux; Antigravity currently
requires macOS account storage.

### Synthesis through a local subscription CLI

In `MODEL_BACKEND=openrouter` mode, Stage 3 defaults to `SYNTHESIS_BACKEND=codex`, using `gpt-6-astra` with
`SYNTHESIS_AGENT_EFFORT=xhigh`. Install Codex CLI and run `codex login` as the
same OS user who runs the backend. Subscription eligibility and usage limits
are controlled by the CLI service. Earlier council stages still use OpenRouter.

Each synthesis creates a private UUID directory under `data/synthesis/` with
`AGENTS.md`, `CLAUDE.md`, an evidence index, the original question, selected
skill/reference context, strategy guidance, and complete Stage 3 input artifacts
(responses or deliberation revisions, reviews, gaps, rankings, and labels).
The CLI reads these files over multiple turns and returns its final answer;
the council saves it as `result.md` and imports it into the conversation.
The API synthesis excerpt limits do not truncate these evidence files. Selected
skill context still follows the existing skill-selection budgets.

Set `SYNTHESIS_BACKEND=claude` to use a logged-in Claude Code subscription;
set `SYNTHESIS_AGENT_MODEL` to a Claude CLI model ID or blank for its default.
Set `SYNTHESIS_BACKEND=openrouter` to use `CHAIRMAN_MODEL` instead.
Restart the backend after configuration changes.

`SYNTHESIS_AGENT_DIR` changes the artifact location; `SYNTHESIS_AGENT_TIMEOUT_SECONDS`
(default 1800) bounds each run. Codex uses its read-only sandbox and ignores user
configuration; Claude runs in safe mode with only Read/Glob/Grep tools. Both use
existing CLI authentication, with API-key environment variables removed from the
child process. CLI login must already work without an API key; no automatic API
fallback occurs. These tool restrictions do not isolate all readable host files.
Run the backend only for trusted users, under an OS account with appropriate access.

Artifacts and CLI logs are retained for diagnosis (including failed runs), contain
conversation data, and are not committed. Delete old run directories when no longer
needed. Timeouts and task cancellation terminate the CLI process group. A failed
or empty final result fails Stage 3 rather than importing partial output.

### Offline workflow tests

Run `uv run python scripts/test_offline.py` for the backend suite with outbound
HTTP and TCP connections blocked. The runner fails on attempted network use even
if application fallback logic catches the exception.

Run `uv run python -m unittest tests.test_council_e2e -v` for the API-to-disk
scenarios alone. A sample bakery investment question exercises skill ZIP upload,
Jev skill/reference selection, council answers, gap reviews, peer ranking,
deliberation, CLI artifact export/import, polling, and saved conversation results.
Tests cover Codex success, Claude success with a failed council member, CLI failure
without API fallback, and re-synthesis without repeated provider calls. Provider
responses and CLI execution are mocked; no subscription or API usage is incurred.
These tests verify orchestration and persistence, not model answer quality or the
interactive frontend. All generated data lives in temporary directories.

`tests/test_acp_client.py` uses a real local fake ACP peer to verify authentication
rejection, exact model selection, independent sessions, complete context,
permission denial, timeout/cancellation cleanup, and no API fallback without
consuming a subscription.
Run `npm test --prefix agent-adapters` for the native launcher's configuration
and error-privacy checks, plus Pi authentication, exact model selection, failure
handling, and cancellation. Run `node --test frontend/tests/model-names.test.mjs`
for model labels with Pi's provider/model IDs.

### On-demand live E2E run

This separate runner makes **real calls using your configured model backend**.
In OpenRouter mode it uses OpenRouter plus Codex synthesis; in ACP mode all calls
use the configured local agents, including any explicit Pi/OpenRouter API route
and the configured chairman.
It is excluded from unittest discovery and CI. It refuses to run without `--run-live`:

```bash
uv run python scripts/live_e2e.py --run-live
```

The default [bakery expansion problem](scripts/examples/bakery-expansion.md) asks for
rental versus purchase analysis, scenario calculations, and a reversible experiment.
The runner exercises the real authenticated API in-process (no server needs to be
started), the background manager, skill ZIP upload/selection, answers from all configured
council models, generated gap review, peer rankings, deliberation, and Codex Astra xhigh
synthesis. Jev is used when enabled in your environment; otherwise the configured skill
router/fallback applies. Interactive clarification and browser UI are outside this run.

Use the existing `.env` credentials and `codex login` for the same OS user. Each invocation
creates isolated storage under `data/live-e2e/<uuid>/`; it does not modify normal
conversations, installed skills, local source toggles, or `.env`. Stage progress is printed.
The directory retains the question, conversation JSON, synthesis knowledge base, CLI logs,
and `report.json`. Exit status 0 means every structural check passed; status 1 means a
stage failed or evidence was incomplete. Review the answer yourself for numerical accuracy
and decision quality; this report is not an automatic semantic benchmark.

For a different problem or artifact location:

```bash
uv run python scripts/live_e2e.py --run-live --problem-file /absolute/path/problem.md --output-dir /absolute/path/runs
```

Normal offline tests only verify this runner's opt-in guard and result checks. They never
execute its live workflow. This command can take several minutes and uses the configured
council's normal request/token limits plus the CLI synthesis timeout.

## Rust CLI development

On `development`, the [macOS council CLI](cli/README.md) runs a complete consultation
from the terminal with a local backend and your existing `.env` settings, including
negative mode, deliberation, skills and prompt refinement. A run survives closing the
terminal and restarting the backend, and a model call that may already have been billed
is never sent again without your consent. The CLI guide covers setup, commands and
limits.

The backend serves it through `/api/basic-runs` (`cli_basic_api_version: 1` in
`/api/config`). See the [implementation plan](cli/PLAN.md) and
[progress log](cli/PROGRESS.md) for background. The focused contributor check is
`bash .ci/check-cli.sh` (Rust/Cargo, rustfmt, and Clippy), which does not require a
full application build.
