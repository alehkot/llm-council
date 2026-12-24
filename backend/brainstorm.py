"""Brainstorm mode: members add ideas in rounds, then the chairman grooms and shortlists.

The usual council converges on one answer. Here nobody judges while ideas are collected,
grooming merges only duplicates, and the chairman chooses without knowing whose ideas they
are. The shortlist can be skipped, and then every idea is returned.
Prompts are built from saved replies in a fixed order and unreadable replies have a
fallback, because a CLI run replays all of this (see run_ledger).
"""

from __future__ import annotations

import re
from typing import Any

from .agent_synthesis import evidence_messages
from .config import SYNTHESIS_AGENT_TIMEOUT_SECONDS
from .council import (
    ProgressCallback,
    _gather_model_calls,
    build_label_mapping,
    run_synthesis,
)
from .model_client import query_model
from .trace import TraceCollector

SHORTLIST_SIZE = 5


async def _ask(
    models: list[str],
    messages: list[dict[str, str]],
    stage: str,
    trace: TraceCollector | None,
    progress: ProgressCallback,
    **options: Any,
) -> list[tuple[str, str]]:
    """Ask all models at once. One that failed has an empty reply."""

    async def ask(model: str) -> tuple[str, str]:
        if progress:
            await progress(model, "running", None)
        response = await query_model(
            model, messages, trace=trace, trace_stage=stage, **options
        )
        text = str((response or {}).get("content") or "").strip()
        if progress:
            await progress(model, "complete" if text else "failed", None)
        return model, text

    return await _gather_model_calls([ask(model) for model in models])


async def _ask_chairman(
    model: str,
    prompt: str,
    stage: str,
    trace: TraceCollector | None,
    progress: ProgressCallback,
) -> str:
    """The chairman's reply, or nothing if the call failed."""
    [(_, text)] = await _ask(
        [model],
        [{"role": "user", "content": prompt}],
        stage,
        trace,
        progress,
        timeout=SYNTHESIS_AGENT_TIMEOUT_SECONDS,
    )
    return text


def _pool(answers: list[dict[str, Any]]) -> tuple[str, dict[str, str]]:
    """Everyone's ideas without model names, and whose label is whose."""
    usable = [answer for answer in answers if not answer["failed"]]
    labels, label_to_model = build_label_mapping(usable)
    text = "\n\n".join(
        f"{label}:\n{answer['response']}" for label, answer in zip(labels, usable)
    )
    return text, label_to_model


async def collect_ideas(
    models: list[str],
    question: str,
    answers: list[dict[str, Any]],
    number: int,
    rounds: int,
    system_prompt: str | None,
    trace: TraceCollector | None = None,
    progress: ProgressCallback = None,
) -> list[dict[str, Any]]:
    """Run one round. Each member's new ideas are added to its earlier answer."""
    pool, _ = _pool(answers)
    if pool:
        task = f"""Ideas from every member so far:

{pool}

Add at least 5 ideas that are not listed above. Take directions nobody has tried, combine or extend ideas from different members into something new, or drop an assumption that most of them share. Do not repeat or reword a listed idea."""
    else:
        task = "Give at least 8 ideas that take different approaches, not variations of one approach. Include a few bold or unusual ones, even if you doubt them."
    prompt = f"""You are one of several members of a brainstorm. This is round {number} of {rounds}.

Question: {question}

{task}

Quantity and variety matter now. Judging comes later, so do not rank, compare or recommend ideas, and do not settle on one answer. For each idea, give a short title and one to three sentences on what it is and how it would work. Return only the list of new ideas."""
    messages = [{"role": "user", "content": prompt}]
    if system_prompt:
        messages.insert(0, {"role": "system", "content": system_prompt})

    texts = {
        answer["model"]: answer["response"]
        for answer in answers
        if not answer["failed"]
    }
    heading = f"### Round {number}\n\n" if rounds > 1 else ""
    for model, text in await _ask(models, messages, "brainstorm", trace, progress):
        if text:
            earlier = f"{texts[model]}\n\n" if model in texts else ""
            texts[model] = earlier + heading + text
    return [
        {
            "model": model,
            "response": texts.get(model, "[Model failed to respond]"),
            "failed": model not in texts,
        }
        for model in dict.fromkeys([*models, *texts])
    ]


