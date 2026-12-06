[![progress-banner](https://backend.codecrafters.io/progress/claude-code/4eaff148-1f45-4394-8d39-be3b56986f6d)](https://app.codecrafters.io/users/vedant-kokate?r=2qF)

# A small coding agent in Python

A command-line coding agent in about 500 lines of Python. You give it a prompt. It asks a model what to do, runs the tools the model picks (read a file, write a file, run a shell command, load a skill, ask a language server), sends the results back, and repeats until the model answers without calling a tool.

It was built for the CodeCrafters [Build Your Own Claude Code](https://codecrafters.io/challenges/claude-code) challenge. It uses the OpenAI-compatible chat API through OpenRouter, with `anthropic/claude-haiku-4.5` as the model.

```sh
export OPENROUTER_API_KEY=...
./your_program.sh -p "Find where parse_header is defined and rename it to read_header everywhere"
```

> [!WARNING]
> The `Bash` tool runs whatever command the model asks for, through the shell and with no confirmation. Only run it in a folder or container you don't mind losing.

## The loop

`run_agent` in [`app/main.py`](app/main.py) is the whole agent:

1. Collect any new diagnostics from the language server, if one is connected (see below).
2. Send the conversation and the tool list to the model.
3. If the reply has no tool calls, print it and stop.
4. Otherwise run each tool call, add its result to the conversation as a `tool` message, and go back to step 1.

## Tools

| Tool | What it does |
| --- | --- |
| `Read` | Returns a file's contents. An error comes back as text, so the model can recover from it. |
| `Write` | Overwrites a file, then tells the language server the file changed |
| `Bash` | Runs a shell command in the current directory and returns stdout and stderr together |
| `Skill` | Loads a skill's instructions (see below) |
| `LSP` | `goToDefinition` and `findReferences`, offered only when a language server is available |

## Skills

Skills follow the `.claude/skills/<name>/SKILL.md` layout: frontmatter with a `name` and a `description`, then the instructions.

- **Discovery.** At startup it reads the frontmatter of every skill and lists the names and descriptions in the system prompt. The full instructions are loaded only when the model calls `Skill`.
- **Arguments.** `$ARGUMENTS` is replaced with the whole argument string. `$ARGUMENTS[0]` and `$0` are replaced with single words from it.
- **Slash prompts.** A prompt like `/lint /test src/` loads each skill in order and gives both of them `src/` as their argument.
- **Forked skills.** A skill with `context: fork` runs in a separate conversation. Only its final answer comes back to the main agent, so its tool calls don't fill up the main context.
- **Bundled scripts.** If a skill has a `scripts/` folder, the agent adds a note saying where the skill lives. Relative paths in the instructions then point to the right place.
- **Path check.** The skill name must be a folder directly inside `.claude/skills`, so a name like `../../etc` doesn't load anything.

## Language server

The course provides a small HTTP bridge to a language server ([`app/lsp_client.py`](app/lsp_client.py)). The agent keeps track of the documents itself:

- **Keeping the server up to date.** The first `Write` to a file sends `didOpen`. Each later `Write` sends `didChange` with a higher version number, so the server always has the file's current text.
- **Positions.** Models count lines from 1 and language servers count from 0. The tool takes 1-based positions and converts them. References are grouped by file and shown with paths relative to the current directory.
- **Diagnostics.** Before every model call, the agent fetches new diagnostics. It drops diagnostics for an older version of a file and anything the model has already been shown. The rest are added to the latest tool result inside a `<new-diagnostics>` block. That way the model sees the compile errors its own edit caused right after making it.
- **Stale positions.** After an edit, line numbers move. The system prompt tells the model to look the symbol up again with `goToDefinition` before calling `findReferences`, instead of reusing a position from before the edit.

## Running it

Requires [uv](https://docs.astral.sh/uv/) and Python 3.14 or newer.

| Variable | Purpose |
| --- | --- |
| `OPENROUTER_API_KEY` | Required |
| `OPENROUTER_BASE_URL` | Optional. Defaults to `https://openrouter.ai/api/v1`, and any OpenAI-compatible endpoint works. |
| `CODECRAFTERS_LSP_URL` | Optional. Turns on the `LSP` tool and diagnostics. |

The agent runs one prompt (`-p`) and exits. There is no interactive mode, and the conversation isn't saved between runs.
