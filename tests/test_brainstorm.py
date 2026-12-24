"""Brainstorm mode: real storage and workflow, fake counted providers."""

import json
from typing import Any
from unittest.mock import AsyncMock, patch

from test_basic_runs import FakeCouncil

from backend import basic_runs, brainstorm, openrouter
from backend.brainstorm import (
    add_left_out_ideas,
    collect_ideas,
    groom_ideas,
    parse_choice,
    parse_ideas,
)

MEMBERS = {"Response A": "test/a", "Response B": "test/b"}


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
            "### Round 1\n\n1. Share an oven\n\n### Round 2\n\n1. Share an oven",
        )
        board = state.stages["brainstorm"]
        self.assertEqual(
            board["ideas"][1],
            {
                "id": 2,
                "title": "Sell dough",
                "details": "Customers bake it.",
                "models": ["test/a", "test/b"],
            },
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
        self.assertIn("separate option", prompts[-1])
        evidence = json.loads(self.requests[-1][-1]["content"])["evidence"]
        self.assertEqual([idea["id"] for idea in evidence["shortlist"]], [2, 1])
        self.assertEqual(evidence["reasons"], "Dough needs no oven.")
        self.assertEqual(evidence["other_ideas"], [])
        report = basic_runs.export(self.run)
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
        self.assertEqual(
            stages[-4:], ["brainstorm", "brainstorm", "grooming", "stage3"]
        )
        self.assertIn("Do not leave out", json.dumps(self.requests[-1]))
        self.assertNotIn("shortlist", state.stages["brainstorm"])
        # The chairman forgot both ideas, so they follow its text as it groomed them.
        self.assertEqual(
            state.stages["stage3"]["current"]["response"],
            "Final answer\n\n## Not covered above\n\n"
            "### 1. Share an oven\n\nRent idle hours.\n\n"
            "### 2. Sell dough\n\nCustomers bake it.",
        )
        self.assertIn("so every idea is an option", basic_runs.export(self.run))

    async def test_unreadable_replies_still_reach_a_write_up(self) -> None:
        self.use_every_stage()  # Agent backend. No optional stage joins a brainstorm.
        self.replace(self, "reply", lambda stage, model: f"{stage} by {model}")
        await self.start()
        await self.answer()
        state = basic_runs.snapshot(self.run)
        self.assertEqual(state.lifecycle.value, "complete", state)
        board = state.stages["brainstorm"]
        [idea] = board["ideas"]
        self.assertEqual(idea["title"], "All ideas (grooming failed)")
        self.assertNotIn("grooming by", idea["details"])
        for member in ("test/a", "test/b"):
            self.assertIn(f"brainstorm by {member}", idea["details"])
        self.assertEqual(board["shortlist"], [])
        evidence = json.loads(self.requests[-1][-1]["content"])["evidence"]
        del idea["models"]
        self.assertEqual(evidence["other_ideas"], [idea])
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
            "stage3 by test/chair\n\n## All ideas (grooming failed)\n\n"
            "Response A:\nbrainstorm by test/a\n\nResponse B:\nbrainstorm by test/b",
        )

    async def test_failed_replies_do_not_lose_ideas(self) -> None:
        replies = {"test/a": None, "test/b": {"content": "1. Sell dough"}}

        async def reply(model: str, *args: Any, **kwargs: Any) -> Any:
            return replies[model]

        async def collect(answers: list[Any], number: int) -> list[Any]:
            return await collect_ideas(
                ["test/a", "test/b"], "Which oven?", answers, number, 3, None
            )

        with patch.object(brainstorm, "query_model", reply):
            answers = await collect([], 1)
            self.assertEqual([entry["failed"] for entry in answers], [True, False])
            replies["test/a"] = {"content": "1. Share an oven"}
            replies["test/b"] = None
            answers = await collect(answers, 2)
            replies["test/a"] = None
            answers = await collect(answers, 3)
            # Without a list from the chairman, the members' own text is kept whole.
            ungroomed = []
            for text in (None, "I can't help with that.", "1. I can't help."):
                replies["test/a"] = text and {"content": text}
                ungroomed.append(await groom_ideas("test/a", "Which oven?", answers))
        self.assertEqual(
            answers,
            [
                {
                    "model": "test/a",
                    "response": "### Round 2\n\n1. Share an oven",
                    "failed": False,
                },
                {
                    "model": "test/b",
                    "response": "### Round 1\n\n1. Sell dough",
                    "failed": False,
                },
            ],
        )
        whole = {
            "id": 1,
            "title": "All ideas (grooming failed)",
            "details": "Response A:\n### Round 2\n\n1. Share an oven\n\n"
            "Response B:\n### Round 1\n\n1. Sell dough",
            "models": [],
        }
        self.assertEqual(ungroomed, [[whole]] * 3)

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

    def test_groomed_lists_are_read_in_the_forms_models_write(self) -> None:
        for text in (
            "Here is the list.\n\n### 1. **Share**\n1. Rent it.\nFrom: Response B\n"
            "### 2. Sell\nBake.\n**From:** Response A, Response B",
            "## Idea 1: Share\n1. Rent it.\n_From: Response B_\n"
            "## Idea 2: Sell\nBake.\n- From: Response A and Response B",
            "### 1. Share\n1. Rent it.\nFrom: Response B\n"
            "### 2. Sell\nBake.\nFrom: Responses A and B",
        ):
            ideas = parse_ideas(text, MEMBERS)
            self.assertEqual([idea["title"] for idea in ideas], ["Share", "Sell"])
            self.assertEqual(ideas[0]["details"], "1. Rent it.")
            self.assertEqual(ideas[1]["details"], "Bake.")
            self.assertEqual(ideas[0]["models"], ["test/b"])
            self.assertEqual(ideas[1]["models"], ["test/a", "test/b"])
        for text in (
            "**1. Share**\nRent it.\n\n2) Sell\nBake.",
            "1. **Share**: Rent it.\n2. **Sell:** Bake.",
            "**1. Share** - Rent it.\n**2. Sell.** Bake.",
        ):
            ideas = parse_ideas(text, MEMBERS)
            self.assertEqual(
                [(idea["title"], idea["details"]) for idea in ideas],
                [("Share", "Rent it."), ("Sell", "Bake.")],
            )
        [idea] = parse_ideas("### 1. **Door**-to-door **bread**\nRing.", MEMBERS)
        self.assertEqual(idea["title"], "Door-to-door bread")

    def test_an_unclear_list_is_not_split(self) -> None:
        for text in (
            "### Share\n1. Find a bakery.\n2. Sign.\n\n### Sell\nBake.",
            "**Share**\n1. Find a bakery.\n2. Sign.\n\n**Sell**\n1. Bake.",
            "- Share\n- Sell",
        ):
            self.assertEqual(parse_ideas(text, MEMBERS), [])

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
            ("I like all of them.", [], "I like all of them."),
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
                f"{partial}\n\n## Not covered above\n\n### 2. Sell dough",
            )
