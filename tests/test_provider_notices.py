import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins/agent-coord/scripts"))

from agent_coord.provider_notices import NOTICE_LIMIT, notice_prefix, provider_notice, turn_notice


def answer(text, **fields):
    return {"type": "agentMessage", "text": text, **fields}


class ProviderNoticeTests(unittest.TestCase):
    def test_recognizes_provider_diagnostics_by_category(self):
        cases = {
            "⚠ Individual quota reached. Please upgrade your subscription to increase your limits. "
            "Resets in 2 hours, 14 minutes.": "ProviderQuotaExceeded",
            "⚠️ Individual quota reached.": "ProviderQuotaExceeded",
            "Usage Limit Reached\nYou have reached your current quota for this period.": "ProviderQuotaExceeded",
            "You've hit your limit · resets 3pm (America/Los_Angeles)": "ProviderQuotaExceeded",
            "You've hit your usage limit. Upgrade to Pro or try again at 3:15 PM.": "ProviderQuotaExceeded",
            "\n⚠ Your AI credits balance is too low to continue.\n": "ProviderQuotaExceeded",
            "⚠️ Your AI credits balance is too low to continue.": "ProviderQuotaExceeded",
            "API Error: 429 Too Many Requests": "ProviderQuotaExceeded",
            "API Error: Rate limit reached": "ProviderQuotaExceeded",
            "Credit balance is too low": "ProviderQuotaExceeded",
            'API Error: 429 {"type":"error","error":{"type":"rate_limit_error","message":"Slow down"}}':
                "ProviderQuotaExceeded",
            "Invalid API key · Please run /login": "ProviderAuthenticationError",
            "Error: Authentication failed. Sign in again.": "ProviderAuthenticationError",
            'API Error: 401 {"type":"error","error":{"type":"authentication_error","message":"invalid x-api-key"}}':
                "ProviderAuthenticationError",
            "503 Service Unavailable": "ProviderUnavailable",
            "The model is overloaded. Please try again later.": "ProviderUnavailable",
            'API Error: 529 {"type":"error","error":{"type":"overloaded_error","message":"Overloaded"}}':
                "ProviderUnavailable",
        }
        for text, kind in cases.items():
            with self.subTest(text=text):
                self.assertEqual(provider_notice(text), kind)
                self.assertTrue(notice_prefix(text))

    def test_leaves_answers_that_discuss_the_same_words(self):
        for text in (
            "Rate limit exceeded for the upstream API in the log, so I added a retry with backoff.",
            "Unauthorized requests now return 401 from the handler.",
            "Quota exceeded errors are handled in provider_limits.py.",
            "Overloaded operators are defined in the second module.",
            "The quota was reached yesterday. Individual quota reached.",
            '{"status": "ok", "type": "report"}',
            "Your AI credits balance is too low to continue.",
            "⚠ Your AI credits balance is too low to continue. Please add credits before the 08:00 run.",
            "The run stopped with: ⚠ Your AI credits balance is too low to continue.",
            "Antigravity printed \"⚠ Your AI credits balance is too low to continue.\" and did no work.",
            "Usage limit reached. Please see the details below.\n" + "The analysis follows. " * 40,
            "",
        ):
            with self.subTest(text=text):
                self.assertIsNone(provider_notice(text))
        self.assertIsNone(provider_notice(None))
        self.assertGreater(len("Usage limit reached. Please see the details below.\n" + "The analysis follows. " * 40),
                           NOTICE_LIMIT)

    def test_streamed_prefix_withholds_judgment_until_the_text_diverges(self):
        for diagnostic in ("⚠ Individual quota reached. Please upgrade your subscription.",
                           "\n⚠ Your AI credits balance is too low to continue.\n"):
            for length in range(1, len(diagnostic) + 1):
                self.assertTrue(notice_prefix(diagnostic[:length]), diagnostic[:length])
        self.assertFalse(notice_prefix("⚠ Your AI credits balance is too low to continue. I added a retry."))
        self.assertFalse(notice_prefix("I updated the interface."))
        self.assertFalse(notice_prefix("Understood."))

    def test_turn_notice_requires_the_diagnostic_to_be_the_only_answer(self):
        diagnostic = "⚠ Individual quota reached. Please upgrade your subscription. Resets in 1 hour."
        prompt = {"type": "userMessage", "content": [{"type": "text", "text": "Continue"}]}
        self.assertEqual(turn_notice([prompt, answer(diagnostic)]), diagnostic)
        self.assertEqual(turn_notice([prompt, {"type": "reasoning", "text": "Provider state"}, answer(diagnostic)]),
                         diagnostic)
        # A diagnostic after executed tools still ends the turn without a result.
        self.assertEqual(turn_notice([prompt, answer("Reading the file."), {"type": "commandExecution"},
                                      answer(diagnostic)]), diagnostic)
        # Commentary before the diagnostic is not an answer.
        self.assertEqual(turn_notice([prompt, answer("Checking.", phase="commentary"), answer(diagnostic)]),
                         diagnostic)
        self.assertIsNone(turn_notice([prompt, answer("The change is complete."), answer(diagnostic)]))
        self.assertIsNone(turn_notice([prompt, answer("The change is complete.")]))
        self.assertIsNone(turn_notice([prompt, answer(diagnostic), {"type": "commandExecution"}]))
        self.assertIsNone(turn_notice([]))


if __name__ == "__main__":
    unittest.main()
