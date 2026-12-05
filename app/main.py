import argparse
import json
import os
import re
import sys
import subprocess
from pathlib import Path
from urllib.parse import unquote, urlparse

from openai import OpenAI
from .lsp_client import LSPClient

API_KEY = os.getenv("OPENROUTER_API_KEY")
BASE_URL = os.getenv("OPENROUTER_BASE_URL", default="https://openrouter.ai/api/v1")

def get_skills_prompt():
    skills = []
    for skill_file in sorted(Path(".claude/skills").glob("*/SKILL.md")):
        lines = skill_file.read_text().splitlines()
        if not lines or lines[0].strip() != "---":
            continue
        try:
            end = lines.index("---", 1)
        except ValueError:
            continue
        metadata = {}
        for line in lines[1:end]:
            key, separator, value = line.partition(":")
            if separator and key.strip() in ("name", "description"):
                metadata[key.strip()] = value.strip().strip("\"'")
        name = metadata.get("name")
        description = metadata.get("description")
        if name and description:
            skills.append(f"- {name}: {description}")
    if not skills:
        return None
    return (
        "You have access to the following skills:\n\n"
        + "\n".join(skills)
        + "\n\nIf a skill matches the user's request, call the Skill tool with its name "
        "and follow the instructions it returns."
    )

def get_skill_body(skill_name):
    skills_dir = Path(".claude/skills").resolve()
    skill_file = skills_dir / skill_name / "SKILL.md"
    if skill_file.parent.resolve().parent != skills_dir:
        return None
    try:
        lines = skill_file.read_text().splitlines()
        end = lines.index("---", 1)
    except (OSError, ValueError):
        return None
    if not lines or lines[0].strip() != "---":
        return None
    return "\n".join(lines[end + 1:]).strip()

def get_skill_context(skill_name):
    skills_dir = Path(".claude/skills").resolve()
    skill_file = skills_dir / skill_name / "SKILL.md"
    if skill_file.parent.resolve().parent != skills_dir:
        return None
    try:
        lines = skill_file.read_text().splitlines()
        end = lines.index("---", 1)
    except (OSError, ValueError):
        return None
    if not lines or lines[0].strip() != "---":
        return None
    for line in lines[1:end]:
        key, separator, value = line.partition(":")
        if separator and key.strip() == "context":
            return value.strip().strip("\"'")
    return None

def substitute_skill_arguments(skill_body, skill_arguments):
    argument_values = skill_arguments.split()

    def replace_placeholder(match):
        if match.group(1) is not None:
            index = int(match.group(1))
            return argument_values[index] if index < len(argument_values) else ""
        if match.group(2) is not None:
            index = int(match.group(2))
            return argument_values[index] if index < len(argument_values) else ""
        return skill_arguments

    return re.sub(r"\$ARGUMENTS(?:\[(\d+)\])?|\$(\d+)", replace_placeholder, skill_body)

def load_skill(skill_name, skill_arguments=None):
    skill_body = get_skill_body(skill_name)
    if skill_body is None:
        return None
    if (Path(".claude/skills") / skill_name / "scripts").is_dir():
        skill_body = (
            f"Skill: {skill_name} (located at .claude/skills/{skill_name})\n"
            f"Paths in the instructions below are relative to that folder.\n\n"
            f"{skill_body}"
        )
    if skill_arguments is None:
        return skill_body
    return substitute_skill_arguments(skill_body, skill_arguments)

def expand_skill_prompt(prompt):
    if not prompt.startswith("/"):
        return [prompt]

    tokens = list(re.finditer(r"\S+", prompt))
    skill_bodies = []
    index = 0
    while index < len(tokens):
        token = tokens[index].group()
        if not token.startswith("/"):
            break
        skill_body = load_skill(token[1:])
        if skill_body is None:
            break
        skill_bodies.append(skill_body)
        index += 1

    if not skill_bodies:
        return [prompt]
    skill_arguments = prompt[tokens[index].start():] if index < len(tokens) else ""
    return [substitute_skill_arguments(body, skill_arguments) for body in skill_bodies]

