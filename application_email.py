"""Send an applicant's decline notice using the configured SMTP account."""

from email.headerregistry import Address
from email.message import EmailMessage
import os
import smtplib
import ssl


def decline_mail_settings():
    values = tuple(os.getenv(name) for name in (
        'STAGING_SMTP_HOST', 'STAGING_SMTP_USERNAME', 'STAGING_SMTP_PASSWORD', 'STAGING_SMTP_FROM',
    ))
    return values if all(values) else None


def send_decline_email(settings, application_id, details, reason):
    host, username, password, sender = settings
    reply_to = Address(addr_spec=sender)
    recipient = Address(addr_spec=details.get('notification_email') or details['email'])
    message = EmailMessage()
    message['Subject'] = 'Book Iftar mosque application update'
    message['From'] = reply_to
    message['To'] = recipient
    message['Reply-To'] = reply_to
    message['Message-ID'] = f'<decline-{application_id}@{reply_to.domain}>'
    message.set_content(
        f"Hello {details['representative']},\n\n"
        f"We reviewed the Book Iftar application for {details['name']} and declined it.\n\n"
        f"Reason: {reason}\n\n"
        "If you have questions or would like to discuss the decision, please reply to this email.\n\n"
        "Book Iftar\n"
    )
    with smtplib.SMTP_SSL(host, 465, timeout=10, context=ssl.create_default_context()) as connection:
        connection.login(username, password)
        connection.send_message(message)
