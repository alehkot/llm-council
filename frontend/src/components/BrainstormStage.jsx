import { formatModelName } from "../lib/utils";
import Markdown from "./Markdown";
import StageProgress from "./StageProgress";
import { Badge } from "./ui/badge";
import {
	Card,
	CardContent,
	CardDescription,
	CardHeader,
	CardTitle,
} from "./ui/card";

function runningText(stage, board) {
	if (stage === "directions") {
		return "Directions: the chairman is splitting up the question…";
	}
	if (stage === "brainstorm") {
		return `Brainstorm round ${board.rounds_groomed + 1} of ${board.rounds}: collecting ideas…`;
	}
	if (stage === "grooming") {
		return "Grooming: merging duplicates and finding themes…";
	}
	return "Shortlist: the chairman is choosing…";
}

/** Everything between the members' own ideas and the final write-up. */
export default function BrainstormStage({ board, runningStage, progress }) {
	const ideas = board.ideas || [];
	const titles = new Map(ideas.map((idea) => [idea.id, idea.title]));
	const themes = new Map();
	for (const idea of ideas) {
		themes.set(idea.theme, [...(themes.get(idea.theme) || []), idea]);
	}

	return (
		<>
			{ideas.length > 0 && (
				<Card className="my-6 border-border/60 bg-background/70">
					<CardHeader className="pb-3">
						<CardTitle className="text-base">Groomed Ideas</CardTitle>
						{ideas.length > 1 && (
							<CardDescription>
								{ideas.length} ideas, in no order of merit.
								{board.skip_shortlist &&
									" The shortlist is off, so every idea is an option."}
								{board.stopped_early &&
									` Stopped after round ${board.rounds_done} of ${board.rounds}, because it added almost nothing new.`}
							</CardDescription>
						)}
					</CardHeader>
					<CardContent className="space-y-6">
						{[...themes].map(([theme, themeIdeas]) => (
							<section key={theme}>
								<h4 className="mb-3 text-xs font-bold uppercase tracking-widest text-muted-foreground break-words">
									{theme}
								</h4>
								<ul className="space-y-3">
									{themeIdeas.map((idea) => (
										<li
											key={idea.id}
											className="rounded-lg border border-border/60 bg-card p-4"
										>
											<p className="text-sm font-semibold break-words">
												{idea.id}. {idea.title}
											</p>
											<Markdown className="mt-1 text-sm">
												{idea.details}
											</Markdown>
											<p className="mt-2 text-xs text-muted-foreground">
												Suggested by{" "}
												{idea.models.map(formatModelName).join(", ")}
											</p>
										</li>
									))}
								</ul>
							</section>
						))}
					</CardContent>
				</Card>
			)}

			{board.shortlist && (
				<Card className="my-6 border-border/60 bg-background/70">
					<CardHeader className="pb-3">
						<CardTitle className="text-base">Shortlist</CardTitle>
						<CardDescription>
							{board.shortlist.length > 0
								? "The chairman’s choice, best first, made without knowing whose ideas they are."
								: "There is no shortlist, so the write-up chooses the ideas."}
						</CardDescription>
					</CardHeader>
					<CardContent className="space-y-3">
						{board.shortlist.length > 0 && (
							<ol className="space-y-2">
								{board.shortlist.map((id, index) => (
									<li
										key={id}
										className="flex items-center gap-3 rounded-lg border border-border/60 bg-card p-3"
									>
										<Badge variant="secondary" aria-hidden="true">
											#{index + 1}
										</Badge>
										<div className="min-w-0 text-sm">
											<p className="break-words">{titles.get(id)}</p>
											<p className="text-xs text-muted-foreground">Idea {id}</p>
										</div>
									</li>
								))}
							</ol>
						)}
						{board.reasons && (
							<details className="rounded-lg border border-border/60 bg-card p-3">
								<summary className="cursor-pointer text-sm">
									The chairman’s reasons
								</summary>
								<Markdown className="mt-3 text-sm">{board.reasons}</Markdown>
							</details>
						)}
					</CardContent>
				</Card>
			)}

			{runningStage && (
				<Card className="stage-loading border-dashed bg-muted/50">
					<CardContent className="stage-loading-content flex flex-col gap-2 p-4 text-sm text-muted-foreground">
						<div className="flex items-center gap-3">
							<span className="spinner" aria-hidden="true" />
							<span className="stage-loading-text">
								{runningText(runningStage, board)}
							</span>
						</div>
						{ideas.length === 0 && board.directions?.length > 0 && (
							<p className="break-words">
								Directions: {board.directions.join("; ")}
							</p>
						)}
						<StageProgress progress={progress} />
					</CardContent>
				</Card>
			)}
		</>
	);
}
