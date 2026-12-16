import logging
import os
import re
import smtplib
import sqlite3
import ssl
from contextlib import closing
from dataclasses import dataclass
from email.errors import HeaderParseError
from email.headerregistry import Address
from email.message import EmailMessage
from ipaddress import IPv4Address, IPv6Address
from threading import Lock
from uuid import uuid4

from langchain.tools import tool
from langchain_core.messages import ToolMessage

from tools.chat_support import ToolOutcome, tool_result
from tools.db import DB_NAME, ToolPage, tool_page_params, tool_page_result, tool_preview_sql

logger = logging.getLogger(__name__)
MAX_EMAIL_ATTACHMENT_BYTES = 10 * 1024 * 1024
MAX_EMAIL_ATTACHMENTS = 3

# Email templates for common use cases
EMAIL_TEMPLATES = {
    "meeting": "الموضوع: تأكيد اجتماع\n\nمرحباً، هذا بريد لتأكيد الاجتماع المقرر. يرجى تأكيد الحضور.",
    "reminder": "الموضوع: تذكير بموعد قادم\n\nهذا بريد لتذكيرك بموعدك القادم. نرجو عدم تفويت الموعد.",
    "thank_you": "الموضوع: شكر وتقدير\n\nنشكرك على وقتك ومساعدتك. نتطلع إلى العمل معك مرة أخرى.",
    "default": "الموضوع: رسالة جديدة\n\nهذه رسالة من المساعد الإداري الذكي."
}

@dataclass(frozen=True)
class EmailDraft:
    recipient: str
    subject: str
    body: str


@dataclass(frozen=True)
class EmailAttachment:
    name: str
    data: bytes


@dataclass(frozen=True)
class EmailReview:
    token: str
    draft: EmailDraft
    attachments: tuple[EmailAttachment, ...]


@dataclass(frozen=True)
class DeliveryResult:
    status: str
    message: str


class EmailValidationError(ValueError):
    """A safe, actionable email validation error."""


_DELIVERY_MESSAGES = {
    "accepted": (
        "The SMTP server accepted the message. Final inbox delivery is unverified.",
        "قبل خادم البريد الرسالة. لم يُتحقّق من وصولها إلى صندوق المستلم.",
    ),
    "failed": (
        "The SMTP server did not accept the message. Check the recipient and mail settings before trying again.",
        "لم يقبل خادم البريد الرسالة. تحقّق من عنوان المستلم وإعدادات البريد قبل المحاولة مجددًا.",
    ),
    "uncertain": (
        "Email acceptance could not be verified. Check your sent mail or verify with the recipient before sending again.",
        "تعذّر التحقّق من قبول الرسالة. راجع البريد المرسل أو تحقّق مع المستلم قبل إعادة الإرسال.",
    ),
    "simulated": (
        "Simulation complete. SMTP is not configured and no email was sent.",
        "اكتملت المحاكاة. إعدادات SMTP غير متوفرة ولم يُرسل أي بريد.",
    ),
    "rejected": (
        "This review has expired or was already submitted.",
        "انتهت صلاحية هذه المراجعة أو سبق تأكيدها.",
    ),
}


def _delivery_result(status, arabic):
    return DeliveryResult(status, _DELIVERY_MESSAGES[status][arabic])


def make_email_draft(recipient, subject, body, *, require_recipient=False):
    if any(not char.isprintable() for char in recipient + subject):
        raise EmailValidationError("The recipient and subject must each fit on one line.")
    recipient = recipient.strip()
    if not subject.strip() or not body.strip():
        raise EmailValidationError("Enter a subject and message.")
    if require_recipient and not recipient:
        raise EmailValidationError("Enter the recipient's email address before sending.")
    if len(recipient) > 254 or len(subject) > 200 or len(body) > 50000:
        raise EmailValidationError("The email address, subject or message exceeds its length limit.")
    if recipient:
        try:
            recipient = validate_mailbox(recipient)
        except (ValueError, HeaderParseError):
            raise EmailValidationError("Enter one valid recipient email address.") from None
    return EmailDraft(recipient, subject, body)


