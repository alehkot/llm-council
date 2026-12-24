# council CLI

`council` runs a complete LLM Council consultation from the macOS terminal. It sends
your question to the local backend, asks you what the council needs to know, follows
its progress and prints the final answer. You can read what each member said, export
the result, and reopen it later.

The backend does the work, so closing the terminal never stops a consultation. A run
uses the models and stages configured in the backend's `.env`, as the web app does:
OpenRouter or ACP agents, negative mode, deliberation, pairwise ranking, and skills.

## Build and start

From the repository root:

```sh
cargo install --path cli --locked   # puts council on your PATH
uv run python -m backend.main       # leave this running
```

In another terminal:

```sh
council setup
council ask 'Compare these approaches…'
```

`setup` asks for the backend's API key without showing it, checks it, and stores it in
the macOS Keychain. The key is never accepted in arguments, environment variables or
piped input. `--backend-url http://127.0.0.1:8002` selects another backend on this Mac,
which has its own Keychain entry. Other hosts are refused.

## Ask

```sh
council ask                              # write the question in your editor
council ask --file question.md
cat question.md | council ask -
council ask --refine 'Rough idea…'       # a model improves the question; you approve it
council ask --negative-prompt 'Hidden costs' 'Which oven?'
council ask --brainstorm 'How can we sell more bread?'   # --brainstorm=3 for three rounds
council ask --brainstorm --no-shortlist 'How can we sell more bread?'   # every idea
council ask --skill SKILL_ID 'Which oven?'   # repeatable; see: council skills
council ask --detach 'Work in the background'
```

The editor is `$VISUAL`, `$EDITOR` or `vi`. `--negative-prompt` names concerns for the
critique stage and needs negative mode on the backend.

`--brainstorm` collects many ideas instead of converging on one answer. The chairman
splits the question into directions, and the members look in different ones. They add
ideas in each round (1 to 5, two by default), and after each round the chairman merges
duplicates and sorts the ideas into themes. A round that adds almost nothing new is the
last one. Then the chairman chooses the best five, and the final answer describes these as
separate options. With `--no-shortlist` nothing is chosen and the final answer covers
every idea, theme by theme. A brainstorm does not use negative mode, so it cannot be
combined with `--negative-prompt`.

Questions from the council appear on the terminal even when the question itself is
piped in. Each form is shown in full first; type `answer`, `skip` or `leave`. Then, for
each field:

- Enter accepts the default, if one is shown. Nothing is chosen for you otherwise.
- `/omit` leaves an optional field empty and `/leave` stops without answering.
- `/edit` opens your editor; use it for text over 240 bytes.
- Start a line with `//` to send text that begins with a slash.

A question waits until you answer it, also across backend restarts.

The final answer goes to stdout and everything else to stderr, so
`council ask … > answer.md` saves only the answer.

## Leave, come back, inspect

```sh
council resume RUN
council show RUN
council show RUN --stage answers    # or negative, reviews, deliberation, ideas, all
council history
council export RUN --output answer.md
council cancel RUN
```

Every run prints its ID and its `resume` command before anything is sent. Ctrl-C only
detaches. If the backend goes away, the CLI keeps trying for about a minute, also to
deliver an answer you just gave; after that, use `resume`. `resume` never repeats a
finished model call.

`history` lists the latest 100 CLI runs. `export` writes the backend's Markdown
document and never overwrites a file. `cancel` stops one run, but cannot recall a
request that a provider has already accepted.

## Calls that may have been billed

If the backend stops, or a model fails, after a call was sent, nobody can tell whether
it was billed. The run then pauses, names the calls, and asks before sending them
again. Without a terminal it prints the command that gives this consent:

```sh
council retry RUN --revision REVISION
```

A revision covers exactly the calls it names, once. Finished replies are always kept.
Three calls are exempt: if automatic skill selection, reference selection or the
directions of a brainstorm are lost, the council continues without the result, as it does
in the web app.

A run keeps the settings it started with. If they change in `.env`, it does not
continue under different ones: restore them and restart the backend, or start a new
run. An answer given meanwhile is saved. Updating the backend during a run can also
end that run; its saved stages stay readable.

## Scripts

`--json` prints one structured result on stdout. `--non-interactive` never asks
anything; a run that needs you stays open and the command exits with 3.

| Exit code | Meaning |
| --- | --- |
| 0 | Done, or submitted with `--detach` |
| 1 | Failed or cancelled |
| 2 | Invalid arguments, or no saved key |
| 3 | Waiting for your answer or your consent |
| 130 | Detached with Ctrl-C |

In a run's JSON, `provenance` holds its saved `council_selection`, its `progress`,
`labels` (which model is "Response A") and `ranking` (models, best first). `show --json`
always prints the whole run, whatever the `--stage`.

## Limits

- Use one backend process, not several Uvicorn workers. `CONSULTATION_POOL_SIZE` limits
  how many CLI runs work at once, separately from web consultations.
- If OpenRouter writes the final answer and it does not fit the chairman model's context or
  output limit, the run fails with its earlier stages saved. With `--no-shortlist` only the
  part that does not fit is replaced by its ideas as they were collected. An agent's failed
  answer pauses the run instead, like any other call.
- Runs are independent. There are no follow-up questions, side chats or skill
  management; use the web app for those.
- Submissions are recorded in `~/.council-receipts`, readable only by you and without
  the key, so a lost reply can be recovered by `resume` without a second run. A damaged
  receipt is refused rather than repaired. Do not move that directory during a
  submission.

## Verification

```sh
bash .ci/check-cli.sh
uv run python -m unittest tests.test_basic_runs
```

The Rust suite includes whole consultations over real HTTP against a disposable backend
with fake models. It needs the repository's `uv` environment and touches neither the
Keychain nor a provider. The [manual checks](tests/manual/README.md) drive the real
binary with a real terminal and Keychain. No check calls a real model.
