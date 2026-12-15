"""The standard SignConnect email.

Every system email keeps its plain-text body (so it still reads well in any mail app and in tests)
and also carries an HTML version in one consistent layout: the logo on a purple bar with a thin
accent line, an optional icon, the message, and a footer.

Two helpers:

    branded_html(body, highlight=None, icon=None, button=None)
        The HTML version of an ordinary plain-text body (used by the approval, staff and
        interpreter emails). ``highlight`` is a code or temporary password shown in a large box,
        ``icon`` one of ICONS shown above the message, ``button`` a (label, url) pair.

    code_email_html(heading, greeting, intro, code, expires_text, safety_note, icon=None)
        The designed layout for one-time-code emails (email verification and account recovery).
        On purpose it has no button and no links at all: an email that carries a code never sends
        people anywhere to sign in, so a look-alike email that does stands out as fake.

And one sender, so every system email leaves the same way:

    send_branded_email(subject, text, html, to_email, to_name)
        Brevo's API when BREVO_API_KEY is set, otherwise Django's configured email backend.

Images (the logo and the icons) are files on the web app (vri-web/public/email-logo.png and
vri-web/public/email-icons/), because email apps only show images that are on the internet. Their
address comes from EMAIL_LOGO_URL: the icons sit next to the logo. No emoji are used, since they
look different in every email app; the icons are Lucide's, the set the web app uses.
"""

import base64
import json
import logging
import urllib.error
import urllib.request
from datetime import date
from email.utils import parseaddr
from html import escape

# The SignConnect palette, the same values as the web app (vri-web/src/all-css.css).
BRAND_PURPLE = "#382c77"  # --color-primary
ACCENT = "#7c6cf0"  # the lighter brand purple: the line under the header, the code box border
TINT = "#f1eefc"  # the code box
PAGE_BG = "#f5f4fb"  # --color-bg-page
WHITE = "#ffffff"  # --color-bg-form
BORDER = "#e2ddf5"  # card and footer lines
TEXT = "#1e293b"  # --color-text-main
MUTED = "#64748b"  # --color-text-muted
AMBER_BG = "#fff7e6"  # the expiry label
AMBER = "#b45309"
FONT = "Manrope,-apple-system,'Segoe UI',Roboto,Helvetica,Arial,sans-serif"

TAGLINE = "Video relay interpreting for Deaf and hard-of-hearing people in Uganda"
PLACE = "Kampala, Uganda"

# The icon above the message, one per kind of email (vri-web/public/email-icons/<name>.png).
ICONS = ("verify", "recover", "confirm", "approved", "invite", "session", "booking", "invoice")

logger = logging.getLogger("apps.core.emailing")


def _logo_url():
    """Public https address of the SignConnect logo for the email header (setting EMAIL_LOGO_URL).

    Email apps cannot show images that are not on the internet, so the file is served from the
    web app (vri-web/public/email-logo.png). When the setting is empty the header shows the
    name as text instead, and no icons are shown.
    """
    try:
        from django.conf import settings

        return getattr(settings, "EMAIL_LOGO_URL", "") or ""
    except Exception:  # settings not configured (for example in a plain script)
        return ""


def _image_url(name):
    """The address of vri-web/public/email-icons/<name>.png, next to the logo. "" without a logo URL."""
    logo = _logo_url()
    if not logo:
        return ""
    return f"{logo.rsplit('/', 1)[0]}/email-icons/{name}.png"


def _img(url, width, height, alt="", style=""):
    return (
        f'<img src="{escape(url, quote=True)}" alt="{escape(alt, quote=True)}" width="{width}" '
        f'height="{height}" style="display:block;border:0;outline:none;text-decoration:none;'
        f'width:{width}px;height:{height}px;{style}">'
    )


def _header():
    url = _logo_url()
    if url:
        # vri-web/public/email-logo.png is 323x64 (twice this size, for sharp phone screens) with the
        # purple baked in, so it still looks right where dark mode recolours the header. The alt
        # text is styled like the text header, so an email app that holds back images still shows
        # a white "SignConnect" on the purple bar instead of a broken-image box.
        inner = _img(
            url,
            161,
            32,
            alt="SignConnect",
            style=f"max-width:161px;color:{WHITE};font-family:{FONT};font-size:20px;"
            "font-weight:700;line-height:32px;",
        )
    else:
        inner = "SignConnect"
    return (
        f'<tr><td style="background:{BRAND_PURPLE};padding:22px 32px;color:{WHITE};'
        f'font-size:20px;font-weight:700;letter-spacing:0.3px;">{inner}</td></tr>'
        f'<tr><td style="height:4px;line-height:4px;font-size:0;background:{ACCENT};">&nbsp;</td></tr>'
    )


def _icon(name):
    """The icon tile above the message, or nothing when there is no image address or no icon."""
    url = _image_url(name) if name in ICONS else ""
    if not url:
        return ""
    return _img(url, 72, 72, style="margin:0 0 18px;")