async def groom_ideas(
    model: str,
    question: str,
    answers: list[dict[str, Any]],
    trace: TraceCollector | None = None,
    progress: ProgressCallback = None,
) -> list[dict[str, Any]]:
    """Let the chairman merge duplicates. Without its reply the ideas stay as they are."""
    pool, label_to_model = _pool(answers)
    prompt = f"""Several members brainstormed on this question:

{question}

Their ideas:

{pool}

Groom these ideas into one clean list of separate options.
- Merge ideas only when they are the same idea in different words. Keep ideas apart when their approach differs, even if they share a theme.
- Keep every distinct idea, including the unusual ones. Leave out only text that is not an idea for this question. Do not add ideas of your own.
- Make each idea clear on its own: what it is and how it would work.
- Put related ideas next to each other, but do not rank, judge or recommend any.

Write every idea exactly in this form, and write nothing else:

### 1. Short title
One to three sentences.
From: Response A, Response C"""
    text = await _ask_chairman(model, prompt, "grooming", trace, progress)
    ideas = parse_ideas(text, label_to_model)
    if len(ideas) > 1:
        return ideas
    # A failed call, a refusal or an unclear list must not cost the members' ideas. Their
    # styles differ too much to split them, so the whole text stands in for one idea.
    title = "All ideas (grooming failed)"
    return [{"id": 1, "title": title, "details": pool, "models": []}]


def parse_ideas(text: str, label_to_model: dict[str, str]) -> list[dict[str, Any]]:
    """Read a groomed list. A reply that is not clearly one gives no ideas."""
    headed = re.search(r"^#", text, re.M)
    mark = r"#{1,6}[\W_]*?" if headed else ""
    titles = list(
        re.finditer(rf"^{mark}(\**)(?:Idea\s+)?(\d+)[.):]\s*(\S.*)$", text, re.M | re.I)
    )
    # Without headings, numbers that do not simply count up may be steps of an idea.
    counted = [int(title[2]) for title in titles] == [*range(1, len(titles) + 1)]
    if not (headed or counted):
        return []
    ideas = []
    ends = [title.start() for title in titles[1:]] + [len(text)]
    for position, (title, end) in enumerate(zip(titles, ends), start=1):
        name, details = title[1] + title[3], text[title.end() : end]
        # The whole idea may be on one line: "1. **Title**: text".
        inline = r"\*\*(.+?)(?:[:.]\*\*|\*\*\s*[:.–—-]\s)\s*(.*)"
        if one_line := re.match(inline, name):
            name, details = one_line[1], one_line[2] + details
        source = re.search(r"^[\W_]*From[\W_]+Responses?\b(.*)$", details, re.M)
        letters = re.findall(r"\b[A-Z](?![a-zA-Z])", source[1]) if source else []
        labels = [f"Response {letter}" for letter in letters]
        if source:
            details = details[: source.start()] + details[source.end() :]
        ideas.append(
            {
                "id": position,
                "title": name.replace("**", "").strip(" *_#:"),
                "details": details.strip(),
                "models": [label_to_model[x] for x in labels if x in label_to_model],
            }
        )
    return ideas


async def shortlist_ideas(
    model: str,
    question: str,
    ideas: list[dict[str, Any]],
    trace: TraceCollector | None = None,
    progress: ProgressCallback = None,
) -> dict[str, Any]:
    """Let the chairman choose. Without a readable choice the shortlist is empty."""
    if len(ideas) < 2:
        return {"shortlist": [], "reasons": ""}
    listed = "\n\n".join(
        f"Idea {idea['id']}: {idea['title']}\n{idea['details']}" for idea in ideas
    )
    prompt = f"""A brainstorm on this question produced the ideas below.

Question: {question}

{listed}

Choose the {min(SHORTLIST_SIZE, len(ideas))} ideas that most deserve to be worked out further.
- Judge each idea on its own merits: how much it would help, whether it can be done, and what makes it different.
- Choose ideas that differ from each other. Include at least one bold idea if it could pay off; do not pick only the safest ones.
- For each choice, say in one or two sentences why it deserves the place and what could make it fail.

End with your choices, best first, exactly in this form and with nothing after them:

SHORTLIST:
1. Idea 7
2. Idea 2"""
    text = await _ask_chairman(model, prompt, "shortlist", trace, progress)
    return parse_choice(text, {idea["id"] for idea in ideas})


