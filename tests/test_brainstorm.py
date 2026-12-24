"""Brainstorm mode: real storage and workflow, fake counted providers."""

import json
from typing import Any
from unittest.mock import AsyncMock, patch

from test_basic_runs import FakeCouncil

from backend import basic_runs, brainstorm, openrouter
from backend.brainstorm import (
    UNSEPARATED,
    add_left_out_ideas,
    arrange_ideas,
    collect_ideas,
    groom_ideas,
    parse_choice,
    read_ideas,
    shortlist_ideas,
    write_up_ideas,
    write_up_parts,
)

LEFT_OUT = "_Not covered by the write-up, so shown as collected:_"


def grooming(themes: dict[str, list[int]], *duplicates: list[int]) -> str:
    """The chairman's reply to a list of ideas."""
    named = [{"name": name, "ideas": ideas} for name, ideas in themes.items()]
    return json.dumps({"themes": named, "duplicates": duplicates})


class BrainstormTests(FakeCouncil):
    def setUp(self) -> None:
        super().setUp()
        self.request = self.ask("Which oven?", brainstorm_rounds=2)

    async def test_ideas_are_collected_groomed_and_shortlisted(self) -> None:
        await self.start()

        async def lose_the_write_up(*args: Any, **kwargs: Any) -> Any:
            if args[4] == "stage3":
                raise RuntimeError("synthetic lost reply")
            return await self.provider(*args, **kwargs)

        with patch.object(openrouter, "_query_model_once", lose_the_write_up):
            await self.answer()  # The answer style is the only question.
        # Every step replays from its saved replies before the write-up is sent again.
        basic_runs.retry(self.run, basic_runs.snapshot(self.run).retry.revision)
        await self.settle()
        state = basic_runs.snapshot(self.run)
        self.assertEqual(state.lifecycle.value, "complete", state)
        self.assertEqual(
            sorted(self.calls),
            [
                ("brainstorm", "test/a"),
                ("brainstorm", "test/a"),
                ("brainstorm", "test/b"),
                ("brainstorm", "test/b"),
                ("grooming", "test/chair"),
                ("shortlist", "test/chair"),
                ("stage3", "test/chair"),
            ],
        )
        self.assertEqual(set(state.stages), {"stage1", "brainstorm", "stage3"})
        self.assertEqual(state.stages["stage3"]["current"]["mode"], "brainstorm")
        self.assertEqual(
            state.stages["stage1"][0]["response"],
            "### Round 1\n\n### 1. Share an oven\nRent idle hours.\n\n"
            "### 2. Sell dough\nCustomers bake it.\n\n"
            "### Round 2\n\n### 1. Share an oven\nRent idle hours.\n\n"
            "### 2. Sell dough\nCustomers bake it.",
        )
        board = state.stages["brainstorm"]
        members = ["test/a", "test/b"]
        self.assertEqual(
            board["ideas"],
            [
                {
                    "id": 1,
                    "theme": "Capacity",
                    "title": "Share an oven",
                    "details": "Rent idle hours.",
                    "models": members,
                },
                {
                    "id": 2,
                    "theme": "Sales",
                    "title": "Sell dough",
                    "details": "Customers bake it.",
                    "models": members,
                },
            ],
        )
        self.assertEqual(board["shortlist"], [2, 1])
        self.assertEqual(board["reasons"], "Dough needs no oven.")
        prompts = [json.dumps(messages) for messages in self.requests]
        for prompt in prompts:
            self.assertNotIn("test/", prompt)  # Nobody learns whose idea it is.
        self.assertNotIn("Sell dough", prompts[0] + prompts[1])
        for prompt in prompts[2:]:
            self.assertIn("Share an oven", prompt)
            self.assertIn("Sell dough", prompt)
        # Later rounds get titles. Only the chairman needs to know how an idea works.
        self.assertNotIn("Rent idle hours", prompts[2] + prompts[3])
        self.assertIn("8. Sell dough: Customers bake it.", prompts[4])
        self.assertIn("separate option", prompts[-1])
        evidence = json.loads(self.requests[-1][-1]["content"])["evidence"]
        self.assertEqual([idea["id"] for idea in evidence["shortlist"]], [2, 1])
        self.assertEqual(evidence["reasons"], "Dough needs no oven.")
        self.assertEqual(evidence["other_ideas"], [])
        report = basic_runs.export(self.run)
        self.assertIn(
            "### Capacity\n\n#### 1. Share an oven\n\nRent idle hours.", report
        )
        self.assertIn("1. Sell dough (idea 2)\n2. Share an oven (idea 1)", report)
        self.assertNotIn("Stage 2", report)

    async def test_a_skipped_shortlist_returns_every_idea(self) -> None:
        self.use_every_stage()  # Agent backend.
        self.request = self.ask("Which oven?", brainstorm_rounds=1, skip_shortlist=True)
        await self.start()
        await self.answer()
        state = basic_runs.snapshot(self.run)
        self.assertEqual(state.lifecycle.value, "complete", state)
        stages = [stage for stage, _ in self.calls]
        self.assertEqual(stages[-3:], ["grooming", "stage3", "stage3"])
        # One call for each theme, which only gets the ideas of that theme.
        for request, own, other in (
            (self.requests[-2], "Share an oven", "Sell dough"),
            (self.requests[-1], "Sell dough", "Share an oven"),
        ):
            self.assertIn("Do not leave out", json.dumps(request))
            self.assertIn(own, json.dumps(request))
            self.assertNotIn(other, json.dumps(request))
            self.assertNotIn("test/", json.dumps(request))
        steps = state.provenance["progress"]["stage3"]
        self.assertEqual(steps, {"total": 2, "completed": 2, "failed": 0})
        board = state.stages["brainstorm"]
        self.assertNotIn("shortlist", board)
        self.assertEqual([idea["id"] for idea in board["ideas"]], [1, 2])
        self.assertEqual(state.stages["stage3"]["current"]["model"], "test/chair")
        # The chairman forgot both ideas, so they follow its text as they were collected.
        self.assertEqual(
            state.stages["stage3"]["current"]["response"],
            f"## Capacity\n\nFinal answer\n\n{LEFT_OUT}\n\n"
            "### 1. Share an oven\n\nRent idle hours.\n\n"
            f"## Sales\n\nFinal answer\n\n{LEFT_OUT}\n\n"
            "### 2. Sell dough\n\nCustomers bake it.",
        )
        self.assertIn("so every idea is an option", basic_runs.export(self.run))

    async def test_a_lost_part_waits_for_its_user(self) -> None:
        self.request = self.ask("Which oven?", brainstorm_rounds=1, skip_shortlist=True)
        await self.start()
        parts = []

        async def lose_the_second_part(*args: Any, **kwargs: Any) -> Any:
            if args[4] == "stage3":
                parts.append(args)
                if len(parts) == 2:
                    raise RuntimeError("synthetic lost reply")
            return await self.provider(*args, **kwargs)

        with patch.object(openrouter, "_query_model_once", lose_the_second_part):
            await self.answer()
        state = basic_runs.snapshot(self.run)
        # Only the web app goes on without a failed part.
        self.assertEqual(state.lifecycle.value, "needs_retry", state)
        basic_runs.retry(self.run, state.retry.revision)
        await self.settle()
        state = basic_runs.snapshot(self.run)
        self.assertEqual(state.lifecycle.value, "complete", state)
        self.assertEqual(self.calls.count(("stage3", "test/chair")), 2)

    async def test_unreadable_replies_still_reach_a_write_up(self) -> None:
        self.use_every_stage()  # Agent backend. No optional stage joins a brainstorm.
        self.replace(self, "reply", lambda stage, model: f"{stage} by {model}")
        await self.start()
        await self.answer()
        state = basic_runs.snapshot(self.run)
        self.assertEqual(state.lifecycle.value, "complete", state)
        board = state.stages["brainstorm"]
        self.assertEqual(
            [(idea["title"], idea["details"]) for idea in board["ideas"]],
            [
                ("Ideas that could not be separated", f"brainstorm by {member}")
                for member in ("test/a", "test/a", "test/b", "test/b")
            ],
        )
        themes = {idea["theme"] for idea in board["ideas"]}
        self.assertEqual(themes, {"Not grouped (grooming failed)"})
        self.assertEqual(
            (board["shortlist"], board["reasons"]), ([], "shortlist by test/chair")
        )
        # Without a shortlist the write-up has to choose, so it gets all of them in short.
        evidence = json.loads(self.requests[-1][-1]["content"])["evidence"]
        self.assertEqual(
            evidence["other_ideas"],
            [
                f"Idea {n} (Not grouped (grooming failed)): {UNSEPARATED}: "
                f"brainstorm by {member}"
                for n, member in enumerate(("test/a", "test/a", "test/b", "test/b"), 1)
            ],
        )
        self.assertEqual(set(state.stages), {"stage1", "brainstorm", "stage3"})
        stage3 = state.stages["stage3"]["current"]
        self.assertEqual(stage3["response"], "stage3 by test/chair")
        report = basic_runs.export(self.run)
        for absent in ("Stage 2", "Negative Mode", "Deliberation"):
            self.assertNotIn(absent, report)

    async def test_without_a_groomed_list_every_member_list_is_returned(self) -> None:
        self.replace(self, "reply", lambda stage, model: f"{stage} by {model}")
        self.request = self.ask("Which oven?", brainstorm_rounds=1, skip_shortlist=True)
        await self.start()
        await self.answer()
        stages = basic_runs.snapshot(self.run).stages
        self.assertEqual(
            stages["stage3"]["current"]["response"],
            f"## Not grouped (grooming failed)\n\nstage3 by test/chair\n\n{LEFT_OUT}\n\n"
            "### 1. Ideas that could not be separated\n\nbrainstorm by test/a\n\n"
            "### 2. Ideas that could not be separated\n\nbrainstorm by test/b",
        )

    async def test_failed_replies_do_not_lose_ideas(self) -> None:
        dough = "### 1. Sell dough\nBake at home."
        replies = {"test/a": None, "test/b": {"content": dough}}

        async def reply(model: str, *args: Any, **kwargs: Any) -> Any:
            return replies[model]

        async def collect(answers: list[Any], number: int) -> list[Any]:
            return await collect_ideas(
                ["test/a", "test/b"], "Which oven?", answers, number, 3, None
            )

        with patch.object(brainstorm, "query_model", reply):
            answers = await collect([], 1)
            self.assertEqual([entry["failed"] for entry in answers], [True, False])
            replies["test/a"] = {"content": "### 1. Share an oven\nRent it."}
            replies["test/b"] = None
            answers = await collect(answers, 2)
            replies["test/a"] = None
            answers = await collect(answers, 3)
            ungroomed = await groom_ideas("test/a", "Which oven?", answers)
        self.assertEqual(
            [entry["response"] for entry in answers],
            [
                "### Round 2\n\n### 1. Share an oven\nRent it.",
                f"### Round 1\n\n{dough}",
            ],
        )
        self.assertEqual(
            [(idea["title"], idea["details"], idea["models"]) for idea in ungroomed],
            [
                ("Share an oven", "Rent it.", ["test/a"]),
                ("Sell dough", "Bake at home.", ["test/b"]),
            ],
        )

    async def test_a_reply_in_another_form_is_copied_into_it(self) -> None:
        long = "Rent it. " * 100
        replies = {
            "test/a": "- Share an oven\n- Sell dough",
            "test/b": "I can't help with that.",
            "test/c": f"### 1. Share an oven\n{long}",
        }
        answers = [
            {"model": model, "response": text, "failed": False}
            for model, text in replies.items()
        ]
        chairman = AsyncMock(
            side_effect=[
                {"content": "### 1. Share an oven\n### 2. Sell dough"},
                {"content": "NO IDEAS"},
                {"content": grooming({"Sales": [2], "Capacity": [3]}, [3, 1])},
            ]
        )
        with patch.object(brainstorm, "query_model", chairman):
            ideas = await groom_ideas("test/chair", "Which oven?", answers)
        self.assertEqual(
            [(idea["title"], idea["models"]) for idea in ideas],
            [("Sell dough", ["test/a"]), ("Share an oven", ["test/c", "test/a"])],
        )
        self.assertEqual(ideas[1]["details"], long.strip())
        for call in chairman.call_args_list:  # An agent needs more than the usual time.
            limit = brainstorm.SYNTHESIS_AGENT_TIMEOUT_SECONDS
            self.assertEqual(call.kwargs["timeout"], limit)
        prompts = [call.args[1][0]["content"] for call in chairman.call_args_list]
        self.assertIn(replies["test/a"], prompts[0])
        self.assertNotIn(replies["test/a"], prompts[1])
        self.assertIn("1. Share an oven:\n2. Sell dough:\n3. Share an", prompts[2])
        self.assertNotIn(long.strip(), prompts[2])  # Shortened where all are listed.

    async def test_replies_without_ideas_end_the_run(self) -> None:
        replies = {"brainstorm": "I can't help with that.", "grooming": "NO IDEAS"}
        self.replace(self, "reply", lambda stage, model: replies[stage])
        await self.start()
        await self.answer()
        state = basic_runs.snapshot(self.run)
        self.assertEqual(state.lifecycle.value, "failed", state)
        self.assertIn("hold no ideas", state.error)

    async def test_a_later_round_gets_only_the_start_of_an_off_form_reply(self) -> None:
        reply = "- Share an oven\n" + "- Sell dough\n" * 100
        answers = [{"model": "test/a", "response": reply, "failed": False}]
        ask = AsyncMock(return_value={"content": "### 1. Bake at night"})
        with patch.object(brainstorm, "query_model", ask):
            await collect_ideas(["test/a"], "Which oven?", answers, 2, 2, "Be brief.")
        system, prompt = ask.call_args.args[1]
        self.assertEqual(system, {"role": "system", "content": "Be brief."})
        start = " ".join(reply.split())[:500]
        self.assertIn(f"\n- {start}…\n", prompt["content"])

    async def test_only_chosen_ideas_are_sent_in_full(self) -> None:
        long = "How. " * 200
        ideas = [
            {"id": n, "theme": "Sales", "title": f"Plan {n}", "details": long}
            for n in (1, 2)
        ]
        short = [f"Idea {n} (Sales): Plan {n}: {long}"[:500] + "…" for n in (1, 2)]
        for found, choice, chosen, others in (
            (ideas, "SHORTLIST:\n1. Idea 2", [2], ["Idea 1: Plan 1"]),
            (ideas, "I like both.", [], short),
            (ideas[:1], "Nobody asks for a choice.", [1], []),
        ):
            ask = AsyncMock(return_value={"content": choice})
            synthesis = AsyncMock(return_value={"response": "Options"})
            with (
                patch.object(brainstorm, "query_model", ask),
                patch.object(brainstorm, "run_synthesis", synthesis),
            ):
                board = {"skip_shortlist": False, "ideas": found}
                board |= await shortlist_ideas("test/chair", "Q", found)
                await write_up_ideas("Q", board, None, None, {}, AsyncMock())
            prompts = [call.args[1][0]["content"] for call in ask.call_args_list]
            self.assertEqual(len(prompts), len(found) - 1)
            for prompt in prompts:
                self.assertIn("\n".join(short), prompt)
            evidence = synthesis.call_args.args[0]["evidence"]
            self.assertEqual(
                evidence["shortlist"],
                [{"id": n, "title": f"Plan {n}", "details": long} for n in chosen],
            )
            self.assertEqual(evidence["other_ideas"], others)

    async def test_a_failed_part_does_not_lose_the_others(self) -> None:
        themes = ["Sales"] * 9 + ["Capacity"]
        ideas = [
            {"id": n, "theme": theme, "title": f"Plan {n}", "details": f"How {n}."}
            for n, theme in enumerate(themes, start=1)
        ]
        failing = {9}
        sizes, saved, steps = [], [], []

        async def synthesis(artifacts: Any, *args: Any, **kwargs: Any) -> Any:
            part = artifacts["evidence"]["ideas"]
            sizes.append(len(part))
            await args[2]("test/chair", "running", None)
            if part[0]["id"] in failing:
                raise RuntimeError("synthetic")
            return {
                "response": "\n\n".join(
                    f"### {idea['id']}. {idea['title']}\nWritten." for idea in part
                )
            }

        async def save(parts: Any) -> None:
            saved.append(list(parts))

        async def progress(name: str, status: str, detail: Any) -> None:
            steps.append((name, status))

        async def write(written: Any) -> str:
            board = {"skip_shortlist": True, "ideas": ideas}
            result = await write_up_ideas(
                "Q", board, None, None, written, save, progress=progress
            )
            return result["response"]

        with patch.object(brainstorm, "run_synthesis", synthesis):
            text = await write({})
            self.assertEqual(sizes, [8, 1, 1])
            self.assertEqual(saved, [["Sales"], ["Sales", "Capacity"]])
            self.assertEqual(text.count("Written."), 9)
            self.assertIn(
                f"## Sales (part 2)\n\n{LEFT_OUT}\n\n### 9. Plan 9\n\nHow 9.\n\n"
                "## Capacity\n\n### 10. Plan 10\nWritten.",
                text,
            )
            steps.clear()
            failing.clear()
            text = await write({"Sales": "Before.", "Capacity": "Before."})
            self.assertEqual(text.count("Before."), 2)
            self.assertEqual(
                steps,
                [
                    ("Sales", "complete"),
                    ("Sales (part 2)", "running"),
                    ("Capacity", "complete"),
                ],
            )
            failing.update({1, 9, 10})
            with self.assertRaisesRegex(RuntimeError, "synthetic"):
                await write({})

    async def test_a_reply_cut_at_the_token_limit_is_continued(self) -> None:
        question = [{"role": "user", "content": "Which oven?"}]
        for stage in ("brainstorm", "grooming", "shortlist"):
            replies = [
                {"content": "1. Sell ", "finish_reason": "length"},
                {"content": "dough", "finish_reason": "stop"},
            ]
            once = AsyncMock(side_effect=replies)
            with patch.object(openrouter, "_query_model_once", once):
                reply = await openrouter.query_model(
                    "test/a", question, trace_stage=stage
                )
            self.assertEqual(reply["content"], "1. Sell dough")

    async def test_options_that_would_have_no_effect_are_refused(self) -> None:
        self.use(NEGATIVE_MODE_ENABLED=True)
        request = self.ask("Q", brainstorm_rounds=2, negative_prompt="Costs")
        with self.assertRaisesRegex(ValueError, "does not use negative mode"):
            basic_runs.create(self.run, request)
        with self.assertRaisesRegex(ValueError, "Only a brainstorm"):
            basic_runs.create(self.run, self.ask("Q", skip_shortlist=True))

    def test_ideas_are_read_from_the_form_only(self) -> None:
        for text in (
            "Here is the list.\n\n### 1. **Share**\n1. Rent it.\n### 2. Sell\nBake.",
            "## Idea 1: Share\n\n1. Rent it.\n\n## Idea 2: Sell\n\nBake.",
            "```markdown\n### **1.** Share\n1. Rent it.\n#### 2) Sell:\nBake.\n```",
        ):
            self.assertEqual(
                read_ideas(text),
                [
                    {"title": "Share", "details": "1. Rent it."},
                    {"title": "Sell", "details": "Bake."},
                ],
            )
        [idea] = read_ideas("### 1. **Port** it to C#\n```\nring()\n```")
        self.assertEqual(idea["title"], "Port it to C#")
        self.assertEqual(idea["details"], "```\nring()\n```")
        for text in (
            "",
            "1. Share\n2. Sell",
            "### Share\n1. Find a bakery.\n2. Sign.\n\n### Sell\nBake.",
            "- **Share**: Rent it.",
            # Partly in the form. Reading that part would lose or split an idea.
            "Quick ones:\n- Share\n\n### 1. Sell\nBake.",
            "**Share**\nRent it.\n\n### 1. Sell\nBake.",
            "1. Share\nRent it.\n\n### 2. Sell\nBake.",
            "Here they are. ### 1. Share\nRent it.\n\n### 2. Sell\nBake.",
            "## 1. Capacity\n\n### 1. Share\nRent it.\n\n### 2. Sell\nBake.",
            "### 1. Share\n#### 1. Find a bakery\n#### 2. Sign\n\n### 2. Sell\nBake.",
        ):
            self.assertEqual(read_ideas(text), [], text)

    def test_no_reply_can_lose_an_idea(self) -> None:
        ideas = [{"title": title, "details": "", "models": [title]} for title in "ABCD"]
        ungrouped = {"Not grouped (grooming failed)": "A B C D"}
        for text, expected in (
            (grooming({"X": [4, 4, 99], "Y": [4, 1]}), {"X": "D", "Y": "A", "": "B C"}),
            (grooming({"X": [1, 2, 3, 4]}, [2, 3], [9, 4]), {"X": "A B+C D"}),
            (grooming({"X": [3], "Y": [4]}, [1, 2], [2, 3]), {"X": "A+B+C", "Y": "D"}),
            (grooming({"X": [2], "Y": [4]}, [1, 2], [3, 1]), {"X": "C+A+B", "Y": "D"}),
            (grooming({"X": [1]}, [1, 2, 3, 4], [4, 1]), {"X": "A+B+C+D"}),
            (grooming({"X": [2], "": [1], "**X**": [3]}), {"X": "B C", "": "A D"}),
            (grooming(dict.fromkeys("12345678", []) | {"9": [1]}), {"": "A B C D"}),
            (f"Done:\n```json\n{grooming({'X': [1, 2, 3, 4]})}\n```", {"X": "A B C D"}),
            ('{"themes": [{"name": "X", "ideas": ["one"]}]}', ungrouped),
            ('{"ideas": [1, 2]}', ungrouped),
            ("[1, 2]", ungrouped),
            ("I can't help with that.", ungrouped),
            ("", ungrouped),
        ):
            arranged = arrange_ideas(ideas, text)
            self.assertEqual(
                [idea["id"] for idea in arranged], [*range(1, len(arranged) + 1)]
            )
            found: dict[str, str] = {}
            for idea in arranged:
                theme = "" if idea["theme"] == "Other ideas" else idea["theme"]
                also = idea["details"].removeprefix("Also suggested as: ")
                merged = "+".join([idea["title"], *filter(None, also.split("; "))])
                self.assertEqual("+".join(idea["models"]), merged)
                found[theme] = f"{found.get(theme, '')} {merged}".strip()
            self.assertEqual(found, expected, text)

    def test_whole_replies_are_not_merged(self) -> None:
        ideas = [
            {"title": UNSEPARATED, "details": text, "models": [text]}
            for text in ("- Share", "- Sell")
        ]
        arranged = arrange_ideas(ideas, grooming({"X": [1, 2]}, [1, 2]))
        self.assertEqual([idea["details"] for idea in arranged], ["- Share", "- Sell"])

    def test_every_idea_is_in_one_part_with_its_own_name(self) -> None:
        themes = ["Sales"] * 9 + ["Sales (part 2)"] * 2 + ["Capacity"]
        ideas = [{"id": n, "theme": theme} for n, theme in enumerate(themes, start=1)]
        parts = write_up_parts(ideas)
        self.assertEqual([*parts], ["Sales", "Sales (part 2)", "Capacity"])
        self.assertEqual([idea for part in parts.values() for idea in part], ideas)

    def test_choices_keep_only_known_ideas_once(self) -> None:
        text = (
            "1. Idea 9 tempts me, but no.\n\n**SHORTLIST:**\n"
            "1. **Idea 3**: bold\n2. Idea 3\n3. Idea 99\n4) *Sell* (Idea 1)"
        )
        for text, shortlist, reasons in (
            (text, [3, 1], "1. Idea 9 tempts me, but no."),
            ("My shortlist:\n1. Idea 2: bold", [2], "My shortlist:\n1. Idea 2: bold"),
            (
                "1. Idea 9: no.\n\nSHORTLIST (best first):\n1. Idea 3\n2. Idea 1",
                [3, 1],
                "1. Idea 9: no.",
            ),
            (
                "Why.\n\nSHORTLIST:\n1. Idea 3\n2. Idea 1\n\nThis is my shortlist.",
                [3, 1],
                "Why.",
            ),
            (
                "Why.\n\nSHORTLIST:\n"
                + "\n".join(f"{n}. Idea {n}" for n in range(1, 7)),
                [1, 2, 3, 4, 5],
                "Why.",
            ),
            (
                "SHORTLIST:\n1. Share, a bold idea\n2. Sell (Idea 3)",
                [3],
                "SHORTLIST:\n1. Share, a bold idea\n2. Sell (Idea 3)",
            ),
            ("I like all of them.", [], "I like all of them."),
            ("Why.\n\nSHORTLIST:\n1. Sell", [], "Why.\n\nSHORTLIST:\n1. Sell"),
            ("", [], ""),
        ):
            self.assertEqual(
                parse_choice(text, {1, 2, 3, 4, 5, 6, 9}),
                {"shortlist": shortlist, "reasons": reasons},
            )

    def test_a_write_up_of_every_idea_is_completed(self) -> None:
        ideas = [
            {"id": 1, "title": "Share an oven", "details": "Rent it."},
            {"id": 2, "title": "Sell dough", "details": ""},
        ]
        for whole in (
            "### 1. **Share an Oven**\nRent.\n\n**2. Sell dough**\nBake.",
            "## Share an oven\nRent.\n\n## Sell\N{NO-BREAK SPACE}dough\nBake.",
            "### 1. Share an oven: hourly\nRent.\n\n### 2. Sell-dough\nBake.",
            "### Option 1: Share an oven\nRent.\n\n### Idea 2: Sell dough\nBake.",
            "### 4. Share an oven\nRent.\n\n### 5. Sell dough\nBake.",
        ):
            self.assertEqual(add_left_out_ideas(whole, ideas), whole)
        for mention in (
            "Unlike Sell dough, it is slow.",
            "**Combines well with:** Sell dough",
            "2. Compare it with Sell dough.",
            "#### Why this beats Sell dough",
            "### 3. Sell dough by post",
        ):
            partial = f"### 1. Share an oven\n{mention}"
            self.assertEqual(
                add_left_out_ideas(partial, ideas),
                f"{partial}\n\n{LEFT_OUT}\n\n### 2. Sell dough",
            )
        # Equal titles need their numbers.
        twins = [{"id": n, "title": "Sell dough", "details": ""} for n in (1, 2)]
        for heading, missing in (("### 1. Sell dough", 2), ("### 2. Sell dough", 1)):
            self.assertEqual(
                add_left_out_ideas(heading, twins),
                f"{heading}\n\n{LEFT_OUT}\n\n### {missing}. Sell dough",
            )
