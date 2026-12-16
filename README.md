# Workflow Agent

**AI-Powered Workflow Assistant · 1.0.0**

Workflow Agent gives independent professionals and small-office administrators one place to manage notes, schedules, contacts, document summaries, and email drafts. Use the Streamlit workspace or the terminal CLI to ask questions and review proposed changes. The application runs locally for one user and stores administrative records in SQLite. Chat uses the selected AI provider over the network.

Groq with `qwen/qwen3.8-27b` is the default. Google Gemini is available as an alternative. The model registry contains six model IDs. Availability, pricing, and account quotas can change.

## What you can do

- **Manage records.** Add, search, edit, and confirm deletions in Notes and Events. Use Chat or the CLI to work with notes, events, and contacts. The daily dashboard shows upcoming events, recent notes, and the current attachment.
- **Work with documents.** Attach a PDF, DOCX, TXT, or Markdown file for questions or a document-only summary. Choose an excerpt when the full extracted text exceeds the selected provider's budget.
- **Review changes before execution.** Ordinary chat can propose operations. Approving a proposal executes its exact reviewed fields. Execution receipts distinguish confirmed changes from partial, failed, or uncertain outcomes.
- **Draft email and check weather.** Review the exact email and separately selected attachments before sending. Request current weather for a city you specify.
- **Work in Arabic or English.** The responsive dashboard supports right-to-left and left-to-right text, Markdown, and dark and light themes.
- **Track model usage.** View model attempts, reported tokens, and local Groq reservations. Runtime guards limit context, model and tool calls, and request duration.

## Quick start on Windows

Use PowerShell with Python **3.14.0**, the version used for local verification. The published repository URL is supplied separately.

~~~powershell
$RepositoryUrl = '<PUBLIC_REPOSITORY_URL>'
git clone -- $RepositoryUrl workflow-agent
Set-Location -LiteralPath workflow-agent
py -3.14 -m venv venv
.\venv\Scripts\python.exe -m pip install -r requirements.txt
.\venv\Scripts\python.exe -m pip check

if (-not (Test-Path -LiteralPath .env)) {
    Copy-Item -LiteralPath .env.example -Destination .env
}
~~~

Edit `.env` locally. Set `GROQ_API_KEY` for the default provider or set `GEMINI_API_KEY` and select Gemini manually. Leave both SMTP fields blank to simulate mail delivery. Run the commands from the repository root so both interfaces use the same database.

~~~powershell
# Streamlit dashboard
.\venv\Scripts\python.exe -m streamlit run app.py

# CLI with the default provider and model
.\venv\Scripts\python.exe main.py

# CLI with an explicit provider and model
.\venv\Scripts\python.exe main.py --provider gemini --model gemini-3.6-flash
~~~

Open `http://127.0.0.1:8501` for Streamlit. Use **Settings → Advanced Settings** to select a provider and model. The CLI fixes the selection for that process. Type `exit`, `quit`, or `خروج` to leave the CLI, or close standard input. Stop Streamlit with Ctrl+C.

### Configuration

Credentials default to unset. Process environment variables take precedence over `.env`. A missing key stops model execution for the selected provider. Select the other provider manually if you have its key.

| Variable | Default | Purpose |
|---|---|---|
| `GROQ_API_KEY` | Unset | Required for Groq model requests. |
| `GEMINI_API_KEY` | Unset | Required for Gemini model requests. |
| `EMAIL_USER` | Unset | Optional Gmail SMTP sender address. |
| `EMAIL_PASS` | Unset | Optional Gmail SMTP app password. If either mail setting is missing, approved sends run in simulation. |
| `WA_CONTEXT_MAX_CHARS` | `100000` | Maximum locally serialized context characters before each model call. |
| `WA_MAX_MODEL_CALLS` | `8` | Maximum model calls per attempt. |
| `WA_MAX_TOOL_CALLS` | `12` | Maximum tool calls per attempt, including calls in a parallel batch. |
| `WA_MODEL_TIMEOUT_SECONDS` | `30` | Per-model timeout in seconds, capped by the remaining request deadline. |
| `WA_REQUEST_DEADLINE_SECONDS` | `120` | Time allowance in seconds for each attempt. |
| `WA_GROQ_CALL_TOKENS` | `5600` | Estimated per-call Groq reservation, including completion. |
| `WA_GROQ_REQUEST_TOKENS` | `7800` | Estimated cumulative Groq reservation across model rounds in one attempt. |
| `WA_GROQ_OUTPUT_TOKENS` | `512` | Groq output allowance included in the reservation. |
| `WA_GROQ_REASONING_TOKENS` | `384` | Additional Groq reasoning allowance included in the reservation. May be zero. |

Limits are optional. Timeout and deadline accept positive fractional seconds. Other limits are integers. Each Groq token setting is bounded by 8,000. Invalid values fall back to defaults. See [.env.example](.env.example).