def parse_choice(text: str, known: set[int]) -> dict[str, Any]:
    """Read the chosen ideas, best first. Unknown and repeated ideas do not count."""
    # The last line that starts with the word, or nearly, and has numbered lines below it.
    heading = r"(.*)^[\W_]*(?:\w+ ){0,2}SHORTLIST\b[^\n]*$(.*?^[\W_]*\d+[.):].*)"
    parts = re.fullmatch(heading, text, re.S | re.M | re.I)
    reasons, choices = parts.groups() if parts else (text, text)
    lines = r"^[\W_]*\d+[.):].*?Idea\W*(\d+)"
    numbers = re.findall(lines, choices, re.M | re.I)
    picks = [number for number in map(int, numbers) if number in known]
    return {
        "shortlist": list(dict.fromkeys(picks))[:SHORTLIST_SIZE],
        "reasons": reasons.strip() or text,
    }


async def write_up_ideas(
    question: str,
    board: dict[str, Any],
    skills: str | None,
    additional_guidance: str | None,
    trace: TraceCollector | None = None,
    progress: ProgressCallback = None,
) -> dict[str, Any]:
    """Let the chairman work out the shortlist, or else every idea, as separate options."""
    ideas = {
        idea["id"]: {key: idea[key] for key in ("id", "title", "details")}
        for idea in board["ideas"]
    }
    if board["skip_shortlist"]:
        strategy = "all_ideas"
        evidence = {"ideas": list(ideas.values())}
    else:
        strategy = "shortlist"
        shortlist = [ideas.pop(number) for number in board["shortlist"]]
        evidence = {
            "shortlist": shortlist,
            "reasons": board["reasons"],
            "other_ideas": list(ideas.values()),
        }
    artifacts = {
        "question": question,
        "skills": skills,
        "guidance": {
            "strategy": strategy,
            "additional_guidance": additional_guidance,
        },
        "evidence": evidence,
    }
    result = await run_synthesis(
        artifacts,
        lambda: evidence_messages(artifacts),
        trace,
        progress,
        timeout=SYNTHESIS_AGENT_TIMEOUT_SECONDS,
    )
    if strategy == "all_ideas":
        text = add_left_out_ideas(result["response"], board["ideas"])
        result = {**result, "response": text}
    return result


def add_left_out_ideas(text: str, ideas: list[dict[str, Any]]) -> str:
    """Every idea was asked for, so add those without a heading of their own."""
    if len(ideas) == 1:  # The members' whole lists, which cannot be checked this way.
        return f"{text}\n\n## {ideas[0]['title']}\n\n{ideas[0]['details']}"

    def words(line: str) -> str:
        # "### Option 7: Title" is as good as the "### 7. Title" that was asked for.
        found = re.findall(r"[^\W_]+", line.casefold())
        return " ".join(word for word in found if word not in ("idea", "option")) + " "

    # Other lines, and other headings, may only mention an idea that has been left out.
    # ponytail: an idea with a reworded title is repeated, which beats losing one.
    headings = [words(line) for line in re.findall(r"^(?:#|\*\*).*", text, re.M)]
    left_out = [
        f"### {idea['id']}. {idea['title']}\n\n{idea['details']}".strip()
        for idea in ideas
        if words(idea["title"]) not in headings
        and not any(
            heading.startswith(words(f"{idea['id']} {idea['title']}"))
            for heading in headings
        )
    ]
    return "\n\n".join(
        [text, "## Not covered above", *left_out] if left_out else [text]
    )