_ADDRESS_TEXT = re.compile(r"(?<![\w@.])[\w.!#$%&'*+/=?^_`{|}~-]+@[\w-]+(?:\.[\w-]+)+(?![\w@])")
_CLAIM_TEXT = {
    "attachment": re.compile(
        r"\b(?:attached (?:is|are|you|the|my)|(?:have |has been |is |are )attached|please find .{0,60}attached|see (?:the )?attached|enclosed (?:is|are))\b"
        r"|(?:أرفقت|ارفقت|مرفق\s+(?:لك|مع|الملف|التقرير)|(?:تم|جرى)\s+إرفاق|تجد(?:ون)?\s+.{0,30}مرفق|مرفقات\s+هذا)", re.I,
    ),
    "submission": re.compile(r"\b(?:submitted|was sent|has been sent|was delivered)\b|(?:تم|جرى)\s+(?:تسليم|تقديم|إرسال)", re.I),
    "review": re.compile(
        r"\b(?:reviewed|approved|signed off)\b|(?:تم\s+)?(?:مراجعة|اعتماد|الموافقة على).{0,35}(?:المشرف|الدكتور)"
        r"|(?:راجع|اعتمد|وافق)\s+(?:المشرف|الدكتور)", re.I,
    ),
}
_EMAIL_HEADER = re.compile(r"^\s*\*{0,2}(subject|to|recipient|الموضوع|إلى|الى|المستلم)\*{0,2}\s*:\s*\*{0,2}\s*(.*)$", re.I)


def ground_model_draft(args, user_text):
    """Keep addresses grounded in the user's input and flag common unsupported claims."""
    allowed = {match.group().casefold() for match in _ADDRESS_TEXT.finditer(user_text)}
    arabic = bool(re.search(r"[\u0600-\u06ff]", user_text))
    placeholders = {
        "attachment": ("[Add an attachment note after selecting the files]", "［أضف وصف المرفقات بعد اختيار الملفات］"),
        "submission": ("[Confirm submission details]", "［أكّد تفاصيل التسليم］"),
        "review": ("[Confirm review details]", "［أكّد تفاصيل المراجعة］"),
    }

    def grounded_text(text):
        text = _ADDRESS_TEXT.sub(
            lambda match: match.group() if match.group().casefold() in allowed else
            ("［عنوان بريد مطلوب］" if arabic else "[Email address needed]"),
            text,
        )
        parts = re.split(r"(?<=[.!?؟])(?=\s)|(?<=\n)", text)
        for index, part in enumerate(parts):
            if part.rstrip().endswith(("?", "؟")):
                continue
            for key, pattern in _CLAIM_TEXT.items():
                if pattern.search(part) and (key == "attachment" or part.strip() not in user_text):
                    leading = part[:len(part) - len(part.lstrip())]
                    trailing = part[len(part.rstrip()):]
                    parts[index] = leading + placeholders[key][arabic] + trailing
                    break
        return "".join(parts)

    recipient = args.get("to_email", "").strip()
    return {
        "to_email": recipient if recipient.casefold() in allowed else "",
        "subject": grounded_text(args["subject"]),
        "body": grounded_text(args["body"]),
    }


def ground_composed_reply(text, user_text):
    """Recognize email headers in a text-only reply without treating it as an app draft."""
    lines = text.splitlines(keepends=True)
    headers = {}
    for index, line in enumerate(lines):
        if match := _EMAIL_HEADER.fullmatch(line.rstrip("\r\n")):
            label = match[1].casefold()
            kind = "subject" if label in {"subject", "الموضوع"} else "to_email"
            headers.setdefault(kind, (index, match[1], match[2].rstrip("* ")))
    if "subject" not in headers:
        return text
    body = "".join(line for index, line in enumerate(lines) if index not in {row[0] for row in headers.values()})
    draft = ground_model_draft({
        "to_email": headers.get("to_email", (0, "", ""))[2], "subject": headers["subject"][2], "body": body,
    }, user_text)
    rendered = []
    for key, (_, label, _) in sorted(headers.items(), key=lambda item: item[1][0]):
        value = draft[key]
        if key == "to_email" and not value:
            value = "［عنوان المستلم مطلوب］" if label in {"إلى", "الى", "المستلم"} else "[Recipient needed]"
        rendered.append(f"{label}: {value}")
    return "\n".join(rendered) + "\n" + draft["body"]