def _paragraph(text):
    lines = "<br>".join(escape(line.strip()) for line in text.strip().splitlines() if line.strip())
    return f'<p style="margin:0 0 14px;font-size:16px;line-height:1.6;color:{TEXT};">{lines}</p>'


def _code_box(value):
    return (
        '<table role="presentation" cellpadding="0" cellspacing="0" style="margin:8px 0 20px;">'
        "<tr>"
        f'<td style="background:{TINT};border:2px dashed {ACCENT};border-radius:10px;'
        f"padding:14px 24px;font-family:'Courier New',monospace;font-size:26px;"
        f'font-weight:700;letter-spacing:4px;color:{BRAND_PURPLE};">{escape(value)}</td>'
        "</tr></table>"
    )


def _content(body, highlight):
    parts = []
    for block in body.strip().split("\n\n"):
        if not block.strip():
            continue
        if highlight and block.strip() == highlight:
            parts.append(_code_box(highlight))
        elif highlight and highlight in block:
            before, after = block.split(highlight, 1)
            if before.strip():
                parts.append(_paragraph(before))
            parts.append(_code_box(highlight))
            if after.strip():
                parts.append(_paragraph(after))
        else:
            parts.append(_paragraph(block))
    return "".join(parts)


def _button(label, url):
    return (
        '<table role="presentation" cellpadding="0" cellspacing="0" style="margin:6px 0 24px;"><tr>'
        f'<td style="background:{BRAND_PURPLE};border-radius:10px;">'
        f'<a href="{escape(url, quote=True)}" style="display:inline-block;padding:13px 26px;'
        f'font-family:{FONT};font-size:15px;font-weight:700;color:{WHITE};text-decoration:none;">'
        f"{escape(label)} &rarr;</a></td></tr></table>"
    )


def _sign_off():
    return (
        f'<p style="margin:8px 0 26px;font-size:16px;line-height:1.6;color:{TEXT};">'
        "With care,<br><strong>The SignConnect team</strong></p>"
    )


def _footer():
    return (
        f'<tr><td style="background:{PAGE_BG};padding:20px 32px 24px;border-top:1px solid {BORDER};">'
        f'<p style="margin:0 0 8px;font-size:13px;line-height:1.5;color:{TEXT};">'
        "Need help? Open <strong>Help &amp; Support</strong> in the SignConnect app.</p>"
        f'<p style="margin:0;font-size:12px;line-height:1.55;color:{MUTED};">{escape(TAGLINE)}.<br>'
        f"&copy; {date.today().year} SignConnect &middot; {escape(PLACE)}<br>"
        "This email was sent automatically, so please do not reply to it.</p></td></tr>"
    )


def _shell(inner, preheader=""):
    """The outer frame: purple header with accent line, white card, footer. Same for every email."""
    hidden = (
        f'<div style="display:none;max-height:0;overflow:hidden;opacity:0;color:{PAGE_BG};">'
        f"{escape(preheader)}</div>"
        if preheader
        else ""
    )
    return (
        '<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        '<meta name="color-scheme" content="light"></head>'
        f'<body style="margin:0;padding:0;background:{PAGE_BG};font-family:{FONT};">{hidden}'
        f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
        f'style="background:{PAGE_BG};padding:28px 12px;"><tr><td align="center">'
        f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
        f'style="max-width:560px;background:{WHITE};border:1px solid {BORDER};border-radius:16px;'
        'overflow:hidden;">'
        f"{_header()}"
        f"{inner}"
        f"{_footer()}"
        "</table></td></tr></table></body></html>"
    )


def branded_html(body, highlight=None, icon=None, button=None):
    """The HTML version of a plain-text email body.

    ``icon``: one of ICONS, shown above the message. ``button``: a (label, url) pair, for emails that
    send people somewhere (never for an email that carries a code; see the module docstring).
    """
    action = _button(*button) if button else ""
    inner = (
        f'<tr><td style="padding:32px 32px 8px;">{_icon(icon)}{_content(body, highlight)}'
        f"{action}{_sign_off()}</td></tr>"
    )
    return _shell(inner)


