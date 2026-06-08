#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import os
import random
import re
import shlex
import subprocess
import sys
import textwrap
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


CONFIG_FILE = "bookforge.json"


class BookForgeError(RuntimeError):
    pass


@dataclass
class Candidate:
    candidate_id: str
    branch: str
    commit: str
    path: str
    paragraph: str
    kind: str
    parents: list[str]


def run_git(args: list[str], cwd: Path, check: bool = True) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=cwd,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if check and proc.returncode != 0:
        raise BookForgeError(
            f"git {' '.join(args)} failed in {cwd}\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
    return proc.stdout.strip()


def run_cmd(args: list[str], cwd: Path, input_text: str | None = None) -> str:
    proc = subprocess.run(
        args,
        cwd=cwd,
        input=input_text,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if proc.returncode != 0:
        raise BookForgeError(
            f"{' '.join(args)} failed in {cwd}\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
    return proc.stdout.strip()


def repo_root() -> Path:
    try:
        return Path(run_git(["rev-parse", "--show-toplevel"], Path.cwd())).resolve()
    except BookForgeError as exc:
        raise BookForgeError("Run BookForge from inside a Git repository.") from exc


def load_config(root: Path) -> dict[str, Any]:
    path = root / CONFIG_FILE
    if not path.exists():
        raise BookForgeError(f"Missing {CONFIG_FILE}.")
    return json.loads(path.read_text(encoding="utf-8"))


def configured_voices(config: dict[str, Any]) -> list[dict[str, Any]]:
    return list(config.get("voices", []))


def configured_synthesizer_count(config: dict[str, Any]) -> int:
    return int(config.get("synthesizers", 2))


def load_env_files(root: Path) -> None:
    for filename in (".env", ".evn"):
        path = root / filename
        if not path.exists():
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            if stripped.startswith("export "):
                stripped = stripped[7:].strip()
            key, separator, value = stripped.partition("=")
            if not separator:
                continue
            key = key.strip()
            value = value.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = value


def ensure_clean(root: Path, allow_dirty: bool) -> None:
    if allow_dirty:
        return
    status = run_git(["status", "--short"], root)
    if status:
        raise BookForgeError(
            "Working tree is not clean. Commit/stash your changes or pass --allow-dirty.\n"
            + status
        )


def slug(value: str) -> str:
    value = value.lower().strip()
    value = re.sub(r"[^a-z0-9._/-]+", "-", value)
    value = re.sub(r"-+", "-", value)
    return value.strip("-/")


def series_name(config: dict[str, Any]) -> str:
    return slug(str(config.get("series_name", "")).strip())


def namespaced_git_path(base: str, series: str, *parts: str) -> str:
    all_parts = [base]
    if series:
        all_parts.append(series)
    all_parts.extend(parts)
    return "/".join(all_parts)


def display_round(series: str, round_label: str) -> str:
    return f"{series}/{round_label}" if series else round_label


def next_round_id(root: Path, config: dict[str, Any]) -> int:
    series = series_name(config)
    runs = root / namespaced_git_path("runs", series)
    if not runs.exists():
        return 1
    found: list[int] = []
    for path in runs.iterdir():
        match = re.fullmatch(r"round-(\d+)", path.name)
        if match:
            found.append(int(match.group(1)))
    return max(found, default=0) + 1


def round_name(round_id: int) -> str:
    return f"round-{round_id:03d}"


def read_prompt(root: Path, path: str) -> str:
    prompt_path = root / path
    if not prompt_path.exists():
        raise BookForgeError(f"Missing prompt file: {prompt_path}")
    return prompt_path.read_text(encoding="utf-8").strip()


def manuscript_context(root: Path, count: int) -> str:
    book_path = root / "book.md"
    if not book_path.exists():
        return ""
    text = book_path.read_text(encoding="utf-8")
    text = re.sub(r"<!--.*?-->", "", text, flags=re.DOTALL)
    paragraphs = [
        part.strip()
        for part in re.split(r"\n\s*\n", text)
        if part.strip() and not part.strip().startswith("#")
    ]
    return "\n\n".join(paragraphs[-count:])


def load_sources(root: Path, limit: int) -> str:
    source_dir = root / "sources"
    if not source_dir.exists():
        return ""
    chunks: list[str] = []
    remaining = limit
    for path in sorted(source_dir.glob("*.md")):
        if remaining <= 0:
            break
        text = path.read_text(encoding="utf-8").strip()
        if not text:
            continue
        excerpt = text[:remaining]
        chunks.append(f"## {path.name}\n{excerpt}")
        remaining -= len(excerpt)
    return "\n\n".join(chunks)


def criteria_text(config: dict[str, Any]) -> str:
    lines = []
    for item in config.get("criteria", []):
        lines.append(
            f"- {item['name']} (weight {item['weight']}): {item.get('description', '')}"
        )
    return "\n".join(lines)


def strip_code_fence(text: str) -> str:
    stripped = text.strip()
    match = re.fullmatch(r"```(?:json|markdown|md|text)?\s*(.*?)\s*```", stripped, re.DOTALL)
    if match:
        return match.group(1).strip()
    return stripped


def normalize_paragraph(text: str) -> str:
    text = strip_code_fence(text)
    lines = [line.strip() for line in text.splitlines()]
    lines = [line for line in lines if line and not line.lower().startswith(("paragraph:", "candidate:"))]
    return "\n\n".join(lines).strip()


def build_full_prompt(system_prompt: str, user_prompt: str) -> str:
    return f"SYSTEM:\n{system_prompt.strip()}\n\nUSER:\n{user_prompt.strip()}\n"


def call_llm(
    provider: str,
    role: str,
    system_prompt: str,
    user_prompt: str,
    config: dict[str, Any],
    args: argparse.Namespace,
) -> str:
    if provider == "mock":
        return mock_response(role, user_prompt)
    if provider == "cmd":
        command = args.llm_cmd or os.environ.get("BOOKFORGE_LLM_CMD")
        if not command:
            raise BookForgeError("Set BOOKFORGE_LLM_CMD or pass --llm-cmd for provider=cmd.")
        return run_cmd(shlex.split(command), Path.cwd(), build_full_prompt(system_prompt, user_prompt))
    if provider == "openai":
        return call_openai(system_prompt, user_prompt, config, args)
    raise BookForgeError(f"Unknown provider: {provider}")


def call_openai(
    system_prompt: str,
    user_prompt: str,
    config: dict[str, Any],
    args: argparse.Namespace,
) -> str:
    api_key = os.environ.get("OPENAI_API_KEY")
    if not api_key:
        raise BookForgeError("OPENAI_API_KEY is required for provider=openai.")
    model = args.model or config.get("model", "gpt-5.2")
    payload = {
        "model": model,
        "instructions": system_prompt,
        "input": user_prompt,
        "max_output_tokens": int(config.get("max_output_tokens", 1800)),
    }
    request = urllib.request.Request(
        "https://api.openai.com/v1/responses",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=180) as response:
            data = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise BookForgeError(f"OpenAI request failed: {exc.code}\n{body}") from exc

    if data.get("output_text"):
        return data["output_text"].strip()

    parts: list[str] = []
    for item in data.get("output", []):
        for content in item.get("content", []):
            if "text" in content:
                parts.append(content["text"])
    if parts:
        return "\n".join(parts).strip()
    raise BookForgeError(f"Could not find text in OpenAI response: {json.dumps(data)[:1000]}")


def mock_response(role: str, user_prompt: str) -> str:
    if role == "storyteller":
        return textwrap.dedent(
            """
            Core beat: The protagonist follows a changed street name to a closed transit station and finds evidence that someone expected them.
            Emotional pressure: They want the clue to mean their missing friend is alive, but fear it was planted by someone who knows that hope is their weakness.
            Concrete scene material: Wet platform tiles, an obsolete ticket machine, a paper map with one stop circled in blue pencil.
            Complication: The map points to a district that officially stopped existing years ago.
            Question left open: Who updated the machine's clock this morning?
            """
        ).strip()

    if role == "editor":
        candidates = re.findall(
            r'<CANDIDATE id="([^"]+)">\s*(.*?)\s*</CANDIDATE>',
            user_prompt,
            flags=re.DOTALL,
        )
        if not candidates:
            winner = "unknown"
            scores: list[dict[str, Any]] = []
        else:
            ranked = sorted(candidates, key=lambda item: (len(set(item[1].split())), len(item[1])), reverse=True)
            winner = ranked[0][0]
            scores = []
            for index, (candidate_id, paragraph) in enumerate(ranked):
                base = max(62, 92 - index * 5)
                scores.append(
                    {
                        "id": candidate_id,
                        "continuity": base,
                        "specificity": min(100, base + 2),
                        "tension": max(0, base - 1),
                        "voice": base,
                        "freshness": min(100, base + 1),
                        "total": base,
                        "notes": f"Mock score based on lexical variety and length; {len(paragraph.split())} words.",
                    }
                )
        return json.dumps(
            {
                "winner": winner,
                "scores": scores,
                "reason": "Mock editor selected the candidate with the strongest surface variety.",
                "revision_notes": "Replace mock mode with a real model when you are ready for literary judgment.",
            },
            indent=2,
        )

    style = role.replace("voice:", "").replace("synthesizer:", "")
    if role.startswith("synthesizer:"):
        return (
            "The ticket machine woke with a reluctant click, its green cursor blinking over a fare to a station "
            "the city denied having built, and for one breath the platform seemed to lean toward the name as if "
            "recognizing an old wound. The circled map trembled in the protagonist's hand, not from fear alone "
            "but from the indecent tenderness of being expected: someone had known the exact shape of their hope "
            "and had left it here among the wet tiles, the dead rails, the clock set freshly to morning."
        )
    if "romance" in style:
        return (
            "On the wet platform, the blue circle around the vanished district looked almost intimate, the kind "
            "of mark one person made for another when speech had become too dangerous. They touched the pencil "
            "line with a thumb and hated how quickly hope entered the body, how it warmed the ribs before reason "
            "could object. The ticket machine clicked awake beside them, offering a fare to nowhere, and in its "
            "dim screen they saw their own face waiting as if it had been summoned by someone who still remembered "
            "the private geography between two people."
        )
    if "adventure" in style:
        return (
            "The machine spat out a ticket before they touched it. A blue arrow crawled across the screen, pointing "
            "past the locked gates and down to the service stairs where rainwater ran in quick silver threads. They "
            "folded the obsolete map into their coat, vaulted the barrier, and heard the station clock strike a "
            "morning hour the rest of the city had already spent. Below, a maintenance lamp swung over rails that "
            "should have ended in concrete but instead curved toward the erased district."
        )
    if "philosopher" in style:
        return (
            "They had always thought a city remembered by preserving names, but the circled stop suggested the "
            "opposite: that forgetting was also a craft, maintained each dawn by careful hands. The ticket machine "
            "glowed in the closed station like a small argument against official time. To follow the map would be "
            "to admit that absence could have an address, and that hope, however foolish, was sometimes the mind's "
            "last honest instrument."
        )
    return (
        "The obsolete ticket machine rebooted on a maintenance kernel, its cracked display resolving a route hash "
        "that no public schedule should have recognized. Under the platform's damp fluorescent hum, the map's blue "
        "circle matched the machine's hidden destination code character for character. Someone had patched this "
        "terminal after midnight, bypassing the municipal wipe, and left the clock synchronized to a server that "
        "had supposedly gone dark with the district years ago."
    )


def storyteller_user_prompt(root: Path, config: dict[str, Any]) -> str:
    context = manuscript_context(root, int(config.get("context_paragraphs", 5))) or "[No accepted prose yet.]"
    sources = load_sources(root, int(config.get("source_character_limit", 6000))) or "[No source notes provided.]"
    return textwrap.dedent(
        f"""
        ACCEPTED MANUSCRIPT CONTEXT:
        {context}

        SOURCE NOTES:
        {sources}

        Propose the next story packet.
        """
    ).strip()


def voice_user_prompt(
    root: Path,
    config: dict[str, Any],
    story_packet: str,
    extra: str = "",
) -> str:
    context = manuscript_context(root, int(config.get("context_paragraphs", 5))) or "[No accepted prose yet.]"
    target = config.get("candidate_word_target", "120-180")
    return textwrap.dedent(
        f"""
        ACCEPTED MANUSCRIPT CONTEXT:
        {context}

        STORYTELLER PACKET:
        {story_packet}

        TARGET LENGTH:
        {target} words.

        {extra}
        """
    ).strip()


def editor_user_prompt(
    root: Path,
    config: dict[str, Any],
    story_packet: str,
    candidates: list[Candidate],
) -> str:
    context = manuscript_context(root, int(config.get("context_paragraphs", 5))) or "[No accepted prose yet.]"
    blocks = []
    for candidate in candidates:
        blocks.append(
            f'<CANDIDATE id="{candidate.candidate_id}">\n{candidate.paragraph}\n</CANDIDATE>'
        )
    candidate_blocks = "\n\n".join(blocks)
    return textwrap.dedent(
        f"""
        ACCEPTED MANUSCRIPT CONTEXT:
        {context}

        STORYTELLER PACKET:
        {story_packet}

        CRITERIA:
        {criteria_text(config)}

        CANDIDATES:
        {candidate_blocks}
        """
    ).strip()


def write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text.rstrip() + "\n", encoding="utf-8")


def commit_paths(cwd: Path, paths: list[str], message: str) -> str:
    run_git(["add", *paths], cwd)
    run_git(["commit", "-m", message], cwd)
    return run_git(["rev-parse", "HEAD"], cwd)


def worktree_base(root: Path) -> Path:
    repo_label = slug(root.name).replace("/", "-") or "repo"
    return root.parent / f".{repo_label}-bookforge-worktrees"


def create_agent_worktree(root: Path, branch: str, base_ref: str) -> Path:
    path = worktree_base(root) / branch.replace("/", "__")
    if path.exists():
        raise BookForgeError(f"Worktree path already exists: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    run_git(["worktree", "add", "-b", branch, str(path), base_ref], root)
    return path


def candidate_metadata(candidate: Candidate, series: str, round_label: str) -> dict[str, Any]:
    metadata = {
        "id": candidate.candidate_id,
        "round": round_label,
        "kind": candidate.kind,
        "parents": candidate.parents,
        "branch": candidate.branch,
        "commit": candidate.commit,
        "path": candidate.path,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    if series:
        metadata["series"] = series
    return metadata


def commit_candidate(
    root: Path,
    base_ref: str,
    series: str,
    round_label: str,
    candidate_id: str,
    kind: str,
    parents: list[str],
    paragraph: str,
) -> Candidate:
    safe_id = slug(candidate_id)
    branch = namespaced_git_path("agents", series, round_label, safe_id)
    worktree = create_agent_worktree(root, branch, base_ref)
    candidate_path = namespaced_git_path("candidates", series, round_label, f"{safe_id}.md")
    meta_path = namespaced_git_path("candidates", series, round_label, f"{safe_id}.json")

    candidate = Candidate(
        candidate_id=safe_id,
        branch=branch,
        commit="",
        path=candidate_path,
        paragraph=paragraph,
        kind=kind,
        parents=parents,
    )
    write_text(worktree / candidate_path, paragraph)
    write_text(worktree / meta_path, json.dumps(candidate_metadata(candidate, series, round_label), indent=2))
    commit = commit_paths(
        worktree,
        [candidate_path, meta_path],
        f"{kind}: {safe_id} candidate for {display_round(series, round_label)}",
    )
    candidate.commit = commit
    return candidate


def parse_editor_json(text: str) -> dict[str, Any]:
    raw = strip_code_fence(text)
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", raw, flags=re.DOTALL)
        if match:
            return json.loads(match.group(0))
        raise


def fallback_editor_result(candidates: list[Candidate], reason: str) -> dict[str, Any]:
    winner = max(candidates, key=lambda item: len(set(item.paragraph.split())))
    return {
        "winner": winner.candidate_id,
        "scores": [
            {
                "id": candidate.candidate_id,
                "continuity": 70,
                "specificity": 70,
                "tension": 70,
                "voice": 70,
                "freshness": 70,
                "total": 70,
                "notes": "Fallback score because editor JSON could not be parsed.",
            }
            for candidate in candidates
        ],
        "reason": reason,
        "revision_notes": "Inspect the raw editor response in the report.",
    }


def append_to_book(root: Path, paragraph: str) -> None:
    book_path = root / "book.md"
    existing = book_path.read_text(encoding="utf-8") if book_path.exists() else "# Untitled Book\n"
    existing = existing.rstrip()
    write_text(book_path, existing + "\n\n" + paragraph.strip() + "\n")


def cherry_pick_candidate(root: Path, candidate: Candidate) -> None:
    result = subprocess.run(
        ["git", "cherry-pick", "--no-commit", candidate.commit],
        cwd=root,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if result.returncode == 0:
        return
    subprocess.run(["git", "cherry-pick", "--abort"], cwd=root, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    write_text(root / candidate.path, candidate.paragraph)


def run_round(args: argparse.Namespace) -> None:
    root = repo_root()
    load_env_files(root)
    config = load_config(root)
    ensure_clean(root, args.allow_dirty)
    series = series_name(config)
    round_id = args.round or next_round_id(root, config)
    round_label = round_name(round_id)
    visible_round = display_round(series, round_label)
    provider = args.provider

    print(f"BookForge: starting {visible_round} with provider={provider}")

    storyteller_prompt = read_prompt(root, "prompts/storyteller.md")
    story_packet = normalize_paragraph(
        call_llm(provider, "storyteller", storyteller_prompt, storyteller_user_prompt(root, config), config, args)
    )
    story_path = namespaced_git_path("runs", series, round_label, "storyteller.md")
    write_text(root / story_path, story_packet)
    story_commit = commit_paths(root, [story_path], f"storyteller: propose {visible_round}")

    candidates: list[Candidate] = []
    for item in configured_voices(config):
        name = slug(item["name"])
        prompt = read_prompt(root, item["prompt"])
        paragraph = normalize_paragraph(
            call_llm(provider, f"voice:{name}", prompt, voice_user_prompt(root, config, story_packet), config, args)
        )
        candidates.append(
            commit_candidate(root, story_commit, series, round_label, name, "voice", [], paragraph)
        )
        print(f"BookForge: committed {name}")

    rng = random.Random(args.seed if args.seed is not None else round_id)
    first_order = candidates[:]
    synthesizer_prompt = read_prompt(root, "prompts/synthesizer.md")
    synthesizer_count = configured_synthesizer_count(config)
    for index in range(synthesizer_count):
        if len(first_order) < 2:
            break
        left, right = rng.sample(first_order, 2)
        synthesizer_id = f"synthesizer-{index + 1}-{left.candidate_id}-{right.candidate_id}"
        extra = textwrap.dedent(
            f"""
            FIRST SOURCE CANDIDATE ({left.candidate_id}):
            {left.paragraph}

            SECOND SOURCE CANDIDATE ({right.candidate_id}):
            {right.paragraph}
            """
        ).strip()
        paragraph = normalize_paragraph(
            call_llm(
                provider,
                f"synthesizer:{synthesizer_id}",
                synthesizer_prompt,
                voice_user_prompt(root, config, story_packet, extra),
                config,
                args,
            )
        )
        candidates.append(
            commit_candidate(
                root,
                story_commit,
                series,
                round_label,
                synthesizer_id,
                "synthesizer",
                [left.candidate_id, right.candidate_id],
                paragraph,
            )
        )
        print(f"BookForge: committed {synthesizer_id}")

    editor_prompt = read_prompt(root, "prompts/editor.md")
    raw_editor = call_llm(
        provider,
        "editor",
        editor_prompt,
        editor_user_prompt(root, config, story_packet, candidates),
        config,
        args,
    )
    try:
        editor_result = parse_editor_json(raw_editor)
    except Exception as exc:  # noqa: BLE001
        editor_result = fallback_editor_result(candidates, f"Editor JSON parse failed: {exc}")
        editor_result["raw_editor_response"] = raw_editor

    winner_id = slug(str(editor_result.get("winner", "")))
    by_id = {candidate.candidate_id: candidate for candidate in candidates}
    if winner_id not in by_id:
        editor_result = fallback_editor_result(candidates, f"Editor picked unknown winner: {winner_id}")
        winner_id = editor_result["winner"]
    winner = by_id[winner_id]

    cherry_pick_candidate(root, winner)
    append_to_book(root, winner.paragraph)

    report = {
        "series": series,
        "round": round_label,
        "story_commit": story_commit,
        "winner": winner.candidate_id,
        "winner_branch": winner.branch,
        "winner_commit": winner.commit,
        "candidates": [candidate_metadata(candidate, series, round_label) for candidate in candidates],
        "editor": editor_result,
    }
    report_path = namespaced_git_path("runs", series, round_label, "editor-report.json")
    write_text(root / report_path, json.dumps(report, indent=2))
    commit_paths(
        root,
        ["book.md", report_path, winner.path, winner.path.replace(".md", ".json")],
        f"editor: accept {winner.candidate_id} for {visible_round}",
    )
    print(f"BookForge: accepted {winner.candidate_id} into book.md")


def doctor(_: argparse.Namespace) -> None:
    root = repo_root()
    load_env_files(root)
    config = load_config(root)
    series = series_name(config)
    print(f"Repository: {root}")
    print(f"Current branch: {run_git(['branch', '--show-current'], root)}")
    print(f"Series: {series or '[legacy root]'}")
    print(f"Configured voices: {', '.join(item['name'] for item in configured_voices(config))}")
    print(f"Synthesizers per round: {configured_synthesizer_count(config)}")
    print(f"Worktree base: {worktree_base(root)}")
    missing = []
    for path in [
        "book.md",
        "prompts/storyteller.md",
        "prompts/editor.md",
        "prompts/synthesizer.md",
    ] + [item["prompt"] for item in configured_voices(config)]:
        if not (root / path).exists():
            missing.append(path)
    if missing:
        raise BookForgeError("Missing files:\n" + "\n".join(missing))
    print("Status: ready")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Local Git-based multi-agent book-writing loop.")
    sub = parser.add_subparsers(dest="command", required=True)

    doctor_parser = sub.add_parser("doctor", help="Check framework configuration.")
    doctor_parser.set_defaults(func=doctor)

    round_parser = sub.add_parser("round", help="Run one generation-selection round.")
    round_parser.add_argument("--provider", choices=["mock", "openai", "cmd"], default="mock")
    round_parser.add_argument("--model", help="Model name for provider=openai.")
    round_parser.add_argument("--llm-cmd", help="Command for provider=cmd. Reads prompt from stdin.")
    round_parser.add_argument("--round", type=int, help="Round number. Defaults to next available round.")
    round_parser.add_argument("--seed", type=int, help="Random seed for synthesizer pairings.")
    round_parser.add_argument("--allow-dirty", action="store_true", help="Allow running with uncommitted changes.")
    round_parser.set_defaults(func=run_round)
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    try:
        args.func(args)
    except BookForgeError as exc:
        print(f"BookForge error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
