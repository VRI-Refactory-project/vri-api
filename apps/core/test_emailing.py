from django.test import SimpleTestCase

from .emailing import branded_html


class BrandedHtmlTests(SimpleTestCase):
    def test_wraps_the_body_in_the_standard_layout(self):
        html = branded_html("Hello Amina,\n\nYour account is approved.\n")
        self.assertIn("SignConnect", html)
        self.assertIn("Hello Amina,", html)
        self.assertIn("Your account is approved.", html)
        self.assertIn("The SignConnect team", html)

    def test_code_in_a_sentence_goes_in_a_box(self):
        html = branded_html("Hello,\n\nYour code is: 123456\n\nIt expires soon.", highlight="123456")
        self.assertIn(">123456</td>", html)
        self.assertIn("Your code is:", html)
        self.assertIn("It expires soon.", html)

    def test_code_on_its_own_line_goes_in_a_box(self):
        html = branded_html("Sign in with:\n\n    Temp-Pass-9\n\nThen change it.", highlight="Temp-Pass-9")
        self.assertIn(">Temp-Pass-9</td>", html)

    def test_text_is_escaped(self):
        html = branded_html("Reason: <script>alert(1)</script>")
        self.assertNotIn("<script>", html)
        self.assertIn("&lt;script&gt;", html)


class CodeEmailTests(SimpleTestCase):
    def _html(self, **overrides):
        from .emailing import code_email_html

        args = dict(
            heading="Verify your email address",
            greeting="Hello Amina,",
            intro="Enter this code to confirm this email address is yours.",
            code="482910",
            expires_text="This code expires in 15 minutes and works once.",
            safety_note="Did not create an account? Ignore this email.",
        )
        args.update(overrides)
        return code_email_html(**args)

    def test_shows_heading_code_expiry_and_safety_note(self):
        html = self._html()
        self.assertIn("Verify your email address", html)
        self.assertIn(">482910</div>", html)
        self.assertIn("expires in 15 minutes", html)
        self.assertIn("Ignore this email", html)

    def test_preheader_defaults_to_the_code(self):
        self.assertIn("Your SignConnect code is 482910", self._html())

    def test_text_is_escaped(self):
        html = self._html(greeting="Hello <b>Amina</b>,")
        self.assertNotIn("<b>Amina</b>", html)
        self.assertIn("&lt;b&gt;Amina&lt;/b&gt;", html)


class BrandingTests(SimpleTestCase):
    def test_only_palette_colours_are_used(self):
        import re

        from .emailing import branded_html, code_email_html

        from .emailing import ACCENT, AMBER, AMBER_BG, BORDER, BRAND_PURPLE, MUTED, PAGE_BG, TEXT, TINT, WHITE

        palette = {BRAND_PURPLE, ACCENT, TINT, PAGE_BG, WHITE, BORDER, TEXT, MUTED, AMBER_BG, AMBER}
        html = code_email_html("H", "Hello,", "Intro.", "123456", "Expires.", "Careful.")
        html += branded_html("Hello,\n\nYour code: 123456", highlight="123456")
        used = {c.lower() for c in re.findall(r"#[0-9a-fA-F]{6}\b", html)}
        self.assertEqual(used - palette, set())

    def test_header_shows_the_logo_when_a_url_is_set(self):
        from django.test import override_settings

        from .emailing import branded_html

        with override_settings(EMAIL_LOGO_URL="https://example.com/email-logo.png"):
            html = branded_html("Hello,")
        self.assertIn('src="https://example.com/email-logo.png"', html)
        self.assertIn('alt="SignConnect"', html)
        # Shown at half the image's size (323x64), so it is sharp on phone screens.
        self.assertIn('width="161" height="32"', html)

    def test_held_back_logo_still_reads_as_the_name_on_the_purple_bar(self):
        """Email apps that block images show the alt text; it is styled like the text header."""
        from django.test import override_settings

        from .emailing import WHITE, branded_html

        with override_settings(EMAIL_LOGO_URL="https://example.com/email-logo.png"):
            html = branded_html("Hello,")
        img = html[html.index("<img"):html.index(">", html.index("<img"))]
        self.assertIn(f"color:{WHITE}", img)
        self.assertIn("font-weight:700", img)

    def test_header_falls_back_to_the_name_without_a_logo_url(self):
        from django.test import override_settings

        from .emailing import branded_html

        with override_settings(EMAIL_LOGO_URL=""):
            html = branded_html("Hello,")
        self.assertNotIn("<img", html)
        self.assertIn(">SignConnect</td>", html)


LOGO = "https://example.com/email-logo.png"


class RedesignTests(SimpleTestCase):
    """The friendlier layout: icons from the web app, buttons, and no links in code emails."""

    def code_html(self, **extra):
        from .emailing import code_email_html

        return code_email_html("Heading", "Hi Amina,", "Intro.", "482910", "Expires.", "Careful.", **extra)

    def test_a_code_email_has_no_links_or_buttons(self):
        from django.test import override_settings

        with override_settings(EMAIL_LOGO_URL=LOGO):
            html = self.code_html(icon="verify")
        self.assertNotIn("<a ", html)
        self.assertNotIn("href", html)
        self.assertIn("Go back to the SignConnect page where you asked for this code", html)

    def test_icons_are_served_next_to_the_logo(self):
        from django.test import override_settings

        with override_settings(EMAIL_LOGO_URL=LOGO):
            html = self.code_html(icon="recover")
        self.assertIn('src="https://example.com/email-icons/recover.png"', html)
        self.assertIn('src="https://example.com/email-icons/clock.png"', html)
        self.assertIn('src="https://example.com/email-icons/lock.png"', html)

    def test_without_a_logo_url_there_are_no_images_at_all(self):
        from django.test import override_settings

        with override_settings(EMAIL_LOGO_URL=""):
            html = self.code_html(icon="recover")
        self.assertNotIn("<img", html)
        self.assertIn("Keep it safe.", html)

    def test_an_unknown_icon_is_left_out(self):
        from django.test import override_settings

        from .emailing import branded_html

        with override_settings(EMAIL_LOGO_URL=LOGO):
            html = branded_html("Hello,", icon="../../secrets")
        self.assertNotIn("secrets", html)

    def test_other_emails_can_have_a_button(self):
        from .emailing import branded_html

        html = branded_html("Hello,", button=("Sign in to SignConnect", "https://example.com/sign-in"))
        self.assertIn('href="https://example.com/sign-in"', html)
        self.assertIn("Sign in to SignConnect", html)

    def test_no_emoji_anywhere(self):
        import re

        from .emailing import branded_html

        html = self.code_html(icon="verify") + branded_html("Hello,", icon="approved")
        self.assertIsNone(re.search("[🌀-🫿☀-➿]", html))

    def test_footer_points_to_help_and_says_where_we_are(self):
        html = self.code_html()
        self.assertIn("Help &amp; Support", html)
        self.assertIn("Kampala, Uganda", html)