| Provider | Default model for that provider | Other configured models |
|---|---|---|
| Groq | `qwen/qwen3.8-27b` | `openai/gpt-oss-120b`, `openai/gpt-oss-20b` |
| Gemini | `gemini-3.6-flash` | `gemini-3.5-flash-lite`, `gemini-3.1-pro` |

## Architecture

~~~mermaid
flowchart LR
    UI["Streamlit dashboard"]
    CLI["CLI"]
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
    Route -->|"User-authorized operations"| Approve
    Registry --> LLM
    Guard --> Agent
    Guard -->|"Document-only path"| Summary
    Agent <--> LLM
    Summary <--> LLM
    Agent <--> Read
    Read --> DB
    Read -->|"City authorized in current message"| Weather
    Agent --> Propose
    Propose -->|"User selects confirm"| Approve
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
~~~

The [Streamlit dashboard](app.py) owns workspace and attachment state. The [CLI](main.py) uses the same [agent factory](tools/agent_shared.py), [provider registry](tools/model_registry.py), and [execution guards](tools/runtime_safety.py). The tool-free Streamlit summary path gives the model only the selected document scope and summary instructions. It does not run application tools. Some lines in the diagram represent local UI actions. They do not imply hosted authentication or access control.

### Registered tools

“Approve” refers to natural-language proposals. The explicit CLI `/action` command authorizes the exact structured input without a separate model proposal. The Streamlit structured command uses the same validation. Neither command authorizes SMTP sending.

| Tool | Purpose | Access | User approval | External service contacted by tool |
|---|---|---|---|---|
| `get_weather` | Get current conditions for the specified city. | External read | City authorization in the current user message | Open-Meteo |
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

The language model cannot delete records or send email. Notes and Events deletion uses a second confirmation in the dashboard. Agent list results are paginated and long fields are marked as previews. Event dates use `YYYY-MM-DD`, times use 24-hour `HH:MM`, and undated events display **No date set** in management views.

### Demonstration walkthrough

| View | Synthetic example |
|---|---|
| Chat | Ask what the assistant can do, then ask to list sample events in Arabic or English. |
| Notes | Add and search for a note named “Demo handover”. |
| Events | Add a dated “Fixture review” and compare it with an undated entry. |
| Document summarization | Attach a fictional project brief in Markdown and request a summary. Compare the coverage label with an explicit excerpt. |
| Operation approval | Ask to update a sample event, inspect the proposed fields, approve once, and check the execution receipt. |

### Documents and attachments

| Scope | Supported processing |
|---|---|
| Chat | One active attachment, up to 10 MiB. Chat attachments and mail attachments are separate. |
| TXT or Markdown | UTF-8, including a BOM, or UTF-16/32 with a BOM. Unsupported encodings are rejected. |
| PDF | Up to 100 pages. Scanned PDFs without selectable text and encrypted PDFs are unsupported. OCR is unavailable. |
| DOCX | Up to 2,048 ZIP entries and 50 MiB of expanded data. |
| Extracted text | Up to 50,000 characters. A successful request consumes the attachment. Failed requests and missing keys leave a ready attachment available for retry. |
| Email | Up to three files totaling 10 MiB from the separate review dialog. The attachment payload consists of uploaded bytes and validated filenames. |

The app discloses extraction limits and whether a summary covers all extracted text or an excerpt. It verifies cited paragraph IDs against the chosen scope. Check the claims against the original source. Use PDFs from trusted sources because decoding can use substantial CPU or memory before the page and text limits apply.

## Security and privacy

- **Local data.** Notes, events, and contacts are stored in `notes.db` in the working directory. The CLI and dashboard use that same SQLite file when launched from the same location. The app binds to `127.0.0.1` with CORS and XSRF protection enabled and hides detailed Streamlit errors. The SQLite file is not encrypted by the application.
- **AI providers.** Chat can send your request, selected conversation context, included document text, and relevant tool results to the selected provider. Chat sessions are isolated by provider in the dashboard, and runtime fallback is disabled. A local dashboard still uses online inference. Review provider data-handling policies and use synthetic or non-sensitive data when evaluating the app.
- **Weather.** The approved city goes to Open-Meteo for geocoding, and returned coordinates are sent for current conditions. Attachments, tool results, and earlier city names cannot authorize a lookup. If authorization is unclear, use a direct request such as “Weather in Hebron?” or “ما الطقس في الخليل؟”.
- **Email.** Only the separately confirmed recipient, subject, body, and selected email attachments are submitted through Gmail SMTP. The app validates mailbox syntax locally and records SMTP acceptance, failure, or an uncertain outcome. Acceptance does not guarantee inbox delivery. Check sent mail or verify with the recipient before retrying an uncertain send.
- **Approvals and receipts.** The runtime binds confirmation to immutable operation arguments, checks the scope before executing, and bases confirmation on structured receipts. The in-memory journal reuses matching confirmed results during an explicit retry. Unknown write outcomes block further writes in that request. System instructions and conservative intent detection reduce misleading replies. They cannot guarantee correct interpretation of arbitrary language or all untrusted input.
- **Usage and deadlines.** Streamlit shows per-request and session usage, and the CLI shows observed model attempts and reported token totals when available. Reported usage comes from provider metadata. Groq reservations are local estimates that account for input, output, and reasoning allowances. Metadata can be partial or unavailable. A synchronous operation already in progress can finish after its deadline.

