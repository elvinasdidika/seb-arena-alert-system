import os
import unittest
from datetime import datetime
from unittest.mock import MagicMock, patch

import alert_engine


class DummySnapshot:
    def __init__(self):
        self.dates = ["2026-02-13", "2026-02-14", "2026-02-20"]
        self.slot_counts = {
            ("2026-02-13", "17:00"): 1,
            ("2026-02-13", "17:30"): 1,
            ("2026-02-20", "17:00"): 0,
            ("2026-02-20", "17:30"): 1,
        }


class AlertEngineTests(unittest.TestCase):
    def test_interval_slots_two_windows(self):
        slots = alert_engine.interval_slots("17:00", "18:00")
        self.assertEqual(slots, ["17:00", "17:30"])

    def test_parse_request_text(self):
        weekday, start, end, slots = alert_engine.parse_request_text(
            "I want a court on Friday from 17:00 to 18:00"
        )
        self.assertEqual(weekday, 4)
        self.assertEqual(start, "17:00")
        self.assertEqual(end, "18:00")
        self.assertEqual(slots, ["17:00", "17:30"])

    def test_next_date_for_weekday_rolls_to_next_week_if_today_passed(self):
        result = alert_engine.next_date_for_weekday(
            ["2026-02-13", "2026-02-20"],
            weekday=4,
            end_time="18:00",
            now=datetime(2026, 2, 13, 19, 0, 0),
        )
        self.assertEqual(result, "2026-02-20")

    def test_next_date_for_weekday_keeps_today_if_not_passed(self):
        result = alert_engine.next_date_for_weekday(
            ["2026-02-13", "2026-02-20"],
            weekday=4,
            end_time="18:00",
            now=datetime(2026, 2, 13, 17, 0, 0),
        )
        self.assertEqual(result, "2026-02-13")

    def test_evaluate_alert_requires_each_half_hour_slot(self):
        snapshot = DummySnapshot()
        alert = alert_engine.Alert(
            id=1,
            request_text="I want a court on Friday from 17:00 to 18:00",
            weekday=4,
            start_time="17:00",
            end_time="18:00",
            slots=["17:00", "17:30"],
            channel="email",
            destination="a@example.com",
            active=True,
            last_state_available=False,
            last_checked_at=None,
            last_notified_at=None,
            created_at="2026-02-09T10:00:00",
        )
        is_available, target_date, counts = alert_engine.evaluate_alert(
            snapshot, alert, now=datetime(2026, 2, 13, 12, 0, 0)
        )

        self.assertTrue(is_available)
        self.assertEqual(target_date, "2026-02-13")
        self.assertEqual(counts["17:00"], 1)
        self.assertEqual(counts["17:30"], 1)

    @patch("alert_engine.SMTP")
    def test_send_email_notification_uses_smtp(self, mock_smtp):
        with patch.dict(
            os.environ,
            {
                "RESEND_API_KEY": "",
                "RESEND_FROM": "",
                "SENDGRID_API_KEY": "",
                "SENDGRID_FROM": "",
                "SMTP_HOST": "smtp.example.com",
                "SMTP_PORT": "587",
                "SMTP_USERNAME": "user",
                "SMTP_PASSWORD": "pass",
                "SMTP_FROM": "from@example.com",
            },
            clear=False,
        ):
            instance = mock_smtp.return_value.__enter__.return_value
            ok = alert_engine.send_email_notification(
                subject="s",
                body="b",
                destination="to@example.com",
            )

            self.assertTrue(ok)
            instance.starttls.assert_called_once()
            instance.login.assert_called_once_with("user", "pass")
            instance.send_message.assert_called_once()

    @patch("alert_engine.urlopen")
    @patch("alert_engine.SMTP")
    def test_send_email_notification_prefers_resend(self, mock_smtp, mock_urlopen):
        response = MagicMock()
        response.status = 202
        mock_urlopen.return_value.__enter__.return_value = response

        with patch.dict(
            os.environ,
            {
                "RESEND_API_KEY": "test_key",
                "RESEND_FROM": "app@example.com",
                "SENDGRID_API_KEY": "",
                "SENDGRID_FROM": "",
            },
            clear=False,
        ):
            ok = alert_engine.send_email_notification(
                subject="subject",
                body="body",
                destination="to@example.com",
            )

        self.assertTrue(ok)
        mock_urlopen.assert_called_once()
        mock_smtp.assert_not_called()

    @patch("alert_engine.urlopen")
    @patch("alert_engine.SMTP")
    def test_send_email_notification_uses_sendgrid(self, mock_smtp, mock_urlopen):
        response = MagicMock()
        response.status = 202
        mock_urlopen.return_value.__enter__.return_value = response

        with patch.dict(
            os.environ,
            {
                "RESEND_API_KEY": "",
                "RESEND_FROM": "",
                "SENDGRID_API_KEY": "sg_test",
                "SENDGRID_FROM": "alerts@example.com",
            },
            clear=False,
        ):
            ok = alert_engine.send_email_notification(
                subject="subject",
                body="body",
                destination="to@example.com",
            )

        self.assertTrue(ok)
        mock_urlopen.assert_called_once()
        mock_smtp.assert_not_called()


if __name__ == "__main__":
    unittest.main()