@tool(response_format="content_and_artifact")
def draft_email(subject: str, body: str, to_email: str = "") -> tuple[str, EmailDraft | None]:
    """Compose an app draft. Leave unknown recipients blank; only use provided facts. No files are attached here."""
    try:
        draft = make_email_draft(to_email, subject, body)
    except EmailValidationError as error:
        return str(error), None
    return "Email draft prepared. It needs explicit confirmation in the Workflow Agent UI.", draft


def extract_email_draft(response):
    """Accept draft artifacts only from the registered tool's actual ToolMessage."""
    if isinstance(response, dict):
        for message in reversed(response.get("messages") or []):
            if isinstance(message, ToolMessage) and message.name == "draft_email":
                if isinstance(message.artifact, EmailDraft):
                    return message.artifact
    return None


def _validate_attachments(attachments):
    if len(attachments) > MAX_EMAIL_ATTACHMENTS:
        raise EmailValidationError(f"Select up to {MAX_EMAIL_ATTACHMENTS} email attachments.")
    for attachment in attachments:
        if not isinstance(attachment, EmailAttachment) or type(attachment.data) is not bytes:
            raise EmailValidationError("Email attachments must be uploaded in the review dialog.")
        name = attachment.name
        if (
            not name or len(name) > 255 or name in {".", ".."} or any(char in name for char in "/\\:")
            or any(ord(char) < 32 or ord(char) == 127 for char in name)
        ):
            raise EmailValidationError("Use a valid attachment filename without path separators.")
    if sum(len(attachment.data) for attachment in attachments) > MAX_EMAIL_ATTACHMENT_BYTES:
        raise EmailValidationError("Email attachments must total 10 MB or less.")


class EmailApproval:
    """One session's immutable review, consumed before a single delivery attempt."""

    def __init__(self):
        self.review = None
        self._in_flight = False
        self._lock = Lock()

    def prepare(self, draft, attachments):
        draft = make_email_draft(draft.recipient, draft.subject, draft.body, require_recipient=True)
        attachments = tuple(attachments)
        _validate_attachments(attachments)
        if re.search(r"\[(?:Add an attachment note|Confirm (?:submission|review)|Email address needed|Recipient needed)"
                     r"|［(?:أضف وصف|أكّد تفاصيل|عنوان بريد مطلوب|عنوان المستلم مطلوب)", draft.subject + "\n" + draft.body):
            raise EmailValidationError("Resolve the draft placeholders before sending.")
        if not attachments and _CLAIM_TEXT["attachment"].search(draft.subject + "\n" + draft.body):
            raise EmailValidationError("Select the files mentioned in the draft or remove the attachment claim.")
        with self._lock:
            if self._in_flight:
                raise EmailValidationError("Wait for the current delivery attempt to finish.")
            self.review = EmailReview(uuid4().hex, draft, attachments)
            return self.review

    def invalidate(self, token=None):
        with self._lock:
            if self._in_flight or (token is not None and (self.review is None or self.review.token != token)):
                return False
            self.review = None
            return True

    def confirm(self, token, *, arabic=False):
        with self._lock:
            if self._in_flight or self.review is None or self.review.token != token:
                return _delivery_result("rejected", arabic)
            review = self.review
            self.review = None
            self._in_flight = True
        try:
            return _deliver_email(review, arabic=arabic)
        finally:
            with self._lock:
                self._in_flight = False