Keep populated environment files, databases and journals, uploads, private screenshots, and logs out of version control. The application has no authentication or multi-user data isolation. Use it as a local single-user workspace.

## Technology stack

| Component | Version used on Windows |
|---|---|
| Python, bundled SQLite | 3.14.0, 3.50.4 |
| Web dashboard and agent | Streamlit 1.63.0, LangChain 1.4.0 |
| Provider integrations | langchain-groq 1.1.3, Groq SDK 0.37.1, langchain-google-genai 4.4.0 |
| Documents | PyPDF2 3.0.1, python-docx 1.2.0 |
| HTTP and configuration | requests 2.34.2, python-dotenv 1.2.3 |
| Transitive packages in the tested environment | LangChain Core 1.6.2, LangGraph 1.2.11, Google GenAI 2.22.0, Pydantic 2.13.5, HTTPX 0.28.1 |

[requirements.txt](requirements.txt) pins the nine declared dependencies. Some application modules import packages resolved through those dependencies. The standard library supplies SQLite, SMTP, and MIME handling. The transitive versions listed here describe the tested installation.

### Repository layout

~~~text
workflow-agent/
├── .env.example
├── .gitignore
├── .streamlit/config.toml
├── LICENSE
├── README.md
├── app.py
├── main.py
├── requirements.txt
├── test_release_safety.py
└── tools/
    ├── __init__.py                 Application version
    ├── action_contracts.py         Validated approval payloads
    ├── agent_errors.py             Sanitized provider diagnostics
    ├── agent_shared.py             Agent factory and tool registry
    ├── chat_presentation.py        Operation cards and labels
    ├── chat_support.py             Safe chat rendering and tool metadata
    ├── db.py                       SQLite storage and tool adapters
    ├── document_summary.py         Document scope and reference checks
    ├── email_tool.py               Contacts, drafts, review, and SMTP
    ├── model_registry.py           Providers, models, and key names
    ├── record_references.py        Typed record references
    ├── request_intent.py           Action and weather request signals
    ├── request_metrics.py          Context and usage accounting
    ├── request_outcomes.py         Verified outcome classification
    ├── runtime_safety.py           Execution limits and retry journal
    └── weather.py                  Open-Meteo lookups
~~~

## Testing

Run the offline regression suite from the repository root:

~~~powershell
.\venv\Scripts\python.exe -B -m unittest -v test_release_safety
~~~

The suite uses synthetic inputs, temporary SQLite databases, mocked models, weather and SMTP, and Streamlit AppTest. A network guard blocks outbound socket connections and DNS. The tests cover approval, receipts, duplicate prevention, partial outcomes, provider selection, weather authorization, email outcomes, document isolation, and local CRUD.

Prior live testing reached Gemini and returned HTTP 504. Successful Gemini generation and provider-reported usage remain unverified. A separate Groq benchmark exercised all three configured models. Live Weather and SMTP delivery were deferred. Browser viewport checks used Chromium emulation. Physical devices and screen readers were not tested.

## Known limitations

- The application is for one local user. Shared SQLite storage, local configuration, and absence of authentication keep it out of scope for public multi-user deployment.
- Duplicate prevention is in memory. Restarting the process or submitting a new request can repeat an earlier operation. Check the existing records before retrying after a restart.
- Provider availability, pricing, and quotas can change. Conservative local reservations can block long histories, multi-step requests, or large document scopes.
- Excerpt selection, page limits, and text limits bound the document scope. They do not isolate parser CPU or memory, provide OCR, or guarantee factual summary accuracy.
- Natural-language interpretation is limited. Inspect proposed actions and verify their receipts. SMTP acceptance is distinct from final inbox delivery. In-progress synchronous work can complete after a deadline.
- Occasional Windows `ConnectionResetError / WinError 10054` can occur around browser disconnects. The server remained available in the observed reload tests.
- The installed environment passes `pip check`. A clean installation and a check against a current dependency vulnerability database have not been verified.

### Future work

Authentication and per-user storage for hosting, persistent execution journals, isolated document parsing, OCR, longer-document workflows, and additional provider integrations are possible future improvements.

## License

Workflow Agent is available under the [MIT License](LICENSE).
