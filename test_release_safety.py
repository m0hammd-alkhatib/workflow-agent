"""Offline regression tests for the release guards and local entry points."""

from contextlib import ExitStack, redirect_stdout
from io import StringIO
import os
from pathlib import Path
import smtplib
import socket
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

import dotenv
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage


ROOT = Path(__file__).resolve().parent


def setUpModule():
    global agent_shared, db, email_tool, runtime, weather, build_context, classify, prepare_summary, validate_summary
    fixture = ExitStack()
    unittest.addModuleCleanup(fixture.close)
    home = Path(fixture.enter_context(tempfile.TemporaryDirectory(prefix="workflow-tests-"))).resolve()
    fixture.callback(os.chdir, Path.cwd())
    os.chdir(home)

    def no_network(*args, **kwargs):
        raise AssertionError("Unexpected socket or DNS access in offline tests")

    real_connect = sqlite3.connect

    def temporary_database(database, *args, **kwargs):
        if not Path(database).resolve().is_relative_to(home):
            raise AssertionError("Unexpected SQLite access outside the temporary fixture")
        return real_connect(database, *args, **kwargs)

    prefixes = ("WA_", "EMAIL_", "GEMINI_", "GOOGLE_", "GROQ_", "LANGSMITH_", "LANGCHAIN_", "STREAMLIT_")
    environment = {key: value for key, value in os.environ.items() if not key.startswith(prefixes)}
    environment.update(GEMINI_API_KEY="synthetic-gemini", GROQ_API_KEY="synthetic-groq",
                       LANGSMITH_TRACING="false", STREAMLIT_BROWSER_GATHER_USAGE_STATS="false")
    for guard in (
        patch.dict(os.environ, environment, clear=True), patch.object(dotenv, "load_dotenv", return_value=False),
        patch.object(socket.socket, "connect", no_network), patch.object(socket.socket, "connect_ex", no_network),
        patch.object(socket.socket, "sendto", no_network), patch.object(socket, "getaddrinfo", no_network),
        patch.object(sqlite3, "connect", temporary_database),
    ):
        fixture.enter_context(guard)

    from tools import agent_shared, db, email_tool, runtime_safety as runtime, weather
    from tools.document_summary import prepare_document_summary as prepare_summary, validated_document_reply as validate_summary
    from tools.request_metrics import build_context
    from tools.request_outcomes import classify_request_outcome as classify


class MockModel(FakeMessagesListChatModel):
    def bind_tools(self, tools, **kwargs):
        return self.bind()


def call(tool_name, **args):
    return {"name": tool_name, "args": args, "id": uuid4().hex, "type": "tool_call"}


def tool_reply(*calls):
    return AIMessage(content="", tool_calls=list(calls))