def _deliver_email(review, *, arabic=False):
    sender = os.getenv("EMAIL_USER")
    password = os.getenv("EMAIL_PASS")
    if not sender or not password:
        return _delivery_result("simulated", arabic)

    phase = "before_submission"
    status = "failed"
    try:
        recipient = validate_mailbox(review.draft.recipient)
        message = EmailMessage()
        message["From"] = sender
        message["To"] = recipient
        message["Subject"] = review.draft.subject
        message.set_content(review.draft.body)
        for attachment in review.attachments:
            message.add_attachment(attachment.data, "application", "octet-stream", filename=attachment.name)
        with smtplib.SMTP("smtp.gmail.com", 587, timeout=15) as server:
            server.starttls(context=ssl.create_default_context())
            server.login(sender, password)
            phase = "submitting"
            refused = server.send_message(message, from_addr=sender, to_addrs=[recipient])
            status = "failed" if refused else "accepted"
            phase = "closing"
    except (smtplib.SMTPSenderRefused, smtplib.SMTPRecipientsRefused,
            smtplib.SMTPDataError, smtplib.SMTPNotSupportedError) as error:
        # For one recipient these explicit SMTP replies establish rejection.
        logger.warning("SMTP returned a rejection phase=%s type=%s", phase, type(error).__name__)
    except Exception as error:
        if phase == "submitting":
            status = "uncertain"
        logger.warning("SMTP attempt ended phase=%s outcome=%s type=%s", phase, status, type(error).__name__)
    return _delivery_result(status, arabic)


def validate_mailbox(email):
    if not email.isprintable():
        raise ValueError
    email = email.strip()
    if len(email) > 254:
        raise ValueError
    address = Address(addr_spec=email)
    local, _, domain = email.rpartition("@")
    if not address.username or not domain or address.domain != domain:
        raise ValueError
    if local != address.addr_spec.rsplit("@", 1)[0] and not (local.startswith('"') and local.endswith('"')):
        raise ValueError

    if domain.startswith("[") and domain.endswith("]"):
        literal = domain[1:-1]
        if literal.lower().startswith("ipv6:") and "%" not in literal:
            IPv6Address(literal[5:])
        else:
            IPv4Address(literal)
    else:
        labels = domain.encode("idna").decode("ascii").split(".")
        if any(not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", label) for label in labels):
            raise ValueError
        domain = ".".join(labels)

    mailbox = Address(username=address.username, domain=domain).addr_spec
    if len(mailbox.rsplit("@", 1)[0]) > 64 or len(mailbox) > 254:
        raise ValueError
    return email


@tool(response_format="content_and_artifact")
def add_contact(name: str, email: str) -> tuple[str, ToolOutcome]:
    """Propose a contact with one email address."""
    try:
        email = validate_mailbox(email)
    except (ValueError, HeaderParseError):
        return tool_result("أدخل عنوان بريد إلكتروني واحدًا صالحًا.", ok=False)

    try:
        with closing(sqlite3.connect(DB_NAME)) as conn, conn:
            record_id = conn.execute("INSERT INTO contacts (name, email) VALUES (?, ?)", (name, email)).lastrowid
    except sqlite3.IntegrityError:
        return tool_result("جهة الاتصال موجودة بالفعل في القائمة.", ok=False)
    except sqlite3.Error as error:
        logger.warning("SQLite contact write failed (%s)", type(error).__name__)
        return tool_result("تعذّر حفظ جهة الاتصال. حاول مرة أخرى.", ok=False)
    return tool_result(f"تم إضافة جهة الاتصال '{name}' بنجاح", record_id=record_id)


@tool(response_format="content_and_artifact")
def list_contacts(page: ToolPage = 1) -> tuple[str, ToolOutcome]:
    """Read contacts by page."""
    fields = ", ".join((tool_preview_sql("name", 512), tool_preview_sql("email", 254)))
    try:
        with closing(sqlite3.connect(DB_NAME)) as conn:
            rows = conn.execute(
                f"SELECT id, {fields} FROM contacts ORDER BY id LIMIT ? OFFSET ?", tool_page_params(page),
            ).fetchall()
    except sqlite3.Error as error:
        logger.warning("SQLite contact read failed (%s)", type(error).__name__)
        return tool_result("تعذّرت قراءة جهات الاتصال. حاول مرة أخرى.", ok=False)
    return tool_page_result(
        rows, page,
        lambda items: "جهات الاتصال المحفوظة:\n" + "".join(f"[{i}] {name}: {email}\n" for i, name, email in items),
        "لا توجد أي جهات اتصال محفوظة حالياً.",
    )


@tool(response_format="content_and_artifact")
def get_email_template(template_name: str = "default") -> tuple[str, ToolOutcome]:
    """Read an email template by name."""
    return tool_result(EMAIL_TEMPLATES.get(template_name, EMAIL_TEMPLATES["default"]))
