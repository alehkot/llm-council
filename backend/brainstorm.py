"""Brainstorm mode: members add ideas in rounds, then the chairman grooms and shortlists.

The usual council converges on one answer. Here nobody judges while ideas are collected,
grooming only finds duplicates and themes, and the chairman chooses without knowing whose
ideas they are. The shortlist can be skipped, and then every idea is returned.

Members write ideas in one short form, so code can keep them as records and prompts stay
short: later rounds see titles, the chairman grooms and chooses from one short line for
each idea, and a write-up of every idea is made one theme at a time.
Prompts are built from saved replies in a fixed order and unreadable replies have a
fallback, because a CLI run replays all of this (see run_ledger).
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from itertools import groupby
from typing import Any

from pydantic import BaseModel, ValidationError

from .agent_synthesis import evidence_messages
from .config import SYNTHESIS_AGENT_TIMEOUT_SECONDS, SYNTHESIS_MODEL
from .council import (
    ProgressCallback,
    _gather_model_calls,
    extract_json_object,
    run_synthesis,
)
from .model_client import query_model
from .trace import TraceCollector

SHORTLIST_SIZE = 5
THEME_LIMIT = 8
PART_SIZE = 8  # Ideas in one call of a write-up that covers them all.
UNSEPARATED = "Ideas that could not be separated"

IDEA_FORM = """### 1. Title that says what the idea is
One to three sentences on what it is and how it would work."""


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


def _replies(answers: list[dict[str, Any]]) -> list[tuple[str, str]]:
    """Each member's reply in each round, in a fixed order."""
    return [
        (answer["model"], reply.strip())
        for answer in answers
        if not answer["failed"]
        for reply in re.split(r"^### Round \d+$", answer["response"], flags=re.M)
        if reply.strip()
    ]


def _clean(title: str) -> str:
    # A "#" at the end can belong to the title, as in "C#".
    return " ".join(title.replace("**", "").split()).lstrip(" *_#:").rstrip(" *_:")


def read_ideas(text: str) -> list[dict[str, Any]]:
    """The ideas in a reply that keeps to IDEA_FORM. Any other reply gives none."""
    form = r"^#{1,6}[ *_]*(?:Idea\s+)?(\d+)[.):]\s*(\S.*)$"
    titles = list(re.finditer(form, text, re.M | re.I))
    # Numbers that do not count up from 1, or a list above the first title, mean that
    # some ideas are in another form. Reading only the others would lose them.
    intro = text[: titles[0].start()] if titles else ""
    if [int(title[1]) for title in titles] != [*range(1, len(titles) + 1)] or re.search(
        r"^\s*(?:[-*+•–]\s|\*\*[^*\s]|\d+[.)])", intro, re.M
    ):
        return []
    ends = [title.start() for title in titles[1:]] + [len(text)]
    ideas = []
    for title, end in zip(titles, ends):
        details = text[title.end() : end].strip()
        if details.count("```") % 2:  # The end of a fence around the whole list.
            details = details.replace("```", "").strip()
        ideas.append({"title": _clean(title[2]), "details": details})
    return ideas


def _brief(text: str) -> str:
    """One short line, for prompts that list everything there is."""
    line = " ".join(text.split())
    return line if len(line) <= 500 else line[:500] + "…"


def _all_in_brief(ideas: list[dict[str, Any]]) -> list[str]:
    """Groomed ideas for a prompt in which a model has to choose from all of them."""
    return [
        _brief(
            f"Idea {idea['id']} ({idea['theme']}): {idea['title']}: {idea['details']}"
        )
        for idea in ideas
    ]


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
    known = [
        _brief(idea["title"])
        for _, reply in _replies(answers)
        for idea in read_ideas(reply) or [{"title": reply}]
    ]
    if known:
        titles = "\n".join(f"- {title}" for title in known)
        task = f"""The titles of all ideas so far:

{titles}

Add at least 5 ideas that are not listed above. Take directions nobody has tried, combine or extend listed ideas into something new, or drop an assumption that most of them share. Do not repeat or reword a listed idea."""
    else:
        task = "Give at least 8 ideas that take different approaches, not variations of one approach. Include a few bold or unusual ones, even if you doubt them."
    prompt = f"""You are one of several members of a brainstorm. This is round {number} of {rounds}.

Question: {question}

{task}

Quantity and variety matter now. Judging comes later, so do not rank, compare or recommend ideas, and do not settle on one answer. Write each new idea in exactly this form, numbered from 1, and write nothing else:

{IDEA_FORM}"""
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
    """Let the chairman find duplicates and themes. It only sees and names numbers."""
    ideas = []
    for member, reply in _replies(answers):
        found = read_ideas(reply) or await _extract(model, question, reply, trace)
        ideas += [{**idea, "models": [member]} for idea in found]
    if not ideas:
        return []
    # ponytail: one call compares all ideas, at most 500 characters each. Compare them in
    # batches if brainstorms grow to hundreds of ideas.
    listed = "\n".join(
        f"{n}. " + _brief(f"{idea['title']}: {idea['details']}")
        for n, idea in enumerate(ideas, start=1)
    )
    prompt = f"""Several members brainstormed on this question:

{question}

Their ideas:

{listed}

Sort these ideas. Refer to them only by number, and do not judge them.
- themes: put every number into exactly one theme. Group ideas that take a similar approach. Use as few themes as fit, at most {THEME_LIMIT}, and give each a short name in the language of the question.
- duplicates: list numbers together only when they are the same idea in different words, the clearest version first. Ideas that share a theme or a goal but take a different approach are not duplicates.

Reply with only this JSON:

{{"themes": [{{"name": "Short name", "ideas": [1, 2, 5]}}], "duplicates": [[2, 5]]}}"""
    return arrange_ideas(
        ideas, await _ask_chairman(model, prompt, "grooming", trace, progress)
    )