def tool_skill(tool_call, client, lsp_client=None):
    arguments = json.loads(tool_call.function.arguments)
    skill_name = arguments.get("name")
    if not isinstance(skill_name, str) or not skill_name:
        return "Skill name is required."
    skill_body = load_skill(skill_name, arguments.get("args") or "")
    if skill_body is None:
        return f"Skill not found: {skill_name}"
    if get_skill_context(skill_name) == "fork":
        answer = run_agent(client, [{"role": "user", "content": skill_body}], lsp_client)
        return f"Skill {skill_name} ran in a separate context and returned: {answer}"
    return skill_body

def get_chat_response(client, messages, lsp_client=None):
    tools = [
    {
        "type": "function",
        "function": {
            "name": "Read",
            "description": "Read and return the contents of a file",
            "parameters": {
                "type": "object",
                "properties": {
                    "file_path": {
                        "type": "string",
                        "description": "The path to the file to read"
                    }
                },
                "required": ["file_path"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "Write",
            "description": "Write content to a file",
            "parameters": {
            "type": "object",
            "required": ["file_path", "content"],
            "properties": {
                "file_path": {
                "type": "string",
                "description": "The path of the file to write to"
                },
                "content": {
                "type": "string",
                "description": "The content to write to the file"
                }
            }
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "Bash",
            "description": "Execute a shell command",
            "parameters": {
            "type": "object",
            "required": ["command"],
            "properties": {
                "command": {
                "type": "string",
                "description": "The command to execute"
                }
            }
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "Skill",
            "description": "Load a skill's instructions into the conversation",
            "parameters": {
                "type": "object",
                "required": ["name"],
                "properties": {
                    "name": {"type": "string", "description": "The name of the skill to use"},
                    "args": {"type": "string", "description": "Optional arguments for the skill"}
                }
            }
        }
    }]
    if lsp_client is not None:
        tools.append({
            "type": "function",
            "function": {
                "name": "LSP",
                "description": "Find definitions or references with one-based line and character positions. After edits, refresh the definition location before findReferences; use the exact returned position, never an estimated line.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "operation": {"type": "string", "enum": ["goToDefinition", "findReferences"]},
                        "filePath": {
                            "type": "string",
                            "description": "Absolute path, or a path relative to the agent's current working directory."
                        },
                        "line": {"type": "integer", "minimum": 1, "description": "1-based line number of the symbol."},
                        "character": {
                            "type": "integer",
                            "minimum": 1,
                            "description": "1-based character offset in UTF-16 code units (same as character count for ASCII)."
                        }
                    },
                    "required": ["operation", "filePath", "line", "character"]
                }
            }
        })
    return client.chat.completions.create(
        model="anthropic/claude-haiku-4.5",
        messages=messages,
        tools=tools,
    )

def get_document_versions(lsp_client):
    versions = getattr(lsp_client, "document_versions", None)
    if versions is None:
        versions = {}
        lsp_client.document_versions = versions
    return versions

def get_lsp_language_id(lsp_client, file_path):
    language_map = getattr(lsp_client, "extension_to_language", None)
    if language_map is None:
        language_map = getattr(lsp_client, "extensionToLanguage", {})
    return language_map.get(file_path.suffix)

def tool_write(tool_call, lsp_client=None):
    arguments = json.loads(tool_call.function.arguments)
    file_path = arguments.get("file_path")
    content = arguments.get("content")

    if not file_path or content is None:
        raise RuntimeError("file_path or content argument is missing in tool call")
    try:
        with open(file_path, "w") as f:
            f.write(content)
    except Exception as e:
        raise RuntimeError(f"Failed to write to file {file_path}: {e}")
    if lsp_client is None:
        return

    resolved_path = Path(file_path).resolve()
    language_id = get_lsp_language_id(lsp_client, resolved_path)
    if language_id is None:
        return
    uri = resolved_path.as_uri()
    versions = get_document_versions(lsp_client)
    if uri in versions:
        version = versions[uri] + 1
        lsp_client.notify("textDocument/didChange", {
            "textDocument": {"uri": uri, "version": version},
            "contentChanges": [{"text": content}],
        })
    else:
        version = 1
        lsp_client.notify("textDocument/didOpen", {
            "textDocument": {
                "uri": uri,
                "languageId": language_id,
                "version": version,
                "text": content,
            }
        })
    versions[uri] = version

def tool_read(tool_call):
    arguments = json.loads(tool_call.function.arguments)
    file_path = arguments.get("file_path")
    if not file_path:
        raise RuntimeError("file_path argument is missing in tool call")
    try:
        with open(file_path, "r") as f:
            file_contents = f.read()
    except Exception as e:
        return f"Failed to read file {file_path}: {e}"
    return file_contents

def tool_lsp(tool_call, lsp_client):
    arguments = json.loads(tool_call.function.arguments)
    file_path = Path(arguments["filePath"]).resolve()
    uri = file_path.as_uri()
    versions = get_document_versions(lsp_client)
    if uri not in versions:
        lsp_client.notify("textDocument/didOpen", {
            "textDocument": {
                "uri": uri,
                "languageId": get_lsp_language_id(lsp_client, file_path),
                "version": 1,
                "text": file_path.read_text(),
            }
        })
        versions[uri] = 1

    position = {
        "line": arguments["line"] - 1,
        "character": arguments["character"] - 1,
    }
    if arguments["operation"] == "findReferences":
        references = lsp_client.request("textDocument/references", {
            "textDocument": {"uri": uri},
            "position": position,
            "context": {"includeDeclaration": True},
        })
        if not references:
            return "No references found."

        references_by_file = {}
        for reference in references:
            reference_uri = urlparse(reference["uri"])
            reference_path = Path(unquote(reference_uri.path)).resolve()
            relative_path = os.path.relpath(reference_path, Path.cwd())
            start = reference["range"]["start"]
            references_by_file.setdefault(relative_path, []).append(
                f"  Line {start['line'] + 1}:{start['character'] + 1}"
            )
        locations = "\n\n".join(
            f"{path}:\n" + "\n".join(lines)
            for path, lines in references_by_file.items()
        )
        file_count = len(references_by_file)
        reference_label = "reference" if len(references) == 1 else "references"
        file_label = "file" if file_count == 1 else "files"
        return f"Found {len(references)} {reference_label} across {file_count} {file_label}:\n\n{locations}"

    result = lsp_client.request("textDocument/definition", {
        "textDocument": {"uri": uri},
        "position": position,
    })
    if not result:
        return "No definition found."
    definition_uri = urlparse(result["uri"])
    definition_path = Path(unquote(definition_uri.path)).resolve()
    relative_path = os.path.relpath(definition_path, Path.cwd())
    start = result["range"]["start"]
    return f"Defined in {relative_path}:{start['line'] + 1}:{start['character'] + 1}"

def collect_new_diagnostics(lsp_client):
    if lsp_client is None:
        return None

    cursor = getattr(lsp_client, "notification_cursor", 0)
    batch = lsp_client.notifications(after=cursor, timeout_ms=0)
    lsp_client.notification_cursor = batch["cursor"]
    current_diagnostics = getattr(lsp_client, "current_diagnostics", {})
    shown_diagnostics = getattr(lsp_client, "shown_diagnostics", {})
    updated_uris = set()

    for notification in batch.get("notifications", []):
        if notification.get("method") != "textDocument/publishDiagnostics":
            continue
        params = notification["params"]
        uri = params["uri"]
        version = params.get("version")
        if version is not None and version != get_document_versions(lsp_client).get(uri):
            continue
        current_diagnostics[uri] = params.get("diagnostics", [])
        updated_uris.add(uri)

    lsp_client.current_diagnostics = current_diagnostics
    new_by_uri = {}
    for uri in updated_uris:
        diagnostics = current_diagnostics[uri]
        previously_shown = shown_diagnostics.get(uri, set())
        new_diagnostics = [
            diagnostic
            for diagnostic in diagnostics
            if json.dumps(diagnostic, sort_keys=True) not in previously_shown
        ]
        shown_diagnostics[uri] = {
            json.dumps(diagnostic, sort_keys=True) for diagnostic in diagnostics
        }
        if new_diagnostics:
            new_by_uri[uri] = new_diagnostics
    lsp_client.shown_diagnostics = shown_diagnostics

    if not new_by_uri:
        return None
    sections = []
    for uri, diagnostics in new_by_uri.items():
        path = Path(unquote(urlparse(uri).path)).resolve()
        relative_path = os.path.relpath(path, Path.cwd())
        lines = [f"{relative_path}:"]
        for diagnostic in diagnostics:
            start = diagnostic["range"]["start"]
            lines.append(
                f"  [Line {start['line'] + 1}:{start['character'] + 1}] {diagnostic['message']}"
            )
        sections.append("\n".join(lines))
    return (
        "<new-diagnostics>The following new diagnostic issues were detected:\n\n"
        + "\n\n".join(sections)
        + "</new-diagnostics>"
    )

def append_diagnostic_feedback(messages, diagnostic_feedback):
    for message in reversed(messages):
        if message.get("role") == "tool":
            previous_content = message.get("content") or ""
            message["content"] = f"{previous_content}\n\n{diagnostic_feedback}".strip()
            return
    messages.append({"role": "user", "content": diagnostic_feedback})

def run_agent(client, messages, lsp_client=None):
    while True:
        diagnostic_feedback = collect_new_diagnostics(lsp_client)
        if diagnostic_feedback:
            append_diagnostic_feedback(messages, diagnostic_feedback)
        chat = get_chat_response(client, messages, lsp_client)
        if not chat.choices or len(chat.choices) == 0: raise RuntimeError("no choices in response")

        choice = chat.choices[0]
        message = choice.message
        assistant_message = {
            "role": "assistant",
            "content": message.content,
        }

        if message.tool_calls:
            assistant_message["tool_calls"] = [
                {
                    "id": tool_call.id,
                    "type": "function",
                    "function": {
                        "name": tool_call.function.name,
                        "arguments": tool_call.function.arguments,
                    },
                }
                for tool_call in message.tool_calls
            ]
        else:
            return message.content
        messages.append(assistant_message)

        if not message.tool_calls:
            break
        tool_calls = message.tool_calls
        for tool_call in tool_calls:
            if tool_call.function.name == "Read":
                file_contents = tool_read(tool_call)
                messages.append({"role": "tool", "content": file_contents, "tool_call_id": tool_call.id})
            elif tool_call.function.name == "Skill":
                skill_contents = tool_skill(tool_call, client, lsp_client)
                messages.append({"role": "tool", "content": skill_contents, "tool_call_id": tool_call.id})
            elif tool_call.function.name == "LSP":
                result = tool_lsp(tool_call, lsp_client)
                messages.append({"role": "tool", "content": result, "tool_call_id": tool_call.id})
            elif tool_call.function.name == "Write":
                tool_write(tool_call, lsp_client)
                messages.append({"role": "tool", "tool_call_id": tool_call.id, "content": "File written successfully"})
            elif tool_call.function.name == "Bash":
                arguments = json.loads(tool_call.function.arguments)
                command = arguments.get("command")
                if not command:
                    raise RuntimeError("command argument is missing in tool call")
                try:
                    environment = os.environ.copy()
                    environment.pop("PYTHONSAFEPATH", None)
                    result = subprocess.run(
                        command,
                        shell=True,
                        cwd=Path(__file__).resolve().parent.parent,
                        env=environment,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT,
                        text=True,
                    ).stdout
                except Exception as e:
                    raise RuntimeError(f"Failed to execute command {command}: {e}")
                messages.append({"role": "tool", "tool_call_id": tool_call.id, "content": result})

def main():
    p = argparse.ArgumentParser()
    p.add_argument("-p", required=True)
    args = p.parse_args()
    if not API_KEY:
        raise RuntimeError("OPENROUTER_API_KEY is not set")

    lsp_client = LSPClient.from_environment()
    if lsp_client is not None:
        print("LSP client connected", file=sys.stderr)
    client = OpenAI(api_key=API_KEY, base_url=BASE_URL)
    messages = [
        {"role": "user", "content": prompt}
        for prompt in expand_skill_prompt(args.p)
    ]
    skills_prompt = get_skills_prompt()
    if skills_prompt:
        messages.insert(0, {"role": "system", "content": skills_prompt})
    if lsp_client is not None:
        messages.insert(0, {
            "role": "system",
            "content": "After all requested Write edits, complete any requested final findReferences before running tests or responding. First refresh the symbol's location with goToDefinition from a current use (or Read the updated definition), then pass that exact returned filePath, line, and character to findReferences. Positions are one-based; never estimate a shifted line or reuse a pre-edit location.",
        })
    print(run_agent(client, messages, lsp_client))


if __name__ == "__main__":
    main()
