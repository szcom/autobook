# BookForge

BookForge is a local Git-based writing loop inspired by agentic research workflows:

1. A storyteller proposes the next narrative beat.
2. Several voices rewrite that beat through distinct literary lenses.
3. Synthesizers combine random first-order outputs into stranger alternatives.
4. An editor scores every candidate against explicit criteria.
5. The winning candidate is cherry-picked into the main branch and appended to `book.md`.

Every voice writes to its own Git branch and commits its candidate. The editor keeps the book's main line moving while the alternate branches remain available for later mining.

## Quick Start

Run a deterministic local mock round:

```bash
python3 scripts/bookforge.py round --provider mock
```

Run with OpenAI:

```bash
cp .env.example .env
# edit .env and set OPENAI_API_KEY
python3 scripts/bookforge.py round --provider openai --model gpt-5.2
```

The runner loads `.env` automatically. `.env` and `.evn` are ignored by Git so secrets stay local.

Run with any command-line LLM that reads a prompt from stdin and prints a response:

```bash
BOOKFORGE_LLM_CMD="your-llm-command --some-flag" python3 scripts/bookforge.py round --provider cmd
```

Run through the installed Codex CLI instead of an API key:

```bash
BOOKFORGE_LLM_CMD="./scripts/codex_llm.sh" python3 scripts/bookforge.py round --provider cmd
```

Optionally set `BOOKFORGE_CODEX_MODEL` if you want a specific Codex model.

Check the setup:

```bash
python3 scripts/bookforge.py doctor
```

## Files

- `book.md`: the accepted manuscript.
- `bookforge.json`: role list, criteria, model defaults, series name, and round settings.
- `prompts/storyteller.md`: creates the next story packet.
- `prompts/voices/*.md`: first-order style transforms.
- `prompts/synthesizer.md`: mixes two voice outputs.
- `prompts/editor.md`: scores candidates and selects the winner.
- `sources/`: optional notes, research, fragments, or world material. The prompts ask agents to transform these into original prose, not copy them.
- `runs/`: committed round briefs and editor reports.
- `candidates/`: committed only for the winning candidate on the main branch; all candidates remain in their agent branches.

## Git Layout

For `scratch-001/round-001`, branches look like this:

```text
agents/scratch-001/round-001/romance
agents/scratch-001/round-001/adventure
agents/scratch-001/round-001/philosopher
agents/scratch-001/round-001/technophile
agents/scratch-001/round-001/synthesizer-1-romance-adventure
```

Temporary worktrees are created next to this repository, in a folder named like `.autobook-bookforge-worktrees`.

Useful inspection commands:

```bash
git branch --list "agents/*"
git show agents/scratch-001/round-001/romance:candidates/scratch-001/round-001/romance.md
git log --oneline --graph --decorate --all
```

## Tuning

Edit `bookforge.json` to change criteria weights, context length, synthesizer count, or default model. Edit the prompt files to change the voices. The framework intentionally keeps orchestration separate from taste: the prompts are the literary control surface.

Set `series_name` in `bookforge.json` to start a fresh namespaced run without colliding with older agent branches or run artifacts.