async def _extract(
    model: str, question: str, reply: str, trace: TraceCollector | None
) -> list[dict[str, Any]]:
    """Have the ideas of one reply that ignored IDEA_FORM copied into it."""
    prompt = f"""A member of a brainstorm on this question did not write its ideas in the usual form.

Question: {question}

Its reply:

{reply}

Copy every idea from the reply into exactly this form, numbered from 1, and write nothing else. Do not add, merge, judge or leave out ideas. If the reply holds no ideas for the question, write only NO IDEAS.

{IDEA_FORM}"""
    text = await _ask_chairman(model, prompt, "grooming", trace, None)
    if text.strip(" .*") == "NO IDEAS":
        return []
    # An unreadable copy must not cost the member's ideas, so its whole reply stays.
    return read_ideas(text) or [{"title": UNSEPARATED, "details": reply}]


class _Theme(BaseModel):
    name: str
    ideas: list[int]


class _Grooming(BaseModel):
    themes: list[_Theme]
    duplicates: list[list[int]] = []


def arrange_ideas(ideas: list[dict[str, Any]], text: str) -> list[dict[str, Any]]:
    """Merge and order the ideas by the numbers in the chairman's reply. None gets lost."""
    numbered = {n: {**idea, "also": []} for n, idea in enumerate(ideas, start=1)}
    themes: dict[str, list[int]] = {}
    try:
        plan = _Grooming.model_validate(extract_json_object(text))
    except ValidationError:
        themes["Not grouped (grooming failed)"] = [*numbered]
    else:
        for numbers in plan.duplicates:
            known = [
                number
                for number in numbers
                # Whole replies are not the same idea, although their titles are equal.
                if number in numbered and numbered[number]["title"] != UNSEPARATED
            ]
            for number in known[1:]:
                kept, other = numbered[known[0]], numbered[number]
                if other is kept:
                    continue
                kept["also"] += [other["title"], *other["also"]]
                kept["models"] = [*dict.fromkeys(kept["models"] + other["models"])]
                for n, idea in numbered.items():
                    if idea is other:
                        numbered[n] = kept
        for theme in plan.themes[:THEME_LIMIT]:
            name = _clean(theme.name) or "Other ideas"
            themes.setdefault(name, []).extend(theme.ideas)
        themes.setdefault("Other ideas", []).extend(numbered)  # Those it left out.

    arranged: list[dict[str, Any]] = []
    for theme_name, numbers in themes.items():
        for idea in [numbered[number] for number in numbers if number in numbered]:
            if "id" in idea:
                continue
            also = [t for t in dict.fromkeys(idea.pop("also")) if t != idea["title"]]
            if also:
                note = f"Also suggested as: {'; '.join(also)}"
                idea["details"] = f"{idea['details']}\n\n{note}".strip()
            idea |= {"id": len(arranged) + 1, "theme": theme_name}
            arranged.append(idea)
    return arranged


async def shortlist_ideas(
    model: str,
    question: str,
    ideas: list[dict[str, Any]],
    trace: TraceCollector | None = None,
    progress: ProgressCallback = None,
) -> dict[str, Any]:
    """Let the chairman choose. Without a readable choice the shortlist is empty."""
    if len(ideas) < 2:  # Nothing to choose.
        return {"shortlist": [idea["id"] for idea in ideas], "reasons": ""}
    listed = "\n".join(_all_in_brief(ideas))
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
    lines = r"^[\W_]*\d+[.):].*?Idea[^\w\n]*(\d+)"
    numbers = re.findall(lines, choices, re.M | re.I)
    picks = [number for number in map(int, numbers) if number in known]
    return {
        "shortlist": list(dict.fromkeys(picks))[:SHORTLIST_SIZE],
        "reasons": (reasons.strip() if picks else "") or text,
    }


