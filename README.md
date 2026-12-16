# Workflow Agent

**AI-Powered Administrative & Productivity Assistant**

![Python 3.14](https://img.shields.io/badge/Python-3.14-3776AB)
![Streamlit](https://img.shields.io/badge/Streamlit-1.63-FF4B4B)
![LangChain](https://img.shields.io/badge/LangChain-1.4-26736A)
![LangGraph](https://img.shields.io/badge/LangGraph-1.2-26736A)
![Groq provider](https://img.shields.io/badge/Groq-provider-F55036)
![Gemini provider](https://img.shields.io/badge/Gemini-provider-4285F4)
[![MIT License](https://img.shields.io/badge/License-MIT-2E8540)](LICENSE)
[![Release v1.0.0](https://img.shields.io/badge/Release-v1.0.0-475569)](https://github.com/m0hammd-alkhatib/workflow-agent/releases/tag/v1.0.0)

Manage notes, schedules, and contacts from one workspace. Ask questions about documents, draft email, and review the exact changes before applying them.

![Workflow Agent dashboard with the chat composer, quick prompts, today's schedule, and recent notes](docs/images/dashboard.png)

*Dark Mode dashboard with a fictional schedule and sample notes.*

[Official v1.0.0 release](https://github.com/m0hammd-alkhatib/workflow-agent/releases/tag/v1.0.0) · [Quick Start](#quick-start) · [Architecture](#architecture) · [Security and Privacy](#security-and-privacy)

## Overview

Workflow Agent is designed for independent professionals and small-office administrators who want a single-user workspace for routine tasks. The Streamlit dashboard and terminal CLI share the same agent and local SQLite database. Chat uses the selected AI provider over the network.

## Key Features

- **Manage records.** Find and update notes, events, and contacts through the assistant. The dashboard shows upcoming events, recent notes, and the current attachment. Note and event deletions require dashboard confirmation.
- **Approve changes and verify outcomes.** Natural-language requests can propose operations for review. Execution receipts show whether a change was confirmed, failed, partially completed, or remains uncertain.
- **Work with documents.** Attach PDF, DOCX, TXT, or Markdown files. Ask questions or request a tool-free summary of the extracted text or a selected excerpt.
- **Draft email and check weather.** Review a draft and its separate attachments before sending. Look up the weather for a city explicitly authorized in the current message.
- **Choose a provider and monitor usage.** Groq with `qwen/qwen3.8-27b` is the default. Google Gemini is available as an alternative. The dashboard shows model attempts, provider-reported tokens, and local Groq reservations.
- **Work in Arabic or English.** The responsive Streamlit dashboard supports right-to-left and left-to-right text, Markdown, and dark and light themes.

## Screenshots and Demo

These screenshots capture the actual Workflow Agent interface in an isolated, single-user local session. All records and documents shown are synthetic. Model responses and operation proposals were scripted for the demo. After explicit approval, the application wrote to the demo database and produced execution receipts through its normal execution paths. Email delivery ran in simulation mode. The screenshots do not verify live model inference or SMTP delivery.

### Document Summary

![DOCX summary with extracted-text coverage, key findings, and paragraph citations in the chat workspace](docs/images/document-summary.png)

*Simulated summary of a fictional DOCX report, with paragraph citations and coverage of all extracted text.*

### Approval-Based Workflows

The simulated proposal moves the **Project Progress Review** from **13:00** to **14:30**. The event stays at **13:00** until the user explicitly approves the change.

![Event update proposal awaiting approval, with 14:30 in the proposal and 13:00 still visible in the schedule](docs/images/action-approval.png)

*Before approval, the scripted proposal shows the exact field under review.*

![Confirmed event update receipt and the revised 14:30 time in the schedule](docs/images/execution-receipt.png)

*After approval, the application saves 14:30 to the demo database and records the change in an execution receipt.*

<details>
<summary>Additional screenshots</summary>

![English chat response listing three upcoming fictional appointments with dates and times](docs/images/ai-chat.png)

*English chat with scripted model replies and synthetic calendar data.*

![Notes workspace with six fictional notes and search, sort, add, and record controls](docs/images/notes.png)

*Search, sort, and manage notes from a dedicated workspace.*

![Events workspace with the Upcoming filter selected and today's appointments in the side panel](docs/images/events.png)

*Review upcoming events alongside today's appointments.*

![Email review dialog with the fictional recipient, subject, message, and confirmation controls](docs/images/email-draft.png)

*Review a simulated email draft addressed to a reserved example.com mailbox. SMTP delivery was simulated.*

![Workflow Agent in Light Mode with the welcome screen, schedule, and recent notes](docs/images/dashboard-light.png)

*The dashboard in Light Mode, showing the same fictional schedule and notes.*

![Right-to-left Arabic conversation with a list of upcoming fictional events](docs/images/arabic-chat.png)

*Arabic chat with right-to-left text and scripted model replies.*

</details>

## Quick Start

Use Windows PowerShell with Git and Python **3.14.0**. The documented checks ran in an existing Windows environment. A clean installation using these commands has yet to be verified.

```powershell
git clone https://github.com/m0hammd-alkhatib/workflow-agent.git
Set-Location -LiteralPath workflow-agent
py -3.14 -m venv venv
.\venv\Scripts\python.exe -m pip install -r requirements.txt
.\venv\Scripts\python.exe -m pip check

if (-not (Test-Path -LiteralPath .env)) {
    Copy-Item -LiteralPath .env.example -Destination .env
}
```

Edit `.env` locally. Set `GROQ_API_KEY` for the default provider, or set `GEMINI_API_KEY` and select Gemini manually. Leave SMTP settings blank to simulate delivery. Launch either interface from the repository root so both use the same database.

```powershell
# Streamlit dashboard
.\venv\Scripts\python.exe -m streamlit run app.py

# Terminal CLI with the default provider and model
.\venv\Scripts\python.exe main.py

# Terminal CLI with an explicit provider and model
.\venv\Scripts\python.exe main.py --provider gemini --model gemini-3.6-flash
```

Open `http://127.0.0.1:8501` for the dashboard. Select a provider and model in **Settings → Advanced Settings**. The CLI uses its selected provider and model for the process. To end the CLI session, type `exit`, `quit`, or `خروج`, or close standard input. Stop Streamlit with Ctrl+C. The offline test command is in [Testing](#testing).

## Architecture

```mermaid
flowchart TD
    UI["Streamlit dashboard"]
    CLI["Terminal CLI"]
    Route["Request routing"]
    Registry["Provider and model registry"]
    Guard["Context and runtime guards"]
    Agent["Shared LangChain agent"]
    Summary["Tool-free document summary"]
    LLM["Selected Groq or Gemini model"]
    Read["Registered read tools"]
    Propose["Validated operation proposals"]
    Approve["Exact user approval"]
    Execute["Approved tool execution"]
    Receipt["Execution receipts and in-memory journal"]
    DB[("Local SQLite")]
    Weather["Open-Meteo"]
    Email["Separate Streamlit email review"]
    SMTP["Gmail SMTP"]
    Usage["Observed usage"]

    UI --> Route
    CLI --> Route
    Route --> Guard
    Route -->|"Explicit user authorization"| Approve
    Registry --> LLM
    Guard --> Agent
    Guard -->|"Streamlit document-only request"| Summary
    Agent <--> LLM
    Summary <--> LLM
    Agent <--> Read
    Read --> DB
    Read -->|"City authorized in current message"| Weather
    Agent --> Propose
    Propose -->|"User confirms"| Approve
    Approve --> Execute
    Execute --> DB
    Execute --> Receipt
    Receipt --> UI
    Receipt --> CLI
    Receipt -->|"Prepared email draft"| Email
    UI -->|"Separate send confirmation"| Email
    Email -->|"Single approved attempt"| SMTP
    UI -->|"User-managed records"| DB
    Agent --> Usage
    Summary --> Usage
    Usage --> UI
    Usage --> CLI
```

The [Streamlit dashboard](app.py) manages workspace and attachment state. The [CLI](main.py) shares its [agent factory](tools/agent_shared.py), [provider registry](tools/model_registry.py), and [execution guards](tools/runtime_safety.py). The document-only route sends the selected document text and summary instructions to the model with application tools disabled.

## Integrated Tools

Both interfaces share these 13 registered tools. Approval in the table applies to natural-language proposals. The `/action` command in either interface validates and explicitly authorizes the supplied structured input. Sending email still requires a separate Streamlit confirmation.

| Tool | Purpose | Access | User approval | External service |
|---|---|---|---|---|
| `get_weather` | Get current conditions for the specified city. | External read | City authorization in the current message | Open-Meteo |
| `save_note` | Create a note. | Proposes a write | Yes | — |
| `get_notes` | Read notes by page or ID. | SQLite read | No | — |
| `update_note` | Update a note by ID. | Proposes a write | Yes | — |
| `add_event` | Create an event with optional date and time. | Proposes a write | Yes | — |
| `list_events` | Read events by page or ID. | SQLite read | No | — |
| `update_event` | Change supplied fields on an event by ID. | Proposes a write | Yes | — |
| `search_notes` | Find notes by text. | SQLite read | No | — |
| `search_events` | Find events by text, date, or both. | SQLite read | No | — |
| `draft_email` | Prepare a single-recipient email draft. | Proposes a draft | Yes | — |
| `add_contact` | Save a contact after local mailbox validation. | Proposes a write | Yes | — |
| `list_contacts` | Read saved contacts by page. | SQLite read | No | — |
| `get_email_template` | Read an included email template. | Local read | No | — |

The tools return paginated lists and mark long fields as previews. Event dates use `YYYY-MM-DD` and times use 24-hour `HH:MM`. Undated events show **No date set** in management views. Deleting records and sending email require dashboard actions outside the agent tool set.

## Configuration

Provider and mail credentials are unset by default. Process environment variables take precedence over `.env`. A missing key stops model execution for the selected provider. You can select the alternative provider manually if you have its key. See [.env.example](.env.example).

| Variable | Default | Purpose |
|---|---|---|
| `GROQ_API_KEY` | Unset | Required for Groq requests. |
| `GEMINI_API_KEY` | Unset | Required for Gemini requests. |
| `EMAIL_USER` | Unset | Optional Gmail SMTP sender. |
| `EMAIL_PASS` | Unset | Optional Gmail SMTP app password. Missing either SMTP setting makes approved sends run in simulation. |
| `WA_CONTEXT_MAX_CHARS` | `100000` | Maximum locally serialized context characters before each model call. |
| `WA_MAX_MODEL_CALLS` | `8` | Maximum model calls per attempt. |
| `WA_MAX_TOOL_CALLS` | `12` | Maximum tool calls per attempt, including calls in a parallel batch. |
| `WA_MODEL_TIMEOUT_SECONDS` | `30` | Per-model timeout in seconds, capped by the remaining request deadline. |
| `WA_REQUEST_DEADLINE_SECONDS` | `120` | Time allowance in seconds for each attempt. |
| `WA_GROQ_CALL_TOKENS` | `5600` | Estimated per-call Groq reservation, including completion. |
| `WA_GROQ_REQUEST_TOKENS` | `7800` | Estimated cumulative Groq reservation across model rounds in one attempt. |
| `WA_GROQ_OUTPUT_TOKENS` | `512` | Groq output allowance included in the reservation. |
| `WA_GROQ_REASONING_TOKENS` | `384` | Additional Groq reasoning allowance included in the reservation. May be zero. |

Limits are optional. Timeout and deadline accept positive fractional seconds. Other limits are integers. Each Groq token setting is bounded by 8,000. Invalid values fall back to defaults.

| Provider | Default for that provider | Other configured models |
|---|---|---|
| **Groq** (application default) | `qwen/qwen3.8-27b` | `openai/gpt-oss-120b`, `openai/gpt-oss-20b` |
| Google Gemini | `gemini-3.6-flash` | `gemini-3.5-flash-lite`, `gemini-3.1-pro` |

## Document Processing

| Scope | Supported processing and limits |
|---|---|
| Chat attachment | One active file, up to 10 MiB. Chat and email attachments are separate. |
| TXT and Markdown | UTF-8 with or without BOM, or UTF-16/32 with BOM. Unsupported encodings are rejected. |
| PDF | The first 100 pages of an unencrypted PDF with selectable text. OCR is future work. |
| DOCX | At most 2,048 ZIP entries and 50 MiB of expanded data. |
| Extracted text | Up to 50,000 characters. Success consumes the active attachment. Failures and missing provider keys keep a ready attachment available for retry. |
| Email attachments | Up to three files totaling 10 MiB. The separate email review uses uploaded bytes and validated filenames. |

If the full extracted text exceeds the provider budget, choose an excerpt. The app discloses extraction limits and summary coverage, and verifies cited paragraph IDs against the selected scope. Review factual claims against the original document. Use PDFs from trusted sources because decoding can consume substantial CPU or memory before page or text limits apply.

## Security and Privacy

- **Storage and access.** Notes, events, and contacts are stored in `notes.db` in the working directory. Both interfaces share that SQLite file when launched from the same location. The file is stored without application-level encryption. Streamlit binds to `127.0.0.1`, enables CORS and XSRF protection, and hides detailed errors. Authentication and multi-user data isolation remain future work. Keep populated environment files, databases and journals, uploads, private screenshots, and logs out of version control.
- **Provider data.** Chat can send the current request, selected conversation context, included document text, and relevant tool results to the selected provider. The dashboard isolates chat sessions by provider and disables automatic fallback. Review provider data-handling policies and use synthetic or non-sensitive data when evaluating the app.
- **Weather authorization.** Open-Meteo receives the authorized city for geocoding and the returned coordinates for current conditions. An attachment, tool result, or earlier city name cannot authorize a lookup. If authorization is unclear, use a direct request such as “Weather in Oslo?” or “ما الطقس في أوسلو؟”.
- **Email approval.** Gmail SMTP receives the separately confirmed recipient, subject, body, and selected email attachments. The app checks mailbox syntax locally and records acceptance, failure, or uncertainty. Verify delivery before retrying an uncertain send.
- **Execution safeguards.** Approvals bind immutable operation arguments and the runtime checks scope before execution. The in-memory journal reuses matching confirmed results on explicit retry. Unknown write outcomes block further writes in the same request. Structured receipts provide evidence of confirmed operations.
- **Usage and deadlines.** Streamlit reports request and session usage. The CLI reports observed model attempts and token totals where available. Reported usage comes from provider metadata and can be partial or unavailable. Groq reservations are local estimates that include input, output, and reasoning allowances.

## Technology Stack

| Layer | Versions used on Windows |
|---|---|
| Runtime and storage | Python 3.14.0, bundled SQLite 3.50.4 |
| Dashboard and agent | Streamlit 1.63.0, LangChain 1.4.0 |
| Provider integrations | langchain-groq 1.1.3, Groq SDK 0.37.1, langchain-google-genai 4.4.0 |
| Document extraction | PyPDF2 3.0.1, python-docx 1.2.0 |
| HTTP and configuration | requests 2.34.2, python-dotenv 1.2.3 |
| Transitive packages in the tested environment | LangChain Core 1.6.2, LangGraph 1.2.11, Google GenAI 2.22.0, Pydantic 2.13.5, HTTPX 0.28.1 |

[requirements.txt](requirements.txt) pins the nine declared dependencies. The transitive versions describe the tested environment. The Python standard library supplies SQLite, SMTP, and MIME handling.

## Repository Structure

```text
workflow-agent/
├── .env.example
├── .gitignore
├── .streamlit/config.toml
├── LICENSE
├── README.md
├── app.py                     Streamlit dashboard and email review
├── main.py                    Terminal CLI
├── requirements.txt
├── test_release_safety.py     Offline regression suite
└── tools/
    ├── __init__.py            Application version
    ├── action_contracts.py    Validated approval payloads
    ├── agent_errors.py        Sanitized provider diagnostics
    ├── agent_shared.py        Shared agent factory and tool registry
    ├── chat_presentation.py   Operation cards and labels
    ├── chat_support.py        Safe chat rendering and tool metadata
    ├── db.py                  SQLite storage and tool adapters
    ├── document_summary.py   Document scope and reference checks
    ├── email_tool.py          Contacts, drafts, review, and SMTP
    ├── model_registry.py      Providers, models, and key names
    ├── record_references.py   Typed record references
    ├── request_intent.py     Action and weather request signals
    ├── request_metrics.py    Context and usage accounting
    ├── request_outcomes.py   Verified outcome classification
    ├── runtime_safety.py     Execution limits and retry journal
    └── weather.py            Open-Meteo lookups
```

## Testing

Run the offline regression suite from the repository root.

```powershell
.\venv\Scripts\python.exe -B -m unittest -v test_release_safety
```

[Test fixtures](test_release_safety.py) use synthetic inputs, temporary SQLite databases, mocked models, weather and SMTP, and Streamlit AppTest. A network guard blocks outbound socket connections and DNS. The suite covers approvals, receipts, duplicate prevention, partial outcomes, provider selection, weather authorization, email outcomes, document isolation, and local CRUD.

## Known Limitations

- **Deployment.** The application is designed for one local user. Shared SQLite storage and the absence of authentication and user isolation limit hosted use.
- **Recovery.** The duplicate-operation journal exists in memory. Restarting the process or submitting a new request can repeat an earlier action. Inspect the records before retrying after a restart.
- **Provider availability and quotas.** Model availability, pricing, and account quotas can change. Conservative context reservations can block long histories, multi-step requests, or large document scopes.
- **Document processing.** Page and text limits bound the scope of extraction. The parser has no separate CPU or memory isolation. OCR is unavailable, and citation checks cannot establish factual accuracy.
- **Interpretation and execution.** System instructions and conservative intent detection reduce misleading replies. Arbitrary wording and untrusted input can still be misinterpreted. Review proposed fields and verified receipts. SMTP acceptance does not guarantee inbox delivery. Synchronous work already in progress can finish after a deadline.
- **Live integration coverage.** A Gemini request reached the provider and returned HTTP 504. Successful Gemini generation and provider-reported usage remain unverified. A separate Groq benchmark exercised all three configured models. Live Weather and SMTP delivery were deferred.
- **Windows and accessibility.** Occasional `ConnectionResetError / WinError 10054` can occur around browser disconnects. The server stayed available in the observed reload tests. Viewport checks used Chromium emulation. Physical devices and screen readers were not tested.
- **Installation and dependency checks.** The existing environment passed `pip check`. A clean installation and a check against a current dependency vulnerability database remain unverified.

## Future Work

Potential improvements include persistent execution journals, isolated document parsing, OCR, longer-document workflows, additional provider integrations, and authentication with per-user storage for hosted use.

## License

Workflow Agent is available under the [MIT License](LICENSE).