def code_email_html(
    heading, greeting, intro, code, expires_text, safety_note, preheader="", icon=None
):
    """A one-time-code email: icon, heading, short intro, the code, expiry, and a safety note.

    No button and no links (see the module docstring): the person types the code on the page
    where they asked for it.
    """
    clock = _image_url("clock")
    lock = _image_url("lock")
    clock_img = (
        f'<td style="padding:0 6px 0 0;vertical-align:middle;">{_img(clock, 16, 16)}</td>' if clock else ""
    )
    lock_img = (
        f'<td style="padding:2px 10px 0 0;vertical-align:top;">{_img(lock, 18, 18)}</td>' if lock else ""
    )
    inner = (
        f'<tr><td style="padding:32px 32px 8px;">{_icon(icon)}'
        f'<h1 style="margin:0 0 14px;font-size:24px;line-height:1.3;font-weight:800;color:{TEXT};">'
        f"{escape(heading)}</h1>"
        f"{_paragraph(greeting)}{_paragraph(intro)}"
        # The code
        f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
        f'style="margin:8px 0 10px;"><tr><td align="center" '
        f'style="background:{TINT};border:2px dashed {ACCENT};border-radius:14px;padding:22px 12px 18px;">'
        f'<div style="font-size:12px;font-weight:700;letter-spacing:1.5px;text-transform:uppercase;'
        f'color:{ACCENT};margin-bottom:10px;">Your code</div>'
        f"<div style=\"font-family:'Courier New',monospace;font-size:40px;font-weight:700;"
        f'letter-spacing:10px;color:{BRAND_PURPLE};">{escape(code)}</div>'
        f'<div style="margin-top:12px;font-size:13px;color:{MUTED};">'
        "Go back to the SignConnect page where you asked for this code and type it there.</div>"
        "</td></tr></table>"
        # Expiry
        '<table role="presentation" cellpadding="0" cellspacing="0" style="margin:0 auto 24px;"><tr>'
        f'<td style="background:{AMBER_BG};border-radius:999px;padding:6px 14px;">'
        '<table role="presentation" cellpadding="0" cellspacing="0"><tr>'
        f"{clock_img}"
        f'<td style="font-size:13px;font-weight:600;color:{AMBER};vertical-align:middle;">'
        f"{escape(expires_text)}</td></tr></table></td></tr></table>"
        # Safety note
        f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="margin:0 0 22px;">'
        f'<tr><td style="background:{PAGE_BG};border-radius:12px;padding:14px 16px;">'
        '<table role="presentation" cellpadding="0" cellspacing="0"><tr>'
        f"{lock_img}"
        f'<td style="font-size:14px;line-height:1.55;color:{TEXT};">'
        f"<strong>Keep it safe.</strong> {escape(safety_note)}</td></tr></table></td></tr></table>"
        f"{_sign_off()}</td></tr>"
    )
    return _shell(inner, preheader or f"Your SignConnect code is {code}")


def send_branded_email(subject, text, html, to_email, to_name="", log=None, reply_to="", attachments=()):
    """Send one system email. Raises if it could not be sent.

    With BREVO_API_KEY set (production and staging) it goes out through Brevo's API. Without
    one (local development and tests) it uses Django's configured email backend, which prints
    to the console unless EMAIL_URL is set. Every SignConnect email should go through here: a
    plain ``send_mail`` call would only ever print to the log on a host that has a Brevo key
    but no SMTP settings.

    `log` is the logger for a Brevo failure (default: this module's), so callers keep their own
    log names. The key and the message are never logged. `reply_to`: where replies go (default: the
    sender), e.g. the staff member who wrote to their administrators. `attachments`: (filename, bytes,
    mimetype) files sent with the email, e.g. an invoice PDF.
    """
    from django.conf import settings
    from django.core.mail import EmailMultiAlternatives

    log = log or logger
    brevo_api_key = getattr(settings, "BREVO_API_KEY", "")

    if not brevo_api_key:
        message = EmailMultiAlternatives(
            subject, text, settings.DEFAULT_FROM_EMAIL, [to_email], reply_to=[reply_to] if reply_to else None
        )
        message.attach_alternative(html, "text/html")
        for name, content, mimetype in attachments:
            message.attach(name, content, mimetype)
        message.send(fail_silently=False)
        return

    # DEFAULT_FROM_EMAIL may look like "Sign Connect <a@b.com>". Brevo's sender.email must be
    # the plain address only, so split it into a name and an address first.
    sender_name, sender_email = parseaddr(settings.DEFAULT_FROM_EMAIL)
    if not sender_email:
        # Fail loudly with a clear reason instead of sending Brevo a request it will reject.
        log.error("DEFAULT_FROM_EMAIL has no valid email address in it")
        raise RuntimeError("DEFAULT_FROM_EMAIL is not a valid sender address")

    payload = {
        "sender": {"name": sender_name or "SignConnect", "email": sender_email},
        "to": [{"email": to_email, "name": to_name or to_email}],
        "subject": subject,
        "htmlContent": html,
        "textContent": text,
    }
    if reply_to:
        payload["replyTo"] = {"email": reply_to}
    if attachments:
        payload["attachment"] = [
            {"name": name, "content": base64.b64encode(content).decode("ascii")} for name, content, _ in attachments
        ]

    req = urllib.request.Request(
        "https://api.brevo.com/v3/smtp/email",
        data=json.dumps(payload).encode("utf-8"),
    )
    req.add_header("accept", "application/json")
    req.add_header("api-key", brevo_api_key)
    req.add_header("content-type", "application/json")

    try:
        with urllib.request.urlopen(req, timeout=10):
            pass
    except urllib.error.HTTPError as exc:
        # Brevo explains the failure in the response body (for example an unrecognised IP or
        # an unvalidated sender). Log it, but never the key or the message.
        detail = exc.read().decode("utf-8", "replace")[:300]
        log.error("Brevo API returned HTTP %s: %s", exc.code, detail)
        raise RuntimeError("Failed to send email via Brevo") from exc
    except urllib.error.URLError as exc:
        log.error("Could not reach Brevo: %s", exc.reason)
        raise RuntimeError("Failed to send email via Brevo") from exc
