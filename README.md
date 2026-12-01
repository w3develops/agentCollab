# AgentCollab

Use Claude Code, Codex, and Google Antigravity on the same Git repository. A local SQLite database holds direct messages, notes, delegated tasks, and review results. Linked Git worktrees share collaboration state with their parent checkout. Separate clones have separate state.

The CLI and MCP server require Python 3.9 or later with SQLite 3.35 or later, and Git. Each agent runs through its installed CLI and existing sign-in. The MCP server runs over stdio. The agent CLIs use their respective providers for inference and receive the task context they access.

## Quick start

Clone AgentCollab, check for your agent CLIs, and start the dashboard:

```sh
git clone https://github.com/w3develops/agentCollab.git
cd agentCollab
./local-collab doctor
./local-collab serve
```

Open [Local Collab](http://127.0.0.1:8765). Use **Add a Git project** to register the checkout you want the agents to work on, select it, describe your request, and click **Start collaboration**. In **Run settings**, you can choose a committed Git ref and provide a local verification command such as `npm test` or `python3 -m unittest`. The coordinator always runs `git diff --check` for code changes. It passes the verification command as an argument list and reports the real exit code and output. A fresh worktree gets committed files from the selected ref, so commands may require project dependencies to be available there.

## Browser workflow

Three independent plans lead to three peer critiques and a decision. If the decision requires you, answer in the browser to resume. For implementation, each assignment uses its own worktree, and overlapping file assignments run in dependency order. The coordinator integrates completed work on a local `local-collab/<run-id>` branch, runs checks, and asks all three agents for final review. Failed checks or blocking findings get up to two targeted repair rounds. The run shows a blocker when it needs intervention.

### Quota, sign-in, and agent handoffs

When a harness reports a usage, quota, or rate limit, the run shows which agent stopped, the step it was on, and your recovery options. A reset time appears only when the provider includes one, either as a time or as the provider's own wording. Sign-in failures show the sign-in command for that CLI. Other failures stay in their own category. Each option resumes from the saved checkpoint. Completed plans, critiques, edits, and checks are reused rather than rerun, including after a dashboard restart.

- **Retry now** reruns the failed step with the same agent. **Retry at…** schedules that retry for the provider's reset time. A restarted dashboard keeps the schedule.
- **Hand off coordinator role** moves plan selection, repairs, and the delivery summary to another available agent for the rest of the run. **Reassign this edit** gives an unfinished assignment to another agent in the same worktree.
- **Continue with two agents** removes the unavailable agent from later plans, critiques, and reviews. Its completed work is kept. Its coordinator role and unfinished edits go to the agent you choose. The selected plan can only assign agents that remain on the team.

Every edit, including a substitute's edit or repair, needs a final review from an agent that did not write it. The configured check and `git diff --check` still run on the delivered head. **Overview** shows who took over, who left the run, and which agents planned, critiqued, and reviewed each edit. The delivery summary reports the same coverage. Plans, critiques, and reviews are each agent's independent view, so you can retry or drop them, but you can't reassign them.

To add a harness such as Hermes, write a runner with the same signature as `run_codex`, register a `Harness` in `agent_adapters.HARNESSES` with its binary, sign-in instruction, and any provider-specific quota or sign-in wording, and add its identity to `store.AGENTS`.

Use **Pause** to stop at the next checkpoint or **Cancel** to stop a run. Completed steps, answers, reasoning events emitted by the harnesses, and the run status are recorded in SQLite. Restarting the dashboard lets you resume interrupted work. The **Diff** tab shows the integrated changes, and **Overview** gives the branch and worktree path. Run worktrees live in `~/.local/state/local-collab/worktrees/` by default. You can review and integrate the local delivery branch using your usual Git workflow.

### Tools & instructions

The dashboard inventories local MCP configurations for the three harnesses, commonly used executables on the server's PATH, Node and Python dependencies declared by the checkout, and detected instruction files, skills, and plugin packages. Python 3.11 or later enables TOML discovery. The instruction viewer opens files from the discovered locations, including Hermes's `SOUL.md` when present.

**Enable for…** selects eligible local stdio MCP definitions for a project and specific agents in future dashboard runs. **Check connection** starts that server and performs MCP discovery. Servers with HTTP or authentication configuration are shown for native setup. The app displays native plugin settings separately from the tools granted to a managed run. CLI sign-ins are exercised by the live agent turns.

The browser service binds to loopback and uses a per-server request token. The CLI/MCP commands remain available separately. Runs and project registrations share the configured SQLite database with the manual collaboration commands.

A live browser test used all three harnesses from request through delivery, including clarification across a restart, separate worktrees, and an explicit integration check. Each harness also read a test note through a selected shared MCP server. Automated tests exercise repair after a failing check, pause and cancellation, Git isolation, and loopback API access.

## Run a handoff

From any Git checkout:

```sh
local-collab doctor
local-collab delegate codex "Inspect README.md and suggest one specific clarification."
local-collab tasks
local-collab run <task-id>
local-collab task <task-id>
```

You can also run `./local-collab` from this directory with `--repo /path/to/checkout`. On another Mac, put this checkout's `local-collab` executable on your PATH, for example by symlinking it from `~/.local/bin`. Keep the Python files beside it.

The running agent gets the `local_collab` MCP tools. Ask it to use `delegate` to hand off a follow-up or review, `send` and `inbox` to exchange messages, or `remember` and `recall` to share a decision. Use the CLI to run the next task. A completed task stores the final reply and delivers it to the sender's inbox. Completion means the native turn returned a result. Read that result to see what the agent accomplished.

| CLI command | Purpose |
| --- | --- |
| `send <peer> "<message>"` | Send to `claude`, `codex`, `antigravity`, or `user` |
| `inbox` | Read the latest 25 messages for the current identity |
| `remember <key> "<note>"` | Save a note by key. Saving the same key replaces its value |
| `recall [key]` | List recent note keys or read a specific note |
| `delegate <agent> "<assignment>" --kind review` | Queue a read-only review |
| `--as codex inbox` | Inspect the Codex inbox from your terminal |
| `retry <task-id>` | Requeue a failure or expired run. Check prior handoffs and edits first |

For a code change, create a worktree and give the task an explicit writable run:

```sh
local-collab worktree ../my-project-agent --base HEAD
local-collab delegate codex "Apply the agreed README clarification."
local-collab run <task-id> --workspace ../my-project-agent --write
git -C ../my-project-agent status --short
git -C ../my-project-agent diff
local-collab delegate antigravity "Review the README changes against the assignment." --kind review
local-collab run <review-id> --workspace ../my-project-agent
```

The CLI leaves edits in the linked worktree for you to review and integrate. Reviews use Codex read-only mode, Antigravity plan mode, or Claude's read-only file tools. A run that edits a worktree takes an exclusive lock for that worktree. MCP messages and notes remain writable during a review.

## Local state and client integration

The default database is `~/.local/state/local-collab/state.sqlite3`. Override it with `--db` or `LOCAL_COLLAB_DB`. Messages and notes are shared deliberately through MCP. Avoid putting credentials or private keys in tasks or notes. Agent identity identifies the local adapter or terminal profile. Anyone who can run the CLI and access the database has the same local access as the operator.

You're ready to run tasks with `local-collab run`. It supplies MCP configuration to each native process for that run. To connect a separate interactive session, `local-collab --repo /path/to/checkout --as <agent> mcp-config` prints the stdio command and arguments for that repository and identity. Keep the generated configuration specific to that checkout. The Antigravity runner uses `agy acp` to inject the MCP server into a single session.

## Verify

```sh
python3 -m unittest discover -s tests -v
python3 tests/live_smoke.py --repo /path/to/javascript-project --base HEAD
```

Choose a trusted JavaScript repository with a `scripts.build` entry in `package.json`. The live smoke creates a disposable worktree at the selected ref, asks Codex to write a temporary build-command draft and save a shared note, and asks Antigravity and Claude to read the note and review the draft. It checks the stored delegation, memory, direct replies, and worktree contents. Use `--skip-claude` to run only the Codex and Antigravity portion. The live test uses agent quota. If Claude Code needs a new sign-in, use `claude auth login --claudeai` in Terminal.

The original three-agent smoke passed with Codex CLI `0.149.1`, Antigravity `1.5.20`, and Claude Code `2.1.285`. These are tested versions, and newer versions can be checked with the same smoke test.

## Research and next milestones

- Agent Intercom is an MIT-licensed stdio mailbox. Its 20 upstream tests passed locally. It uses JSON files for messages and adds a daemon for live push. The task queue and keyed repository memory for this project use SQLite. [Agent Intercom](https://github.com/iambashar/agent-intercom/tree/80979b28d6c76643212c5101653000b23c2c18fa)
- Agent Switchboard already combines a Python MCP server, SQLite, and headless delegation. The evaluated revision has Windows-first setup, broader model routing, and a noncommercial license. [Agent Switchboard](https://github.com/FutureisinPast/mcp-agent-switchboard/tree/5c0b0d471126af554f7ebacb833b6d14159378d6)
- AgentFlow covers scheduling and a dashboard through a larger application. The first milestone uses CLI-driven handoffs with a single local datastore. [AgentFlow](https://github.com/harun-yardimci/agentflow)
- MCP supplies collaboration tools. ACP supplies the Antigravity session interface. A2A is a candidate for the future API when independent agent endpoints need discovery and task exchange. [MCP stdio](https://modelcontextprotocol.io/specification/2025-11-25/basic/transports) · [ACP sessions](https://agentclientprotocol.com/protocol/v1/session-setup) · [A2A specification](https://a2a-protocol.org/latest/specification/)

Future milestones include more harnesses and Homebrew and npm packaging.

## License

[MIT](LICENSE)
