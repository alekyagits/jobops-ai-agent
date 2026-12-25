"""Emails JobOps sends: links to activate an account or set a new password (JOB-122).

Sent over SMTP with TLS from the start (port 465), such as from a Gmail account with an app
password. Nothing about an email is logged but whether it was sent: no address and no link.

    python -m jobops.outbox ADDRESS     # send a test (make email-test TO=ADDRESS)
"""

from __future__ import annotations

import logging
import smtplib
import ssl
import sys
from dataclasses import dataclass
from email.message import EmailMessage
from email.utils import formatdate, make_msgid

from jobops.settings import get_settings
from jobops.telemetry import configure_logging

log = logging.getLogger(__name__)
TIMEOUT_S = 20


@dataclass(frozen=True)
class Mail:
    to: str
    subject: str
    text: str


def deliver(mail: Mail) -> None:
    """Send it now. Raises ``OSError`` or ``smtplib.SMTPException``."""
    s = get_settings()
    message = EmailMessage()
    message["From"] = f"JobOps <{s.jobops_smtp_user}>"
    message["To"] = mail.to
    message["Subject"] = mail.subject
    message["Date"] = formatdate()
    message["Message-ID"] = make_msgid(domain=s.jobops_smtp_user.rpartition("@")[2])
    message.set_content(mail.text)
    context = ssl.create_default_context()
    with smtplib.SMTP_SSL(
        s.jobops_smtp_host, s.jobops_smtp_port, timeout=TIMEOUT_S, context=context
    ) as server:
        server.login(s.jobops_smtp_user, s.jobops_smtp_password.get_secret_value())
        server.send_message(message)


def send(mail: Mail) -> bool:
    """Send it after a page has answered. False, and a log line, when it did not work."""
    try:
        deliver(mail)
    except (OSError, smtplib.SMTPException, ValueError) as exc:
        # The kind of error only: its text can hold the address
        log.error("an email was not sent", extra={"reason": type(exc).__name__})
        return False
    log.info("an email was sent")
    return True


def main() -> None:
    configure_logging()
    if len(sys.argv) != 2:
        sys.exit("usage: python -m jobops.outbox ADDRESS")
    if not get_settings().password_sign_in_on:
        sys.exit("JOBOPS_SMTP_HOST, JOBOPS_SMTP_USER and JOBOPS_SMTP_PASSWORD are not set")
    try:
        deliver(Mail(sys.argv[1], "JobOps can send emails", "This is a test. It worked.\n"))
    except smtplib.SMTPAuthenticationError:
        sys.exit("The server refused the user or password. For Gmail, use an app password.")
    except (OSError, smtplib.SMTPException, ValueError) as exc:
        sys.exit(f"The email was not sent: {type(exc).__name__}")
    print("Sent. Look in the inbox, and in spam.")


if __name__ == "__main__":
    main()