def write_up_parts(ideas: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """Split the ideas by theme, and long themes again, so that no write-up gets long."""
    parts: dict[str, list[dict[str, Any]]] = {}
    for theme, group in groupby(ideas, key=lambda idea: idea["theme"]):
        found = list(group)
        for start in range(0, len(found), PART_SIZE):
            name = f"{theme} (part {start // PART_SIZE + 1})" if start else theme
            # A theme that is called like this part of another one joins it.
            parts.setdefault(name, []).extend(found[start : start + PART_SIZE])
    return parts


async def write_up_ideas(
    question: str,
    board: dict[str, Any],
    skills: str | None,
    additional_guidance: str | None,
    written: dict[str, str],
    save: Callable[[dict[str, str]], Awaitable[None]],
    trace: TraceCollector | None = None,
    progress: ProgressCallback = None,
) -> dict[str, Any]:
    """Let the chairman work out the shortlist, or else every idea, as separate options.

    Every idea means one call for each part. `written` holds the parts that were saved
    before a restart, and `save` keeps each new one.
    """

    async def write(
        strategy: str, evidence: dict[str, Any], progress: ProgressCallback
    ) -> dict[str, Any]:
        artifacts = {
            "question": question,
            "skills": skills,
            "guidance": {
                "strategy": strategy,
                "additional_guidance": additional_guidance,
            },
            "evidence": evidence,
        }
        return await run_synthesis(
            artifacts,
            lambda: evidence_messages(artifacts),
            trace,
            progress,
            timeout=SYNTHESIS_AGENT_TIMEOUT_SECONDS,
        )

    ideas = {
        idea["id"]: {key: idea[key] for key in ("id", "title", "details")}
        for idea in board["ideas"]
    }
    if not board["skip_shortlist"]:
        shortlist = [ideas.pop(number) for number in board["shortlist"]]
        evidence = {
            "shortlist": shortlist,
            "reasons": board["reasons"],
            # Titles are enough, unless the write-up has to choose.
            "other_ideas": [f"Idea {n}: {idea['title']}" for n, idea in ideas.items()]
            if shortlist
            else _all_in_brief(board["ideas"]),
        }
        return await write("shortlist", evidence, progress)

    texts = []
    failure = None
    # ponytail: one part after another, because a CLI run knows a model's calls by their
    # order. Give the calls names in run_ledger to write the parts at the same time.
    for name, part in write_up_parts(board["ideas"]).items():

        async def report(_: str, *update: Any, name: str = name) -> None:
            if progress:
                await progress(name, *update)

        if name in written:
            await report("", "complete", None)
        else:
            evidence = {"ideas": [ideas[idea["id"]] for idea in part]}
            try:
                result = await write("all_ideas", evidence, report)
            except Exception as error:  # The other parts are still worth having.
                failure = error
                print(f"Warning: The write-up of {name!r} failed: {error}")
            else:
                text = add_left_out_ideas(result["response"], part)
                written = {**written, name: text}
                await save(written)
        texts.append(
            f"## {name}\n\n{written.get(name) or add_left_out_ideas('', part)}"
        )
    if failure and not written:
        raise failure
    return {"model": SYNTHESIS_MODEL, "response": "\n\n".join(texts)}


def add_left_out_ideas(text: str, ideas: list[dict[str, Any]]) -> str:
    """Every idea was asked for, so add those without a heading of their own."""

    def words(line: str) -> str:
        # "### Option 7: Title" is as good as the "### 7. Title" that was asked for.
        found = re.findall(r"[^\W_]+", line.casefold())
        return " ".join(word for word in found if word not in ("idea", "option")) + " "

    # Other lines, and other headings, may only mention an idea that has been left out.
    # ponytail: an idea with a reworded title is repeated, which beats losing one.
    headings = [words(line) for line in re.findall(r"^(?:#|\*\*).*", text, re.M)]
    # The title is enough if only one idea has it, because options may be renumbered.
    titles = {*headings, *(re.sub(r"^\d+ ", "", heading) for heading in headings)}
    names = [words(idea["title"]) for idea in ideas]
    left_out = [
        f"### {idea['id']}. {idea['title']}\n\n{idea['details']}".strip()
        for idea, name in zip(ideas, names)
        if not (name in titles and names.count(name) == 1)
        and not any(heading.startswith(f"{idea['id']} {name}") for heading in headings)
    ]
    if left_out:
        left_out.insert(0, "_Not covered by the write-up, so shown as collected:_")
    return "\n\n".join(filter(None, [text, *left_out]))
