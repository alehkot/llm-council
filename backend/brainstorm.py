"""Brainstorm mode: members add ideas in rounds, which the chairman grooms and shortlists.

The usual council converges on one answer. Here nobody judges while ideas are collected,
grooming only finds duplicates and themes, and the chairman chooses without knowing whose
ideas they are. The shortlist can be skipped, and then every idea is returned.

Members with the same prompt have the same ideas. So the chairman first splits the
question into directions, and the members look in different ones. The directions are also
the first themes, and later rounds aim at the thin themes.

Members write ideas in one short form, so code can keep them as records and prompts stay
short: a round is groomed against the titles of earlier ideas before the next one starts,
members see titles, the chairman chooses from one short line for each idea, and a write-up
of every idea is made one theme at a time.
Prompts are built from saved replies in a fixed order and unreadable replies have a
fallback, because a CLI run replays all of this (see run_ledger).
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable
from itertools import chain, count, cycle, groupby, islice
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
DIRECTIONS = 6  # Fewer than THEME_LIMIT, so that ideas can bring other themes.
THEME_LIMIT = 8
PART_SIZE = 8  # Ideas in one call of a write-up that covers them all.
UNSEPARATED = "Ideas that could not be separated"
UNGROUPED = "Not grouped (grooming failed)"
OTHER = "Other ideas"
ALSO = "Also suggested as: "  # Starts the last line of an idea that others repeated.

IDEA_FORM = """### 1. Title that says what the idea is
One to three sentences on what it is and how it would work."""


async def _ask(
    requests: list[tuple[str, list[dict[str, str]]]],
    stage: str,
    trace: TraceCollector | None,
    progress: ProgressCallback,
    **options: Any,
) -> list[tuple[str, str]]:
    """Ask all models at once. One that failed has an empty reply."""

    async def ask(model: str, messages: list[dict[str, str]]) -> tuple[str, str]:
        if progress:
            await progress(model, "running", None)
        response = await query_model(
            model, messages, trace=trace, trace_stage=stage, **options
        )
        text = str((response or {}).get("content") or "").strip()
        if progress:
            await progress(model, "complete" if text else "failed", None)
        return model, text

    return await _gather_model_calls([ask(*request) for request in requests])


async def _ask_chairman(
    model: str,
    prompt: str,
    stage: str,
    trace: TraceCollector | None,
    progress: ProgressCallback,
) -> str:
    """The chairman's reply, or nothing if the call failed. Every step has a fallback."""
    request = (model, [{"role": "user", "content": prompt}])
    try:
        [(_, text)] = await _ask(
            [request], stage, trace, progress, timeout=SYNTHESIS_AGENT_TIMEOUT_SECONDS
        )
    except Exception as error:  # An agent raises where OpenRouter returns nothing.
        print(f"Warning: The chairman's {stage} call failed: {error}")
        if progress:
            await progress(model, "failed", None)
        return ""
    return text


def round_replies(answers: list[dict[str, Any]], number: int) -> list[tuple[str, str]]:
    """The members that replied in this round, and their replies, in a fixed order."""
    replies = []
    for answer in answers:
        if not answer["failed"]:
            parts = re.split(r"^### Round (\d+)$", answer["response"], flags=re.M)
            # The only round of a brainstorm has no heading.
            by_round = dict(zip(parts[1::2], parts[2::2])) or {"1": parts[0]}
            if text := by_round.get(str(number), "").strip():
                replies.append((answer["model"], text))
    return replies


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
        # A heading without text below it belongs to the ideas that follow.
        details = re.sub(r"\n#{1,6} .*\s*\Z", "", text[title.end() : end]).strip()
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


class _Plan(BaseModel):
    directions: list[str]


async def plan_directions(
    model: str,
    question: str,
    trace: TraceCollector | None = None,
    progress: ProgressCallback = None,
) -> list[str]:
    """Let the chairman split up the question. Without directions a brainstorm works too."""
    prompt = f"""Several members are about to brainstorm on this question:

{question}

Split it into {DIRECTIONS} directions in which ideas can be found, so that the members can look in different places. Together the directions should cover the whole question and overlap as little as possible. Make at least one a direction that most people would miss. Do not give any ideas yet.

Reply with only this JSON. Give each direction a short name, in the language of the question, that says what belongs there:

{{"directions": ["Short name", "Another short name"]}}"""
    text = await _ask_chairman(model, prompt, "directions", trace, progress)
    try:
        plan = _Plan.model_validate(extract_json_object(text))
    except ValidationError:
        return []
    names = dict.fromkeys(_brief(_clean(name)) for name in plan.directions)
    return [name for name in names if name][:DIRECTIONS]