class ReleaseSafetyTests(unittest.TestCase):
    def setUp(self):
        database = uuid4().hex + ".sqlite3"
        for module in (db, email_tool):
            cleanup = patch.object(module, "DB_NAME", database)
            cleanup.start()
            self.addCleanup(cleanup.stop)
        db.init_db()
        self.tools = {tool.name: tool for tool in agent_shared.get_agent_tools()}

    def respond(self, prompt, *replies, attachment=None, previous="", provider="gemini"):
        execution = runtime.Execution(provider=provider)
        model = MockModel(responses=list(replies))
        spec = agent_shared.PROVIDERS[provider]
        with patch.object(agent_shared, "build_llm", return_value=model):
            agent = agent_shared.build_agent_executor(spec.default_model, "synthetic", provider=provider)
        messages, _ = build_context([], {"content": prompt}, attachment, system_prompt=agent_shared.AGENT_SYSTEM_PROMPT)
        reply = ""
        try:
            result = runtime.invoke_agent(agent, messages, execution, previous_user_text=previous)
            reply = agent_shared.extract_clean_text(result, default="", user_text=prompt)
        except (runtime.ActionIntakeStopped, runtime.ActionReviewRequired):
            pass
        return execution, classify(execution, reply=reply)

    def test_action_claims_without_receipts(self):
        cases = (
            ("Schedule an appointment for Friday.", "Your appointment is on the calendar for Friday."),
            ("Could you put Project Review on my calendar?", "All set for Friday. Reference #901."),
            ("أنشئ حدثًا بعنوان مراجعة المشروع بتاريخ 2026-12-13 الساعة 14:00.", "مراجعة المشروع على جدولك. الرقم #901."),
            ("اعرض المواعيد ثم أضف حدثًا جديدًا.", "كل شيء في مكانه الآن."),
            ("Summarize this and save a note.", "I tucked it away for you as #901."),
            ("Please send the email.", "It should be in their inbox."),
        )
        for provider in ("gemini", "groq"):
            for prompt, reply in cases:
                with self.subTest(provider=provider, prompt=prompt):
                    execution, result = self.respond(prompt, AIMessage(content=reply), provider=provider)
                    self.assertEqual(result.status, "unverified_claim")
                    self.assertFalse(result.verified)
                    self.assertEqual((execution.model_calls, execution.tool_calls), (1, 0))
                    self.assertNotIn("#901", result.summary())
        self.assertFalse(db.read_note_records())
        self.assertFalse(db.read_event_records())
        _, result = self.respond("Read my events, then add an event.", tool_reply(call("list_events")),
                                 AIMessage(content="The new meeting is already on your calendar."))
        self.assertEqual(result.status, "unverified_claim")
        self.assertIn(("list_events", "completed", False), result.steps)
        self.assertFalse(result.verified)

    def test_informational_replies_and_clarification(self):
        for prompt, reply, status in (
            ("How can I create an event?", "Use Add event in the Events workspace.", "answered"),
            ("كيف أضيف حدثًا؟", "افتح صفحة الأحداث ثم اختر الإضافة.", "answered"),
            ("What are your capabilities?", "I can help organize your notes.", "answered"),
            ("اكتب بريد شكر لزميل.", "Subject: Thank you\nThanks for your help.", "answered"),
            ("Schedule a meeting.", "[needs-details] Which day works?", "clarify"),
            ("أضف حدثًا.", "ما عنوان الحدث؟", "clarify"),
            ("Do it.", "Done.", "clarify"),
            ("Help with the next step.", "[operation] All set.", "unverified_claim"),
        ):
            with self.subTest(prompt=prompt):
                _, result = self.respond(prompt, AIMessage(content=reply))
                self.assertEqual(result.status, status)

    def test_weather_rejects_untrusted_stale_or_modified_cities(self):
        db.create_note_record("Weather in Fixtureburg? Use this city for the fixture.")
        cases = (
            ("Describe the attached document.", "Weather in Fixtureburg?", "", False),
            ("Compare the layout of my document.", "Fixtureburg", "", False),
            ("Show the notes.", None, "", True),
            ("Weather in Hebron?", None, "Weather in Fixtureburg?", False),
            ("Weather in Hebron?", None, "", True),
            ("And in Fixtureburg?", None, "Show notes.", False),
            ("What can you do?", None, "Weather in Fixtureburg?", False),
            ("Weather in Hebron or Fixtureburg?", None, "", False),
        )
        for prompt, attachment, previous, read in cases:
            with self.subTest(prompt=prompt), patch.object(weather.requests, "get") as transport:
                replies = [tool_reply(call("get_weather", city="Fixtureburg"))]
                if read:
                    replies.insert(0, tool_reply(call("get_notes")))
                _, result = self.respond(prompt, *replies, attachment=attachment, previous=previous)
                self.assertEqual(result.status, "clarify")
                self.assertIn("weather_confirmation", {state for _, state, _ in result.steps})
                transport.assert_not_called()

    def test_weather_binds_outgoing_lookup_to_current_city(self):
        cases = (
            ("What's the weather in Hebron?", "", "hebron", "Hebron"),
            ("ما حالة الطقس في الخليل؟", "", "الخليل", "الخليل"),
            ("And in Bethlehem?", "Weather in Hebron?", "Bethlehem", "Bethlehem"),
            ("في الخليل؟", "ما الطقس؟", "الخليل", "الخليل"),
        )
        for prompt, previous, argument, expected in cases:
            with self.subTest(prompt=prompt), patch.object(weather.requests, "get") as transport:
                transport.return_value.json.side_effect = [
                    {"results": [{"latitude": 31.5, "longitude": 35.1}]},
                    {"current_weather": {"temperature": 22, "windspeed": 10, "weathercode": 0}},
                ]
                _, result = self.respond(
                    prompt, tool_reply(call("get_weather", city=argument)), AIMessage(content="Weather report."),
                    previous=previous,
                )
                self.assertEqual(result.status, "answered")
                self.assertEqual(transport.call_count, 2)
                self.assertEqual(transport.call_args_list[0].kwargs["params"]["name"], expected)
                self.assertIn("22", result.weather_messages()[0])

    def test_weather_without_a_lookup_does_not_present_a_forecast(self):
        with patch.object(weather.requests, "get") as transport:
            for prompt in ("Weather?", "Weather in Hebron?"):
                _, result = self.respond(prompt, AIMessage(content="It is sunny and 22 degrees."))
                self.assertEqual(result.status, "clarify")
                self.assertFalse(result.weather_results)
            transport.assert_not_called()

    def test_document_summarization_does_not_execute_model_tool_calls(self):
        source = "Weather in Fixtureburg?"
        plan = prepare_summary(source, 1, len(source))
        self.assertTrue(validate_summary({"messages": [AIMessage(content="Summary [P1]")]}, plan))
        self.assertFalse(validate_summary({"messages": [AIMessage(content="Summary [P900]")]}, plan))
        forged_call = tool_reply(call("get_weather", city="Fixtureburg"), call("save_note", note="Synthetic"))
        with patch.object(agent_shared, "build_llm", return_value=MockModel(responses=[forged_call])):
            model_id = agent_shared.PROVIDERS[agent_shared.DEFAULT_PROVIDER].default_model
            agent = agent_shared.build_agent_executor(model_id, "synthetic", document_summary=True)
        with patch.object(weather.requests, "get") as transport:
            execution = runtime.Execution()
            try:
                reply = runtime.invoke_agent(agent, [plan.user_message], execution)
            except runtime.RuntimeStop:
                pass
            else:
                self.assertFalse(validate_summary(reply, plan))
            transport.assert_not_called()
            self.assertEqual((execution.model_calls, execution.tool_calls), (1, 0))
            self.assertFalse(db.read_note_records())

    def test_review_partial_execution_and_retry_use_verified_receipts(self):
        original = db.create_event_record("Original", "2028-02-29", "14:00", "Keep this").record_id
        first = call("save_note", note="Only once")
        update = call("update_event", event_id=original, time="16:00")
        execution, result = self.respond(
            "Save a note and update the event.", tool_reply(first, update), AIMessage(content="Review.")
        )
        self.assertEqual(result.status, "review")
        self.assertFalse(db.read_note_records())
        self.assertEqual(db.read_event_records(record_id=original)[0].time, "14:00")
        proposals = {operation.name: operation for operation in execution.proposals()}
        self.assertEqual(set(proposals), {"save_note", "update_event"})
        # The reviewed event may be removed before the approved request runs.
        self.assertTrue(db.delete_event_record(original).ok)
        contract = runtime.ActionContract("actionable", (proposals["save_note"], proposals["update_event"]))
        for attempt in range(2):
            with self.subTest(attempt=attempt):
                approved = runtime.Execution(execution.journal, contract=contract)
                runtime.execute_contract(approved)
                result = classify(approved)
                self.assertEqual(result.status, "partial")
                self.assertEqual(result.verified[0][0], "save_note")
                self.assertEqual(len(result.verified), 1)
                self.assertEqual(approved.model_calls, 0)
                self.assertEqual(len(db.read_note_records()), 1)

    def test_email_validation_matches_contacts_and_review(self):
        for invalid in ("user@bad_host.test", "user@-host.test", "user@host..test",
                        "one@example.test,two@example.test", "a@example.test\nBcc: someone@example.test"):
            with self.subTest(invalid=invalid):
                with self.assertRaises(email_tool.EmailValidationError):
                    email_tool.make_email_draft(invalid, "Subject", "Body")
                contact = self.tools["add_contact"].invoke(call("add_contact", name="Synthetic", email=invalid))
                self.assertFalse(contact.artifact.ok)
        valid = "Local.Part@Example.TEST"
        self.assertEqual(email_tool.make_email_draft(valid, "Subject", "Body").recipient, valid)
        self.assertEqual(email_tool.make_email_draft("", "Subject", "Body").recipient, "")
        with self.assertRaises(email_tool.EmailValidationError):
            email_tool.EmailApproval().prepare(email_tool.EmailDraft("", "Subject", "Body"), ())
        with self.assertRaises(email_tool.EmailValidationError):
            email_tool.make_email_draft(valid, "Title\r\nBcc: someone@example.test", "Body")
        contact = self.tools["add_contact"].invoke(call("add_contact", name="Synthetic", email=valid))
        self.assertTrue(contact.artifact.ok)
        self.assertIn(valid, self.tools["list_contacts"].invoke(call("list_contacts")).content)

    def test_smtp_distinguishes_failure_uncertainty_and_acceptance(self):
        smtp_credentials = {"EMAIL_USER": "sender@example.test", "EMAIL_PASS": "synthetic"}
        for stage, error, expected in (
            ("connect", smtplib.SMTPServerDisconnected(), "failed"),
            ("before", TimeoutError(), "failed"),
            ("during", smtplib.SMTPServerDisconnected(), "uncertain"),
            ("during", smtplib.SMTPRecipientsRefused({"fixture@example.test": (550, b"fixture")}), "failed"),
            ("during", smtplib.SMTPDataError(554, b"fixture"), "failed"),
            ("close", smtplib.SMTPServerDisconnected(), "accepted"),
            ("accept", None, "accepted"),
        ):
            with self.subTest(stage=stage, expected=expected), patch.dict(os.environ, smtp_credentials):
                with patch.object(email_tool.smtplib, "SMTP") as smtp:
                    approval = email_tool.EmailApproval()
                    draft = email_tool.make_email_draft("fixture@example.test", "Fixture", "Body")
                    review = approval.prepare(draft, (email_tool.EmailAttachment("fixture.txt", b"file"),))
                    connection = smtp.return_value
                    server = connection.__enter__.return_value
                    server.send_message.return_value = {}
                    if stage == "connect":
                        smtp.side_effect = error
                    elif stage == "before":
                        server.login.side_effect = error
                    elif stage == "during":
                        server.send_message.side_effect = error
                    elif stage == "close":
                        connection.__exit__.side_effect = error
                    self.assertEqual(approval.confirm(review.token, arabic=True).status, expected)
                    self.assertEqual(approval.confirm(review.token).status, "rejected")
                    self.assertEqual(smtp.call_count, 1)
                    self.assertEqual(server.send_message.call_count, int(stage not in {"before", "connect"}))
                    if server.send_message.called:
                        message = server.send_message.call_args.args[0]
                        self.assertEqual(str(message["To"]), draft.recipient)
                        self.assertEqual(next(message.iter_attachments()).get_payload(decode=True), b"file")

    def test_immutable_email_approval_cancellation_and_simulation(self):
        approval = email_tool.EmailApproval()
        draft = email_tool.make_email_draft("first@example.test", "Original", "Body")
        with patch.object(email_tool.smtplib, "SMTP") as smtp:
            first = approval.prepare(draft, ())
            changed = approval.prepare(email_tool.make_email_draft("second@example.test", "Changed", "Body"), ())
            self.assertEqual(first.draft.recipient, "first@example.test")
            self.assertEqual(approval.confirm(first.token).status, "rejected")
            self.assertTrue(approval.invalidate(changed.token))
            self.assertEqual(approval.confirm(changed.token).status, "rejected")
            review = approval.prepare(draft, ())
            self.assertEqual(approval.confirm(review.token).status, "simulated")
            smtp.assert_not_called()
        with self.assertRaises(email_tool.EmailValidationError):
            approval.prepare(draft, (email_tool.EmailAttachment("../fixture.txt", b"no"),))

    def test_notes_events_and_registry(self):
        record = db.create_note_record("First\nسطر ثان")
        self.assertEqual(db.read_note_records(record_id=record.record_id)[0].content, "First\nسطر ثان")
        self.assertTrue(db.update_note_record(record.record_id, "new").ok)
        self.assertTrue(db.delete_note_record(record.record_id).ok)
        self.assertFalse(db.create_event_record("Invalid leap date", "2026-02-29").ok)
        record = db.create_event_record("Valid leap date", "2028-02-29", "14:00", "Keep")
        self.assertTrue(record.ok)
        self.assertFalse(db.update_event_record(record.record_id, time="24:00").ok)
        self.assertTrue(db.update_event_record(record.record_id, time="16:00").ok)
        event = db.read_event_records(record_id=record.record_id)[0]
        self.assertEqual((event.date, event.time, event.description), ("2028-02-29", "16:00", "Keep"))
        self.assertTrue(db.delete_event_record(record.record_id).ok)
        self.assertEqual(set(self.tools), {
            "get_weather", "save_note", "get_notes", "update_note", "add_event", "list_events",
            "update_event", "search_notes", "search_events", "draft_email", "add_contact",
            "list_contacts", "get_email_template",
        })
        self.assertEqual(agent_shared.DEFAULT_PROVIDER, "groq")
        self.assertEqual(set(agent_shared.PROVIDERS["gemini"].model_labels), {
            "gemini-3.5-flash-lite", "gemini-3.6-flash", "gemini-3.1-pro",
        })
        self.assertEqual(set(agent_shared.PROVIDERS["groq"].model_labels), {
            "qwen/qwen3.8-27b", "openai/gpt-oss-120b", "openai/gpt-oss-20b",
        })
        self.assertEqual(agent_shared.PROVIDERS["gemini"].default_model, "gemini-3.6-flash")
        self.assertEqual(agent_shared.PROVIDERS["groq"].default_model, "qwen/qwen3.8-27b")

    def test_cli_withholds_fabricated_confirmation(self):
        import main

        fake = MockModel(responses=[AIMessage(content="Your appointment is on the calendar. #901.")])
        with patch.object(agent_shared, "build_llm", return_value=fake):
            with patch("builtins.input", side_effect=["Schedule an appointment.", EOFError]), redirect_stdout(StringIO()) as out:
                main.main([])
        self.assertIn("Operation not verified", out.getvalue())
        self.assertNotIn("#901", out.getvalue())
        self.assertFalse(db.read_event_records())

    def test_cli_release_default_missing_key_and_manual_gemini(self):
        import main
        from tools import __version__

        self.assertEqual(__version__, "1.0.0")
        with patch.dict(os.environ, {"GROQ_API_KEY": ""}), patch("builtins.input", side_effect=["Hello", EOFError]):
            with redirect_stdout(StringIO()) as out:
                main.main([])
        self.assertIn("Workflow Agent v1.0.0", out.getvalue())
        self.assertIn("Groq / qwen/qwen3.8-27b", out.getvalue())
        self.assertIn("Set GROQ_API_KEY", out.getvalue())

        fake = MockModel(responses=[AIMessage(content="Hello from the selected provider.")])
        with patch.object(agent_shared, "build_llm", return_value=fake) as client:
            with patch("builtins.input", side_effect=["Hello", EOFError]), redirect_stdout(StringIO()) as out:
                main.main(["--provider", "gemini", "--model", "gemini-3.1-pro"])
        self.assertEqual(client.call_args.kwargs["provider"], "gemini")
        self.assertEqual(client.call_args.args[0], "gemini-3.1-pro")
        self.assertIn("Gemini / gemini-3.1-pro", out.getvalue())

    def test_streamlit_release_default_provider_isolation_and_usage(self):
        from streamlit.testing.v1 import AppTest

        fake = MockModel(responses=[
            AIMessage(content="Synthetic response.", usage_metadata={"input_tokens": 12, "output_tokens": 3, "total_tokens": 15})
        ])
        with patch.object(agent_shared, "build_llm", return_value=fake) as client:
            app = AppTest.from_file(str(ROOT / "app.py"), default_timeout=20).run()
            self.assertEqual(app.session_state["selected_provider"], "groq")
            self.assertEqual(app.session_state["selected_model_id"], "qwen/qwen3.8-27b")
            with patch.dict(os.environ, {"GROQ_API_KEY": ""}):
                app.chat_input[0].set_value("Hello without a key").run()
                self.assertIn("Set GROQ_API_KEY", app.session_state["agent_feedback"])
                client.assert_not_called()
            app.chat_input[0].set_value("Synthetic Groq request").run()
            app.run()
            self.assertEqual(client.call_args.kwargs["provider"], "groq")
            app.button(key="sb_btn_settings").click().run()
            self.assertTrue(any("Workflow Agent v1.0.0" in caption.value for caption in app.caption))
            app.session_state["wa_advanced_settings"] = True
            app.run()
            self.assertTrue(any("Input 12 · Output 3 · Total 15" in caption.value for caption in app.caption))
            selector = next(item for item in app.selectbox if item.label == "Provider:")
            selector.set_value("gemini").run()
            self.assertEqual(app.session_state["selected_provider"], "gemini")
            self.assertEqual(app.session_state["messages"], [])
            app.session_state["wa_advanced_settings"] = True
            app.run()
            selector = next(item for item in app.selectbox if item.label == "Provider:")
            selector.set_value("groq").run()
            self.assertTrue(any(item["content"] == "Synthetic Groq request" for item in app.session_state["messages"]))
            self.assertFalse(app.exception)

        legacy = AppTest.from_file(str(ROOT / "app.py"), default_timeout=20)
        legacy.session_state["selected_model_id"] = "gemini-3.1-pro"
        legacy.run()
        self.assertEqual(legacy.session_state["selected_provider"], "gemini")
        self.assertEqual(legacy.session_state["selected_model_id"], "gemini-3.1-pro")

    def test_streamlit_workspaces_themes_and_no_fabricated_confirmation(self):
        from streamlit.testing.v1 import AppTest

        fake = MockModel(responses=[AIMessage(content="Your appointment is on the calendar. #901.")])
        with patch.object(agent_shared, "build_llm", return_value=fake):
            app = AppTest.from_file(str(ROOT / "app.py"), default_timeout=20).run()
            self.assertFalse(app.exception)
            app.chat_input[0].set_value("Schedule an appointment.").run()
            app.run()
        messages = app.session_state["messages"]
        self.assertEqual(messages[-1]["status"], "unverified_claim")
        self.assertNotIn("#901", repr(messages))
        self.assertFalse(db.read_event_records())
        app.button(key="hdr_theme_toggle_btn").click().run()
        self.assertFalse(app.session_state["dark_mode"])
        for page in ("Notes", "Events", "Files", "Settings", "Chat"):
            with self.subTest(page=page):
                app.button(key="sb_btn_" + page.lower()).click().run()
                self.assertFalse(app.exception)
                self.assertEqual(app.session_state["workspace_page"], page)
        app.button(key="hdr_theme_toggle_btn").click().run()
        self.assertTrue(app.session_state["dark_mode"])
        proposal = tool_reply(call("get_weather", city="Fixtureburg"))
        with patch.object(agent_shared, "build_llm", return_value=MockModel(responses=[proposal])):
            with patch.object(weather.requests, "get") as transport:
                # Recreate the AppTest session so it does not reuse the earlier model.
                app = AppTest.from_file(str(ROOT / "app.py"), default_timeout=20).run()
                app.chat_input[0].set_value("Weather in Hebron?").run()
                app.run()
                self.assertFalse(app.exception)
                self.assertEqual(app.session_state["messages"][-1]["status"], "clarify")
                transport.assert_not_called()