def themes_of(board: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    """The ideas in each theme so far. The directions are themes from the start."""
    themes: dict[str, list[dict[str, Any]]] = {name: [] for name in board["directions"]}
    for idea in board.get("ideas", []):
        themes.setdefault(idea["theme"], []).append(idea)
    return themes


def _outline(themes: dict[str, list[str]]) -> str:
    """The themes, with one line for each idea in them."""
    return "\n\n".join(
        "\n".join([f"{name}:", *(lines or ["(no ideas yet)"])])
        for name, lines in themes.items()
    )


def _label(idea: dict[str, Any]) -> str:
    """All that a prompt shows of an earlier idea. A whole reply has no title of its own."""
    return _brief(idea["details" if idea["title"] == UNSEPARATED else "title"])


def share_out(
    themes: dict[str, list[dict[str, Any]]], models: list[str]
) -> dict[str, list[str]]:
    """Give each member its own themes, in later rounds only from the thinner half.

    It gets the ones in which it has few ideas itself. If there are more members than
    themes, some members share one.
    """
    names = [name for name in themes if name not in (OTHER, UNGROUPED)]
    if any(themes[name] for name in names):
        names.sort(key=lambda name: len(themes[name]))
        names = names[: (len(names) + 1) // 2]
    shares: dict[str, list[str]] = {model: [] for model in models}
    for model in islice(cycle(shares), max(len(names), len(shares)) if names else 0):
        taken = Counter(chain.from_iterable(shares.values()))
        own = {name: sum(model in i["models"] for i in themes[name]) for name in names}
        shares[model].append(min(names, key=lambda name: (taken[name], own[name])))
    return shares


async def collect_ideas(
    models: list[str],
    question: str,
    answers: list[dict[str, Any]],
    themes: dict[str, list[dict[str, Any]]],
    number: int,
    rounds: int,
    system_prompt: str | None,
    trace: TraceCollector | None = None,
    progress: ProgressCallback = None,
) -> list[dict[str, Any]]:
    """Run one round. Each member's new ideas are added to its earlier answer."""
    if number == 1:
        task = "Give at least 8 ideas that take different approaches, not variations of one approach. Include a few bold or unusual ones, even if you doubt them."
    else:
        task = "Add at least 5 ideas that are not listed above. Combine or extend listed ideas into something new, or drop an assumption that most of them share. Give fewer ideas rather than repeat or reword a listed one."
    listed = _outline(
        {
            name: [f"- {_label(idea)}" for idea in ideas]
            for name, ideas in themes.items()
        }
    )
    if listed:
        task = f"The themes, with the titles of all ideas so far:\n\n{listed}\n\n{task}"

    requests = []
    for model, own in share_out(themes, models).items():
        focus = ""
        if own:
            focus = f"\n\nThe members look in different places. Take most of your ideas from these themes: {'; '.join(own)}. Add one or two that fit none of the themes above."
        prompt = f"""You are one of several members of a brainstorm. This is round {number} of {rounds}.

Question: {question}

{task}{focus}

The others answer at the same time, so prefer ideas that they are unlikely to have. Quantity and variety matter now. Judging comes later, so do not rank, compare or recommend ideas, and do not settle on one answer. Write each new idea in exactly this form, numbered from 1 in one list without other headings, and write nothing else:

{IDEA_FORM}"""
        messages = [{"role": "user", "content": prompt}]
        if system_prompt:
            messages.insert(0, {"role": "system", "content": system_prompt})
        requests.append((model, messages))

    texts = {
        answer["model"]: answer["response"]
        for answer in answers
        if not answer["failed"]
    }
    heading = f"### Round {number}\n\n" if rounds > 1 else ""
    for model, text in await _ask(requests, "brainstorm", trace, progress):
        # Only the headings from here may separate the rounds (see round_replies).
        if text := re.sub(r"^### Round \d+$", "", text, flags=re.M).strip():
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
    themes: dict[str, list[dict[str, Any]]],
    replies: list[tuple[str, str]],
    trace: TraceCollector | None = None,
    progress: ProgressCallback = None,
) -> list[dict[str, Any]]:
    """Let the chairman sort one round's ideas into the themes. It only names numbers."""
    themes = dict(themes)
    # Ideas of an earlier round whose grooming failed get another chance.
    new = [
        {key: idea[key] for key in ("title", "details", "models")}
        for idea in themes.pop(UNGROUPED, [])
    ]
    for member, reply in replies:
        found = read_ideas(reply) or await _extract(model, question, reply, trace)
        new += [{**idea, "models": [member]} for idea in found]
    if not new:
        return arrange_ideas(themes, [], "")
    numbers = count(1)
    listed = _outline(
        {
            name: [f"{next(numbers)}. {_label(idea)}" for idea in ideas]
            for name, ideas in themes.items()
        }
    )
    added = "\n".join(
        f"{next(numbers)}. " + _brief(f"{idea['title']}: {idea['details']}")
        for idea in new
    )
    prompt = f"""Several members brainstorm on this question:

{question}

The themes, with the titles of the ideas from earlier rounds:

{listed or "(none yet)"}

New ideas:

{added}

Sort the new ideas. Refer to ideas only by number, and do not judge them.
- themes: put every new idea into exactly one theme. Use a theme from above, with exactly the same name, wherever one fits. Group the others by similar approach into new themes, and give each a short name in the language of the question. Use as few new themes as fit, and at most {THEME_LIMIT} themes in all.
- duplicates: list numbers together only when they are the same idea in different words. A new idea can also repeat an earlier one; then put the earlier one first, and otherwise the clearest version. Ideas that share a theme or a goal but take a different approach are not duplicates.

Reply with only this JSON:

{{"themes": [{{"name": "Short name", "ideas": [21, 22, 25]}}], "duplicates": [[22, 25], [3, 21]]}}"""
    text = await _ask_chairman(model, prompt, "grooming", trace, progress)
    return arrange_ideas(themes, new, text)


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


def ran_dry(
    board: dict[str, Any],
    ideas: list[dict[str, Any]],
    replies: list[tuple[str, str]],
    members: int,
) -> bool:
    """Whether everybody replied, and still left less than one new idea for each member."""
    # Ideas that had to wait for this grooming count as new.
    earlier = [idea for idea in board.get("ideas", []) if idea["theme"] != UNGROUPED]
    return len(replies) == members and len(ideas) - len(earlier) < members


class _Theme(BaseModel):
    name: str
    ideas: list[int]


class _Grooming(BaseModel):
    themes: list[_Theme]
    duplicates: list[list[int]] = []


def arrange_ideas(
    themes: dict[str, list[dict[str, Any]]], new: list[dict[str, Any]], text: str
) -> list[dict[str, Any]]:
    """Merge new ideas and sort them into the themes by the numbers in the chairman's reply.

    None gets lost, and the ideas of earlier rounds keep their titles and themes.
    """
    places = {name: [{**idea} for idea in ideas] for name, ideas in themes.items()}
    earlier = [idea for ideas in places.values() for idea in ideas]
    numbered = dict(enumerate([*earlier, *({**idea} for idea in new)], start=1))

    def put(name: str, numbers: Iterable[int]) -> None:
        for idea in [numbered[number] for number in numbers if number in numbered]:
            if "theme" not in idea:
                idea["theme"] = name
                places.setdefault(name, []).append(idea)

    try:
        plan = _Grooming.model_validate(extract_json_object(text))
    except ValidationError:
        put(UNGROUPED, numbered)
    else:
        for numbers in plan.duplicates:
            known = [
                number
                for number in numbers
                # Whole replies are not the same idea, although their titles are equal.
                if number in numbered and numbered[number]["title"] != UNSEPARATED
            ]
            # Only new ideas are merged away, so an earlier one comes first.
            known.sort(key=lambda number: "theme" not in numbered[number])
            for number in known[1:]:
                kept, other = numbered[known[0]], numbered[number]
                if other is kept or "theme" in other:
                    continue
                _merge(kept, other)
                for n, idea in numbered.items():
                    if idea is other:
                        numbered[n] = kept
        for theme in plan.themes:
            name = _clean(theme.name)
            same = (known for known in places if known.casefold() == name.casefold())
            name = next(same, name)
            room = len(places.keys() - {OTHER}) < THEME_LIMIT
            if name in places or (name and room):
                put(name, theme.ideas)
        put(OTHER, numbered)  # Those it left out.
        places[OTHER] = places.pop(OTHER, [])  # The last theme.
    arranged = [idea for ideas in places.values() for idea in ideas]
    return [{**idea, "id": n} for n, idea in enumerate(arranged, start=1)]


def _merge(kept: dict[str, Any], other: dict[str, Any]) -> None:
    """Note on an idea who else had it, and under which titles."""
    details, _, titles = kept["details"].partition(ALSO)
    more = other["details"].partition(ALSO)[2]
    names = dict.fromkeys([*titles.split("; "), other["title"], *more.split("; ")])
    also = "; ".join(name for name in names if name not in ("", kept["title"]))
    lines = [details.strip(), also and ALSO + also]
    kept["details"] = "\n\n".join(filter(None, lines))
    kept["models"] = [*dict.fromkeys(kept["models"] + other["models"])]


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
